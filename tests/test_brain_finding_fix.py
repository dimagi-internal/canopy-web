"""Asking for a finding's fix: the plan says exactly what happens, and asking does exactly that (`brain.fixes`)."""
from __future__ import annotations

import pytest
from django.test import Client

from apps.agents.models import Agent, AgentGrant
from apps.brain import fixes
from apps.brain.models import BrainOutput
from apps.canopy_sessions.models import Session
from apps.harness.models import Turn
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.accounts import logged_in as _as
from tests.fixtures.brain_world import brain_world, member, user
from tests.token_helpers import bearer_headers, pat_token
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db

BODY = {"severity": "high", "what_happened": "Cards keep coming back.", "suggested_fix": "Close the card's asks.",
        "success_measure": "No closed card reappears.", "fix_belongs": {"repo": "canopy-web", "skill": "tasks"},
        "evidence": [{"source": 1, "index": 3, "quote": "it kept surfacing"}]}


@built_once
def w():
    out = brain_world()
    login = user("ada-login")
    member(login, out["ws"], WorkspaceMembership.ADMIN)
    out["ada"] = Agent.objects.create(slug="ada", name="Ada", workspace=out["ws"], owner=out["owner"], user=login)
    out["sys"].operators.set([out["ada"]])
    out["finding"] = BrainOutput.objects.create(capability=out["sys"], kind="finding", workspace=out["ws"],
                                                subject_type="system", subject="acme", title="Settled cards resurface",
                                                body=BODY)
    return out


def _url(w, tail=""):
    return f"/api/w/acme/brain/outputs/{w['finding'].pk}/fix{tail}"


def test_the_plan_says_who_is_asked_what_happens_and_the_brief_word_for_word(w):
    r = _as(w["owner"]).get(_url(w))
    assert r.status_code == 200
    plan = r.json()
    assert plan["agent"] == {"slug": "ada", "name": "Ada"} and plan["label"] == "Ask Ada to fix this"
    assert "Starts a conversation between you and Ada" in plan["what_happens"]
    assert "in canopy-web · tasks" in plan["what_happens"] and "marks this finding done" in plan["what_happens"]
    assert f"finding {w['finding'].pk}" in plan["brief"] and "set_output_status" in plan["brief"]
    assert "Close the card's asks." in plan["brief"] and "it kept surfacing" not in plan["brief"]
    assert not Session.objects.filter(agent=w["ada"]).exists()                 # the plan changes nothing


def test_asking_starts_the_persons_own_conversation_with_the_brief_and_marks_it_fixing(w):
    r = _as(w["owner"]).post(_url(w), content_type="application/json")
    assert r.status_code == 200, r.content
    got = r.json()
    session = Session.objects.get(pk=got["session_id"])
    assert session.created_by == w["owner"] and session.agent == w["ada"]
    assert session.metadata["brain_fix"] == str(w["finding"].pk)
    turn = Turn.objects.get(chat_session=session)
    assert turn.initiator_user == w["owner"] and "set_output_status" in turn.prompt
    assert got["output"]["status"] == "accepted" and got["output"]["fix_session"] == f"/w/acme/sessions/{session.pk}"
    listed = {o["id"]: o for o in _as(w["owner"]).get("/api/w/acme/brain/outputs/").json()}
    assert listed[w["finding"].pk]["fix_session"] == f"/w/acme/sessions/{session.pk}"
    assert listed[w["finding"].pk]["fix_agent"] == {"slug": "ada", "name": "Ada"}
    assert listed[w["finding"].pk]["fixer"] == {"slug": "ada", "name": "Ada"}
    assert listed[w["finding"].pk]["may_request_fix"] is True
    again = _as(w["owner"]).post(_url(w), content_type="application/json").json()
    assert again["session_id"] == str(session.pk)                               # asking again continues it
    assert "Continues your conversation with Ada" in _as(w["owner"]).get(_url(w)).json()["what_happens"]


def test_only_the_people_who_act_for_it_ask_and_never_through_a_token(w):
    assert _as(w["alice"]).get(_url(w)).status_code == 404                     # a system finding is not hers to see
    assert _as(w["alice"]).post(_url(w), content_type="application/json").status_code == 404
    agent_pat = pat_token(w["ada"].user)
    r = Client().post(_url(w), content_type="application/json", **bearer_headers(agent_pat))
    assert r.status_code == 403
    assert not Session.objects.filter(agent=w["ada"]).exists()


def _ask(w, **body):
    return _as(w["owner"]).post(_url(w), body, content_type="application/json")


def _agent(w, slug, ws, role=WorkspaceMembership.EDITOR):
    login = user(f"{slug}-login")
    member(login, ws, role)
    return Agent.objects.create(slug=slug, name=slug.title(), workspace=ws, owner=w["owner"], user=login)


def test_any_agent_of_the_organisation_that_answers_the_person_whole_can_be_asked(w):
    team = Workspace.objects.create(slug="acme-team", display_name="Team", parent=w["ws"], created_by=w["owner"])
    other = Workspace.objects.create(slug="elsewhere", display_name="Elsewhere", created_by=w["owner"])
    member(w["owner"], other, WorkspaceMembership.OWNER)
    _agent(w, "otto", team)
    _agent(w, "stranger", other)
    plan = _as(w["owner"]).get(_url(w)).json()
    slugs = [a["slug"] for a in plan["agents"]]
    assert slugs[0] == "ada" and "otto" in slugs and "stranger" not in slugs   # never another organisation's
    named = _as(w["owner"]).get(_url(w, "?agent=otto")).json()
    assert named["label"] == "Ask Otto to fix this"
    got = _ask(w, agent="otto").json()
    session = Session.objects.get(pk=got["session_id"])
    assert session.agent.slug == "otto" and session.created_by == w["owner"]
    assert got["output"]["status"] == "accepted" and got["output"]["fix_agent"] == {"slug": "otto", "name": "Otto"}
    for asked in (_as(w["owner"]).get(_url(w, "?agent=stranger")), _ask(w, agent="stranger")):
        assert asked.status_code == 422
    assert not Session.objects.filter(agent__slug="stranger").exists()


def test_an_agent_that_would_not_answer_the_person_whole_is_not_offered(w):
    """alice is not on otto's access list, so it is not hers to direct; the owner of the workspace directs it."""
    otto = _agent(w, "otto", w["ws"])
    for a in AgentGrant.objects.filter(agent=otto) | AgentGrant.objects.filter(workspace=w["ws"]):
        a.delete()
    assert "otto" in {a.slug for a in fixes.askable(w["finding"], w["owner"])}
    assert "otto" not in {a.slug for a in fixes.askable(w["finding"], w["alice"])}
    with pytest.raises(fixes.FixRefusedError):
        fixes.chosen(w["finding"], w["alice"], "otto")


def test_an_agent_asked_to_fix_it_closes_it_and_one_asked_to_check_only_if_it_manages_learning(w):
    """otto manages no learning: sent to fix it, it is told to mark it done and nothing more; asked to check, to report."""
    _agent(w, "otto", w["ws"])
    _agent(w, "root", w["ws"], WorkspaceMembership.ADMIN)
    otto, root = (_as(w["owner"]).get(_url(w, f"?agent={s}")).json() for s in ("otto", "root"))
    for asked in (otto, root):
        assert f"set finding {w['finding'].pk} to `done`" in asked["brief"]
        assert "marks this finding done" in asked["what_happens"]
    assert "change nothing else about it" in otto["brief"] and "evidence included" in root["brief"]
    assert "set_output_status" not in otto["check"]["brief"] and "to mark it done" in otto["check"]["brief"]
    assert "so you can mark it done" in otto["check"]["what_happens"]
    assert "set_output_status" in root["check"]["brief"]


def test_an_agent_outside_the_findings_workspace_reports_back(w):
    team = Workspace.objects.create(slug="acme-team", display_name="Team", parent=w["ws"], created_by=w["owner"])
    _agent(w, "otto", team)
    otto = _as(w["owner"]).get(_url(w, "?agent=otto")).json()
    assert "set_output_status" not in otto["brief"] and "so you can mark it done" in otto["what_happens"]


def test_a_check_changes_nothing_and_leaves_the_finding_open(w):
    BrainOutput.objects.filter(pk=w["finding"].pk).update(judgment={"link": "https://github.com/acme/relay/pull/12"})
    got = _ask(w, purpose="check").json()
    assert got["output"]["status"] == "open" and got["output"]["fix_session"]
    session = Session.objects.get(pk=got["session_id"])
    prompt = Turn.objects.get(chat_session=session).prompt
    assert session.title.startswith("Check: ") and "Change nothing" in prompt and "pull/12" in prompt
    assert "regression test" not in prompt
    assert _ask(w, purpose="fix").json()["session_id"] == str(session.pk)          # a fix carries on where the check was
    assert _ask(w, purpose="guess").status_code == 422


def test_a_learner_with_no_operator_asks_nobody_by_itself(w):
    w["sys"].operators.clear()
    plan = _as(w["owner"]).get(_url(w)).json()
    assert plan["agent"] is None and plan["label"] == ""
    r = _as(w["owner"]).post(_url(w), content_type="application/json")
    assert r.status_code == 422
    assert _ask(w, agent="ada").status_code == 200                              # until they name one


QUESTION = "Should agents keep the closed cards? I recommend no."


def _judge(w, **judgment):
    BrainOutput.objects.filter(pk=w["finding"].pk).update(judgment={"confidence": 0.9, "stakes": "low", **judgment})


def _prompt(got):
    return Turn.objects.filter(chat_session_id=got["session_id"]).latest("created_at").prompt


def test_a_yes_goes_to_the_agent_as_the_persons_with_the_question_kept_as_data(w):
    _judge(w, route="owner", question=QUESTION)
    plan = _as(w["owner"]).get(_url(w)).json()
    assert plan["question"] == QUESTION and plan["label"] == "Yes, ask Ada to do it"
    assert "answered yes" in plan["brief"] and "answered yes" not in plan["check"]["brief"]
    got = _ask(w, answers=plan["question"], note="Keep the ones from this week.").json()
    prompt = _prompt(got)
    fence_end = prompt.index("</finding-")
    assert prompt.index(QUESTION) < fence_end < prompt.index("answered yes")   # what a run wrote is never outside it
    assert prompt.count(QUESTION) == 1 and prompt.endswith("added: Keep the ones from this week.")


def test_a_yes_to_words_that_changed_since_is_refused_and_starts_nothing(w):
    _judge(w, route="owner", question="Should agents delete every closed card? I recommend yes.")
    r = _ask(w, answers=QUESTION)
    assert r.status_code == 409 and "changed" in r.json()["detail"]
    w["finding"].refresh_from_db()
    assert w["finding"].status == "open" and not Session.objects.filter(agent=w["ada"]).exists()


def test_asking_without_an_answer_tells_the_agent_the_question_is_still_open(w):
    _judge(w, route="owner", question=QUESTION)
    prompt = _prompt(_ask(w).json())
    assert "still open" in prompt and "answered yes" not in prompt


def test_a_project_tasks_own_words_reach_the_agent(w):
    """A project's task or risk says what it is in `summary`, not `what_happened`."""
    BrainOutput.objects.filter(pk=w["finding"].pk).update(
        kind="task", body={"summary": "The weekly run stops at its size cap.", "first_step": "Measure it once."})
    brief = _as(w["owner"]).get(_url(w)).json()["brief"]
    assert "The weekly run stops at its size cap." in brief and "Measure it once." in brief


def test_talking_starts_no_work_and_leaves_the_finding_where_it_is(w):
    plan = _as(w["owner"]).get(_url(w)).json()
    assert plan["talk"]["label"] == "Talk to Ada" and "starts nothing until you ask" in plan["talk"]["what_happens"]
    got = _ask(w, purpose="talk", note="Is this still true?").json()
    assert got["output"]["status"] == "open" and got["output"]["fix_session"]
    session = Session.objects.get(pk=got["session_id"])
    prompt = _prompt(got)
    assert session.title.startswith("Talk: ") and session.close_when_finished is not True
    assert "Start no work" in prompt and "`why`" in prompt and prompt.endswith("added: Is this still true?")
    assert "asked you to talk with them about finding" in prompt
    assert _ask(w, purpose="fix").json()["session_id"] == str(session.pk)          # deciding to fix it carries on there


def test_an_agent_that_may_not_set_the_status_is_not_told_to_keep_a_reason(w):
    _agent(w, "otto", w["ws"])
    brief = _as(w["owner"]).get(_url(w, "?agent=otto")).json()["talk"]["brief"]
    assert "set_output_status" not in brief and "`why`" not in brief and "to set it on the finding" in brief

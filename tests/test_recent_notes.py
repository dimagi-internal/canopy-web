"""A new session is pointed to the finding about the pull request or finding its prompt names (`brain.recent_notes`).

Two chats each measured the same change live, hours apart: the first had written its result on the finding, and nothing
pointed the second to it. The line says that a note was written and when, never what it says or that anything was
checked; and only to the turn's own agent, when it and everyone it works for may read that finding.
"""
from __future__ import annotations

import time
import uuid

import pytest
from asgiref.sync import async_to_sync
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.agents.models import Agent, AgentGrant, AgentProject
from apps.brain import findings
from apps.brain.models import BrainOutput, BrainRun
from apps.canopy_sessions.models import Session
from apps.contacts.models import Contact
from apps.events.models import Event
from apps.harness import caller_context, caller_tokens, turn_agent_tokens
from apps.harness.models import Runner, RunnerAssignment, SentToFix, Turn
from apps.harness.schemas import ClaimedTurnOut
from apps.mcp.server import mcp
from apps.workspaces.models import Workspace
from apps.workspaces.models import WorkspaceMembership as M
from tests._speed import limit
from tests.fixtures.brain_world import ago, capability, member, user
from tests.fixtures.built_once import built_once
from tests.fixtures.mcp_calls import as_token
from tests.fixtures.turns import asked_turn
from tests.token_helpers import bearer_client

pytestmark = pytest.mark.django_db
PR = "https://github.com/acme/web-shop/pull/41"
NOTE = "Merged (web-shop #41). Opened the page on the live site: the error is gone."


@built_once
def w():
    boss, editor = user("boss"), user("editor")
    ws = Workspace.objects.create(slug="acme", display_name="Acme", created_by=boss)
    member(boss, ws, M.OWNER)
    member(editor, ws)
    agents = {}
    box = Runner.objects.create(name="cloud-1", kind=Runner.CLOUD, owner=boss, workspace=ws,
                                last_heartbeat_at=timezone.now(), status=Runner.ONLINE)
    for slug, role in (("cee", M.ADMIN), ("dee", M.EDITOR)):
        login = user(f"{slug}_login")
        member(login, ws, role)
        agents[slug] = Agent.objects.create(slug=slug, name=slug.title(), owner=boss, workspace=ws, user=login)
        AgentGrant.objects.create(agent=agents[slug], kind=AgentGrant.PERSON, user=editor, role="read_write")
        RunnerAssignment.objects.create(agent=agents[slug], runner=box, rank=0)
    return {"boss": boss, "editor": editor, "ws": ws, "box": box, **agents,
            "sys": capability("sys", "system"), "proj": capability("proj", "project"),
            "coach": capability("coach", "individual", ("coach",))}


def _at(out, at):
    """`out`'s last change, and its line in the log, as if made `at`."""
    BrainOutput.objects.filter(pk=out.pk).update(checked_at=at, status_at=at)
    last = Event.objects.filter(source="brain.output", payload__output=out.pk).order_by("-pk").first()
    Event.objects.filter(pk=last.pk).update(last_seen_at=at)


def _finding(w, *, done=False, at=None, refs=(PR,), why=NOTE, learner="sys", acting=None, **kw):
    out = BrainOutput.objects.create(capability=w[learner], kind="finding", title="a private title", **{
        "workspace": w["ws"], "subject_type": "system", "subject": "acme", **kw})
    if done:
        findings.set_status(out, "done", by=w["boss"], acting=acting, refs=[{"kind": "pr", "url": r} for r in refs],
                            proof={"how": "prevents", "checked": "Opened the page twice: the error is gone."})
    else:
        findings.set_status(out, "accepted", by=w["boss"], acting=acting, why=why)
    _at(out, at or ago(hours=2))
    out.refresh_from_db()
    return out


def _turn(w, prompt, *, by="boss", agent="cee", **kw):
    if by is None:
        return Turn.objects.create(agent=w[agent], origin=Turn.ORIGIN_API, idempotency_key=uuid.uuid4().hex, prompt=prompt)
    return asked_turn(w[by], agent=w[agent], prompt=prompt, status=Turn.RUNNING, claimed_by=w["box"], **kw)


def _lines(env):
    return [t["use_when"] for t in env["situational_tools"]["tools"] if t["name"] == "get_output"]


def _told(turn):
    """What the claim of `turn` tells its agent."""
    return _lines(ClaimedTurnOut.resolve_caller_context(turn))


def _who_is_asking(token, turn):
    with as_token(token):
        got = async_to_sync(mcp.call_tool)("who_is_asking", {"turn_id": str(turn.pk)})
    return _lines(got.structured_content)


# ---- the line ------------------------------------------------------------------------

def test_a_new_session_is_pointed_to_the_finding_and_told_when_a_note_was_written(w):
    f = _finding(w)
    assert _told(_turn(w, f"Measure {PR} live")) == [
        f"before you check it again live: finding {f.pk} is about this and a note was written on it "
        f"{f.checked_at:%d %b %H:%M} UTC. Read it first; a new check is right after a later deploy or if asked for"]


@pytest.mark.parametrize("why", ["web-shop #41: Checked in CI only.", "web-shop #41. Tested: no", NOTE,
                                 "web-shop #41 to be deployed, then tested live.", "web-shop #41 is not built yet."])
def test_it_says_nothing_of_what_the_note_says_nor_that_anything_was_checked(w, why):
    f = _finding(w, why=why)
    [line] = _told(_turn(w, PR))
    assert "was checked" not in line and "tested" not in line.lower() and "CI" not in line and f.title not in line
    assert len(line) <= 240


@pytest.mark.parametrize("name", [
    PR, "acme/web-shop/pull/41", "web-shop#41", "web-shop #41", "web-shop PR #41", "web-shop PR 41",
    "web-shop pull request 41", "`web-shop#41`", "`web-shop` PR 41", "**web-shop #41**", "finding {pk}", "Finding #{pk}",
    "finding={pk}", "/brain/outputs/{pk}", "output_id={pk}", "findings 987654 and {pk}", "finding `{pk}`", "**finding {pk}**"])
@pytest.mark.parametrize("done", [True, False])
def test_however_the_prompt_names_it(w, name, done):
    f = _finding(w, done=done)
    [line] = _told(_turn(w, f"Prove that {name.format(pk=f.pk)} works"))
    assert f"finding {f.pk} is about this" in line


def test_a_turn_sent_to_fix_a_finding_names_it_without_a_word(w):
    f = _finding(w)
    turn, other = _turn(w, "Please fix it"), _turn(w, "Please fix it")
    SentToFix.objects.create(turn=turn, kind=SentToFix.FINDING, record_id=f.pk, sent_by=w["boss"], answers_for=w["boss"])
    SentToFix.objects.create(turn=other, kind=SentToFix.INVESTIGATION, record_id=f.pk, sent_by=w["boss"])
    assert len(_told(turn)) == 1 and _told(other) == []


def test_two_findings_on_one_pull_request_the_newest_is_named(w):
    _finding(w, at=ago(hours=5))
    new = _finding(w, at=ago(hours=1))
    _finding(w, at=ago(hours=3))
    [line] = _told(_turn(w, PR))
    assert f"finding {new.pk} " in line


def test_one_merged_into_another_leads_to_the_one_that_stands(w):
    kept, dup = _finding(w), _finding(w)
    BrainOutput.objects.filter(pk=dup.pk).update(status="duplicate", merged_into=kept)
    for prompt in (f"close finding {dup.pk}", PR):
        assert f"finding {kept.pk} " in _told(_turn(w, prompt))[0]


# ---- what is no recent note about it -----------------------------------------------------

def test_a_note_over_a_day_old_is_not_told(w):
    f = _finding(w, at=ago(hours=25))
    assert _told(_turn(w, f"finding {f.pk} {PR}")) == []


def test_its_status_sent_again_with_no_words_is_no_new_note(w):
    f = _finding(w, at=ago(hours=5))
    written = f.checked_at
    findings.set_status(f, "accepted", by=w["boss"])
    assert f"{written:%d %b %H:%M} UTC" in _told(_turn(w, PR))[0]
    old = _finding(w, why="web-shop #42", at=ago(days=3))
    findings.set_status(old, "accepted", by=w["boss"])
    assert _told(_turn(w, "web-shop #42")) == []
    findings.set_status(old, "accepted", by=w["boss"], why="web-shop #42 again")
    assert len(_told(_turn(w, "web-shop #42"))) == 1


def test_a_status_set_with_no_words_is_no_note(w):
    f = _finding(w, why="")
    assert _told(_turn(w, f"finding {f.pk}")) == []


@pytest.mark.parametrize("prompt", ["https://github.com/acme/other/pull/41", "other#41", "web-shop #42", "#41", "PR #41",
                                    "PR 41", "web-shop 41", "the web shop", "finding 987654", "findings", "outputs"])
def test_another_repo_or_number_is_another_thing(w, prompt):
    _finding(w, done=True)
    assert _told(_turn(w, prompt)) == []


def test_two_texts_that_say_only_pr_41_are_not_one_pull_request(w):
    _finding(w, why="Checked live: PR #41 holds.")
    assert _told(_turn(w, "Land PR #41")) == []


def test_a_one_word_repo_is_known_by_the_link(w):
    _finding(w, done=True, refs=["https://github.com/acme/shop/pull/7"])
    assert len(_told(_turn(w, "Land shop PR 7"))) == 1


def test_the_session_that_wrote_the_note_is_not_told_of_it_and_another_is(w):
    mine = Session.objects.create(workspace=w["ws"], agent=w["cee"], created_by=w["boss"])
    fixer = _turn(w, "work", canopy_session=mine)
    f = _finding(w, done=True, acting={"turn": str(fixer.pk), "agent": "cee"})
    assert _told(_turn(w, f"Is finding {f.pk} closed?", canopy_session=mine)) == []
    assert len(_told(_turn(w, f"Is finding {f.pk} closed?"))) == 1


# ---- who is told ------------------------------------------------------------------------

def test_only_when_the_agent_and_the_person_it_works_for_may_both_read_it(w):
    f = _finding(w)
    for prompt in (PR, f"finding {f.pk}"):
        assert len(_told(_turn(w, prompt))) == 1
        assert _told(_turn(w, prompt, by="editor")) == []            # the agent may, the person may not
        assert _told(_turn(w, prompt, agent="dee")) == []            # the person may, the agent may not
        assert _told(_turn(w, prompt, by=None)) == []                # nobody answers for it


def test_an_owner_acting_in_a_lower_role_is_not_told(w):
    _finding(w)
    assert _told(_turn(w, PR, origin_ref={"acts_as": "viewer"})) == []


def test_a_personal_projects_finding_is_not_told_to_its_agent_working_for_somebody_else(w):
    project = AgentProject.objects.create(agent=w["cee"], handle="garden", name="Garden", owner_user=w["editor"],
                                          workspace=w["ws"], visibility=AgentProject.PERSONAL)
    f = _finding(w, learner="proj", subject_type="project", subject=str(project.pk))
    assert len(_told(_turn(w, f"finding {f.pk}", by="editor"))) == 1
    assert _told(_turn(w, f"finding {f.pk}")) == []


def test_the_session_an_admin_agent_starts_for_an_owner_is_told_and_not_the_one_for_an_editor(w):
    _finding(w)
    for by, told in (("boss", 1), ("editor", 0)):
        client = bearer_client(turn_agent_tokens.issue(_turn(w, "work", by=by), w["box"])["token"])
        r = client.post("/api/harness/turns/", {"agent_slug": "cee", "origin": "api", "prompt": PR, "ownership": "managed",
                                                "idempotency_key": uuid.uuid4().hex}, content_type="application/json")
        assert r.status_code == 201 and "already_checked" not in r.json()
        assert len(_told(Turn.objects.get(pk=r.json()["id"]))) == told


# An envelope can be read again, and for another turn of the conversation, by whoever that conversation's token serves.

@pytest.mark.parametrize("who", ["contact", "confined", "full"])
def test_a_later_callers_token_does_not_read_the_line_of_an_earlier_turn(w, who):
    _finding(w)
    chat = Session.objects.create(workspace=w["ws"], agent=w["cee"], created_by=w["boss"])
    first = asked_turn(w["boss"], chat_session=chat, prompt=PR, status=Turn.DONE, finished_at=timezone.now(),
                       claimed_by=w["box"])
    assert len(_told(first)) == 1
    more = {"chat_session": chat, "prompt": "hello", "status": Turn.RUNNING, "claimed_by": w["box"]}
    if who == "contact":
        contact = Contact.objects.create(workspace=w["ws"], email="someone@example.org")
        second = asked_turn(None, capability="read", initiator_contact=contact, **{**more, "initiator_kind": "contact"})
    else:
        second = asked_turn(w["editor"], capability="read" if who == "confined" else "", **more)
    token = caller_tokens.mint(second, scoped=who == "full")
    assert _who_is_asking(token, first) == [] and _who_is_asking(token, second) == []


def test_a_token_reads_the_line_of_its_own_turn(w):
    project = AgentProject.objects.create(workspace=w["ws"], agent=w["cee"], handle="site", name="Site")
    f = _finding(w, learner="proj", subject_type="project", subject=str(project.pk))
    chat = Session.objects.create(workspace=w["ws"], agent=w["cee"], created_by=w["editor"])
    turn = asked_turn(w["editor"], chat_session=chat, prompt=f"finding {f.pk}", status=Turn.RUNNING, claimed_by=w["box"])
    assert len(_who_is_asking(caller_tokens.mint(turn, scoped=True), turn)) == 1


def test_an_envelope_built_for_nobody_in_particular_has_no_line_and_a_readers_is_judged_by_them(w):
    _finding(w)
    turn = _turn(w, PR)
    assert _lines(caller_context.build(turn)) == []
    assert _lines(caller_context.build(turn, reader_user=w["editor"])) == []
    login = bearer_client(turn_agent_tokens.issue(turn, w["box"])["token"])
    assert len(_lines(login.get(f"/api/harness/turns/{turn.pk}/caller-context").json()["envelope"])) == 1
    Turn.objects.filter(pk=turn.pk).update(status=Turn.DONE, finished_at=timezone.now())
    late = _turn(w, "another")                                       # the same agent, from another turn of its own
    login = bearer_client(turn_agent_tokens.issue(late, w["box"])["token"])
    assert _lines(login.get(f"/api/harness/turns/{turn.pk}/caller-context").json()["envelope"]) == []


def test_a_learning_runs_own_turn_is_told_nothing(w):
    project = AgentProject.objects.create(workspace=w["ws"], agent=w["cee"], handle="site", name="Site")
    f = _finding(w, learner="proj", subject_type="project", subject=str(project.pk))
    run = BrainRun.objects.create(capability=w["sys"], subject_type="system", subject="acme", purpose="learn")
    conv = Session.objects.create(workspace=w["ws"], agent=w["cee"], metadata={"brain_run": run.pk})
    asked = {"prompt": f"finding {f.pk}", "status": Turn.RUNNING, "claimed_by": w["box"]}
    assert _told(asked_turn(w["boss"], chat_session=conv, initiator_kind="system", initiator_via="brain-run",
                            initiator_assurance="internal", **asked)) == []
    assert len(_told(_turn(w, f"finding {f.pk}"))) == 1


def test_a_confined_a_contacts_a_sensitive_and_a_direct_turn_are_told_nothing(w, monkeypatch):
    _finding(w)
    assert _told(_turn(w, PR, capability="read")) == []
    contact = Contact.objects.create(workspace=w["ws"], email="someone@example.org")
    assert _told(_turn(w, PR, initiator_contact=contact)) == []
    direct = _turn(w, PR)                                            # it is a person's own, with no agent login
    Turn.objects.filter(pk=direct.pk).update(origin=Turn.ORIGIN_LOCAL)
    direct.refresh_from_db()
    assert _told(direct) == []
    turn = _turn(w, PR)
    assert len(_told(turn)) == 1
    monkeypatch.setattr("apps.harness.sensitivity.is_sensitive", lambda _t: True)
    assert _told(turn) == []


def test_a_finding_about_a_person_is_never_told_of(w):
    f = _finding(w, learner="coach", subject_type="person", subject=str(w["cee"].user.pk))
    assert _told(_turn(w, f"finding {f.pk} {PR}")) == []


def test_another_organisations_finding_is_not_told_even_to_those_in_both_nor_is_its_merge(w):
    other = Workspace.objects.create(slug="other", display_name="Other", created_by=w["boss"])
    for u in (w["boss"], w["cee"].user):
        member(u, other, M.OWNER)
    there = _finding(w, workspace=other)
    assert _told(_turn(w, f"{PR} finding {there.pk}")) == []
    here = _finding(w, why="Something else")
    BrainOutput.objects.filter(pk=there.pk).update(status="duplicate", merged_into=here)
    assert _told(_turn(w, f"finding {there.pk}")) == []


# ---- what it costs ------------------------------------------------------------------------

def _cost(turn):
    from apps.brain import recent_notes  # noqa: PLC0415 — so the rest of the file runs without it

    turn = Turn.objects.select_related("agent__user", "initiator_user").get(pk=turn.pk)
    with CaptureQueriesContext(connection) as ctx:
        line = recent_notes.line_for(turn, own_turn=True)
    return line, len(ctx)


def test_a_prompt_that_names_nothing_asks_only_whether_the_turn_was_sent_to_fix_something(w):
    _finding(w)
    assert _cost(_turn(w, "Carry on with the login page")) == ("", 1)


def test_the_queries_do_not_grow_with_the_findings(w):
    _finding(w)
    _cost(_turn(w, PR))
    line, one = _cost(_turn(w, PR))
    for _ in range(8):
        _finding(w)
    assert line and _cost(_turn(w, PR))[1] == one


def test_a_very_long_word_is_read_quickly(w):
    _finding(w)
    start = time.process_time()
    assert len(_told(_turn(w, "a" * 200_000 + f" {PR}"))) == 1
    assert time.process_time() - start < limit(3)


def test_an_error_does_not_cost_the_turn_its_envelope(w, monkeypatch):
    def broken(*_a, **_k):
        BrainOutput.objects.extra(where=["no_such_column = 1"]).count()

    monkeypatch.setattr("apps.brain.recent_notes._named", broken)
    assert _told(_turn(w, PR)) == []
    assert BrainOutput.objects.count() == 0                          # the transaction is still usable

"""A refusal, or an answer about "you", sends the agent that reads it the right way.

Each test is one case where an agent was refused, or answered, with words it could not act on. Nobody may do
more than before: beside each new sentence is a caller who may not know the thing exists and is told nothing.
"""
from __future__ import annotations

import uuid

import pytest
from django.contrib.auth import get_user_model
from django.utils import timezone
from fastmcp.exceptions import ToolError

from apps.agents.models import AgentAdmin, AgentCredential
from apps.approvals.models import ApprovalRequest
from apps.canopy_sessions import lineage_api
from apps.canopy_sessions.models import RunnerBinding, Session, SessionParticipant
from apps.harness.models import RunnerAccountList, RunnerAdmin, RunnerFleet, Turn
from apps.harness.testing import enrolled
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.mcp_calls import as_token, call_tool
from tests.fixtures.passkey_confirm import approve_approval, give_passkey
from tests.fixtures.session_ownership import _managed_child, w  # noqa: F401 — the fixture
from tests.fixtures.turns import agent_login, asked_turn
from tests.token_helpers import bearer_client, pat_client, pat_token

pytestmark = pytest.mark.django_db
User = get_user_model()
_WORLD = w
JSON = "application/json"
WHY = {"reason": "leaked", "used_for": "opening pull requests", "also_opens": "nothing else"}


def _outsider():
    """Signed in, in an organisation of their own."""
    user = User.objects.create_user("out", "out@else.org")
    ws = Workspace.objects.create(slug="else", display_name="Else", created_by=user)
    WorkspaceMembership.objects.create(workspace=ws, user=user, role=WorkspaceMembership.OWNER)
    return pat_client(user)


# ---- a turn's content, for the agent that started it -----------------------------------------------

def _scheduled_run(w, session):  # noqa: F811
    """Another agent's schedule, run now by Ada: canopy is its initiator, for the person who set it up."""
    return Turn.objects.create(canopy_session=session, agent=w["hal"], origin=Turn.ORIGIN_CANOPY_SCHEDULER,
                               prompt="the check", status=Turn.DONE, idempotency_key=uuid.uuid4().hex,
                               initiator_kind="system", initiator_user=w["jj"])


def test_a_turn_refusal_names_the_session_its_reader_can_open(w):  # noqa: F811
    child = _managed_child(w)
    turn = _scheduled_run(w, child)
    ada = pat_client(w["ada_login"])

    refused = ada.get(f"/api/harness/turns/{turn.pk}/messages")

    assert refused.status_code == 403
    said = refused.json()["detail"]
    assert f"/api/canopy-sessions/{child.pk}" in said and "canopy_sessions_get_session" in said
    assert ada.get(f"/api/canopy-sessions/{child.pk}").status_code == 200  # and it works


def test_a_turn_refusal_names_no_session_its_reader_cannot_open(w):  # noqa: F811
    theirs = Session.objects.create(workspace=w["ws"], agent=w["hal"], created_by=w["jj"], title="private")
    turn = _scheduled_run(w, theirs)
    refused = pat_client(w["ada_login"]).get(f"/api/harness/turns/{turn.pk}/messages")
    assert refused.status_code == 403 and str(theirs.pk) not in refused.content.decode()
    hidden = _outsider().get(f"/api/harness/turns/{turn.pk}/messages")
    assert hidden.status_code == 404 and str(theirs.pk) not in hidden.content.decode()


def test_a_turn_refusal_names_no_session_the_acting_site_does_not_offer(w, monkeypatch):  # noqa: F811
    """A site signed in as a person reaches its own agents' sessions only: the way out must be open to IT."""
    from apps.embedding import delegation  # noqa: PLC0415 — patched here only

    child = _managed_child(w)
    Session.objects.filter(pk=child.pk).update(agent=w["ada"])
    turn = _scheduled_run(w, child)
    ada = pat_client(w["ada_login"])
    url = f"/api/harness/turns/{turn.pk}/messages"
    assert str(child.pk) in ada.get(url).json()["detail"]
    monkeypatch.setattr(delegation, "offered_for", lambda _request: [w["hal"].pk])
    assert ada.get(f"/api/canopy-sessions/{child.pk}").status_code == 404
    refused = ada.get(url)
    assert refused.status_code == 403 and str(child.pk) not in refused.json()["detail"]


# ---- a machine the caller can see and may not manage -------------------------------------------------

def _machine_calls(c, box):
    base = f"/api/harness/runners/{box.pk}"
    return {
        "check": c.post(f"{base}/drill", data={}, content_type=JSON),
        "checks": c.get(f"{base}/drills"),
        "administer": c.get(f"{base}/admins"),
        "pause": c.post(f"{base}/pause", data={"note": ""}, content_type=JSON),
    }


def test_a_listed_machine_is_refused_by_role_not_as_missing(w):  # noqa: F811
    ada = pat_client(w["ada_login"])
    assert [r["id"] for r in ada.get("/api/harness/runners/").json()] == [str(w["box"].pk)]
    calls = _machine_calls(ada, w["box"])
    for name, r in calls.items():
        assert r.status_code == 403, (name, r.content)
        assert "jj@dimagi.com" in r.json()["detail"], name  # its owner, as the list says
    for name in ("check", "checks", "administer"):
        assert "grant_runner_admin" in calls[name].json()["detail"], name
    # What only the owner may do is not something a grant gives.
    assert "grant_runner_admin" not in calls["pause"].json()["detail"]
    # What the refusal names is what works.
    RunnerAdmin.objects.create(runner=w["box"], user=w["ada_login"])
    assert _machine_calls(ada, w["box"])["checks"].status_code == 200


def test_a_machine_the_caller_cannot_see_is_still_not_found(w):  # noqa: F811
    c = _outsider()
    for name, r in _machine_calls(c, w["box"]).items():
        assert r.status_code == 404 and w["box"].name not in r.content.decode(), name
    # Word for word what a machine that does not exist gets.
    missing = type(w["box"])(pk=uuid.uuid4())
    for name, r in _machine_calls(c, missing).items():
        assert r.json()["detail"] == _machine_calls(c, w["box"])[name].json()["detail"], name


def test_a_retired_machine_is_not_found_even_to_a_member(w):  # noqa: F811
    type(w["box"]).objects.filter(pk=w["box"].pk).update(status="retired")
    for name, r in _machine_calls(pat_client(w["ada_login"]), w["box"]).items():
        assert r.status_code == 404, name


def test_a_fleet_whose_machine_is_listed_is_refused_by_role(w):  # noqa: F811
    fleet = RunnerFleet.objects.create(
        name="spot", owner=w["jj"], workspace=w["ws"], status=RunnerFleet.ACTIVE,
        account_list=RunnerAccountList.objects.create(name="s", workspace=w["ws"], owner=w["jj"]))
    url = f"/api/harness/runner-fleets/{fleet.pk}"
    ada = pat_client(w["ada_login"])
    # No machine of it is listed to her: nothing says the fleet exists.
    assert ada.get(url).status_code == 404
    type(w["box"]).objects.filter(pk=w["box"].pk).update(fleet=fleet)
    refused = ada.get(url)
    assert refused.status_code == 403
    assert "jj@dimagi.com" in refused.json()["detail"] and "grant_runner_fleet_admin" in refused.json()["detail"]
    # The address it gives is the one on the machine's row, whoever the fleet is recorded to.
    RunnerFleet.objects.filter(pk=fleet.pk).update(owner=User.objects.create_user("hid", "hidden@dimagi.com"))
    assert "hidden@" not in ada.get(url).content.decode()
    RunnerFleet.objects.filter(pk=fleet.pk).update(owner=w["jj"])
    check = _machine_calls(ada, w["box"])["check"].json()["detail"]
    assert "grant_runner_fleet_admin" in check
    size = ada.put(f"{url}/size", data={"min_members": 1, "max_members": 2}, content_type=JSON)
    assert size.status_code == 403 and "grant_runner_fleet_admin" not in size.json()["detail"]
    assert _outsider().get(url).status_code == 404


def _member_of_two(w, *, home=True):  # noqa: F811
    """jj's box lives in dimagi and serves a second workspace of jj's. Returns jj's client."""
    second = Workspace.objects.create(slug="second", display_name="Second", created_by=w["jj"])
    WorkspaceMembership.objects.create(workspace=second, user=w["jj"], role=WorkspaceMembership.OWNER)
    enrolled(w["box"], second)
    if not home:
        WorkspaceMembership.objects.filter(workspace=w["ws"], user=w["jj"]).delete()
    return pat_client(w["jj"])


def test_an_owner_at_another_workspaces_address_is_given_the_right_one(w):  # noqa: F811
    jj = _member_of_two(w)
    url = f"/harness/runners/{w['box'].pk}/pause"
    assert str(w["box"].pk) in [r["id"] for r in jj.get("/api/w/second/harness/runners/").json()]
    refused = jj.post(f"/api/w/second{url}", data={"note": ""}, content_type=JSON)
    said = refused.json()["detail"]
    assert refused.status_code == 403 and f"/api/w/dimagi/harness/runners/{w['box'].pk}" in said, said
    assert "Ask" not in said and "jj@dimagi.com" not in said
    assert jj.post(f"/api/w/dimagi{url}", data={"note": ""}, content_type=JSON).status_code == 200  # and it works
    assert jj.post(f"/api{url}", data={"note": ""}, content_type=JSON).status_code == 200


def test_an_owner_no_address_works_for_gets_the_old_answer(w):  # noqa: F811
    jj = _member_of_two(w, home=False)
    for prefix in ("/api/w/second", "/api"):
        r = jj.post(f"{prefix}/harness/runners/{w['box'].pk}/pause", data={"note": ""}, content_type=JSON)
        assert r.status_code == 404 and r.json()["detail"] == "runner not found", (prefix, r.content)


@pytest.mark.parametrize("what", ["agents", "github-readiness"])
def test_what_a_listed_machine_runs_is_refused_by_role(w, what):  # noqa: F811
    url = f"/api/harness/runners/{w['box'].pk}/{what}"
    refused = pat_client(w["ada_login"]).get(url)
    assert refused.status_code == 403 and "jj@dimagi.com" in refused.json()["detail"]
    hidden = _outsider().get(url)
    assert hidden.status_code == 404 and hidden.json()["detail"] == "runner not found"
    assert pat_client(w["jj"]).get(url).status_code == 200


def test_a_box_is_never_answered_403_about_what_it_runs(w, rf):  # noqa: F811
    """A box reads a 403 here as "my login is refused" and waits; "not found" lets it start."""
    from ninja.errors import HttpError  # noqa: PLC0415 — only this one needs it

    from apps.harness import api_runners_credentials  # noqa: PLC0415 — as above

    request = rf.get("/")
    request.user, request.workspace_slug, request.runner_token = w["ada_login"], None, object()
    for view in (api_runners_credentials.runner_agents, api_runners_credentials.runner_github_readiness):
        with pytest.raises(HttpError) as refused:
            view(request, w["box"].pk)
        assert refused.value.status_code == 404


def test_retiring_into_a_fleet_says_who_may(w):  # noqa: F811
    """mate owns a machine and sees one of jj's fleet: the fleet exists, for somebody else to retire into."""
    fleet = RunnerFleet.objects.create(
        name="spot", owner=w["jj"], workspace=w["ws"], status=RunnerFleet.ACTIVE,
        account_list=RunnerAccountList.objects.create(name="s", workspace=w["ws"], owner=w["jj"]))
    mine = type(w["box"]).objects.create(name="mine", kind="cloud", owner=w["mate"], workspace=w["ws"], status="online")
    mate = pat_client(w["mate"])

    def retire():
        return mate.post(f"/api/harness/runners/{mine.pk}/retire-into-fleet", data={"fleet_id": str(fleet.pk)},
                         content_type=JSON)

    unseen = retire()
    assert unseen.status_code == 404 and unseen.json()["detail"] == "fleet not found"
    type(w["box"]).objects.filter(pk=w["box"].pk).update(fleet=fleet)
    refused = retire()
    assert refused.status_code == 403 and "jj@dimagi.com" in refused.json()["detail"], refused.content
    assert "into it" in refused.json()["detail"]


# ---- whose view "started by you" is ------------------------------------------------------------------

def test_started_by_you_says_who_you_is_and_the_info_says_who_started_it(w):  # noqa: F811
    child = _managed_child(w)
    Turn.objects.create(canopy_session=child, agent=w["hal"], origin=Turn.ORIGIN_API, prompt="x", status=Turn.DONE,
                        idempotency_key=uuid.uuid4().hex, initiator_kind="user", initiator_user=w["ada_login"],
                        origin_ref={"on_behalf_of": {"user_id": w["jj"].pk, "email": "jj@dimagi.com"}})
    info = pat_client(w["ada_login"]).get(f"/api/canopy-sessions/{child.pk}/info").json()
    assert info["session"]["started_by_you_is_about"] == "ada@dimagi-ai.com"
    assert info["started_by"] == {"kind": "agent", "name": "Ada", "for_name": "jj@dimagi.com"}


def test_whom_an_agent_started_it_for_is_hidden_with_its_turns_words(w):  # noqa: F811
    """A reader the turn row hides the asker from is not told them by the session either."""
    child = _managed_child(w)
    Turn.objects.create(canopy_session=child, agent=w["hal"], origin=Turn.ORIGIN_API, prompt="x", status=Turn.DONE,
                        idempotency_key=uuid.uuid4().hex, initiator_kind="user", initiator_user=w["ada_login"],
                        origin_ref={"on_behalf_of": {"user_id": w["jj"].pk}})
    SessionParticipant.objects.create(session=child, user=w["mate"], role=SessionParticipant.VIEWER)
    info = pat_client(w["mate"]).get(f"/api/canopy-sessions/{child.pk}/info").json()
    assert info["turns"][0]["content_hidden"] and info["turns"][0]["initiator"]["on_behalf_of"] is None
    assert info["started_by"] == {"kind": "agent", "name": "Ada", "for_name": ""}


def test_a_check_canopy_started_is_not_said_to_be_its_accountable_persons(w):  # noqa: F811
    s = Session.objects.create(workspace=w["ws"], agent=w["hal"], origin=Session.ORIGIN_RUNNER, title="check")
    RunnerBinding.objects.create(session=s, runner=w["box"], session_key="k")
    _scheduled_run(w, s)
    info = pat_client(w["jj"]).get(f"/api/canopy-sessions/{s.pk}/info").json()
    assert info["started_by"] == {"kind": "canopy", "name": "", "for_name": "jj@dimagi.com"}


def _acting_as(w, person, *, by=None):  # noqa: F811
    """A client of Ada's under an act-as permission `person` approved, in a turn of theirs."""
    passkey = give_passkey(person)
    ada = agent_login(w["ada"], w["box"], by=person)
    asked = ada.post("/api/me/act-as-requests/", data={"reason": "open it", "scope": "write"}, content_type=JSON)
    assert asked.status_code == 201, asked.content
    filed = ApprovalRequest.objects.get(idempotency_key=f"agent.act_as:{asked.json()['id']}")
    assert approve_approval(person, filed.pk, auth=passkey, choice="write").status_code == 200
    return bearer_client(ada.post(f"/api/me/act-as-requests/{asked.json()['id']}/collect").json()["token"])


def test_a_session_an_agent_opened_as_a_person_is_the_agents(w):  # noqa: F811
    made = _acting_as(w, w["jj"]).post("/api/canopy-sessions/", data={"agent_slug": "hal", "title": "x",
                                       "ownership": "managed"}, content_type=JSON)
    assert made.status_code in (200, 201), made.content
    session = Session.objects.get(pk=made.json()["id"])
    assert session.created_by == w["jj"]  # what made the answer wrong
    info = pat_client(w["jj"]).get(f"/api/canopy-sessions/{session.pk}/info").json()
    assert info["started_by"] == {"kind": "agent", "name": "Ada", "for_name": "jj@dimagi.com"}


@pytest.mark.parametrize("credential", ["act_as", "caller_token"])
def test_a_session_whose_first_turn_an_agent_sent_as_a_person_is_the_agents(w, credential):  # noqa: F811
    s = Session.objects.create(workspace=w["ws"], agent=w["hal"], origin=Session.ORIGIN_RUNNER, title="run")
    SessionParticipant.objects.create(session=s, user=w["mate"], role=SessionParticipant.VIEWER)
    Turn.objects.create(canopy_session=s, agent=w["hal"], origin=Turn.ORIGIN_API, prompt="x", status=Turn.DONE,
                        idempotency_key=uuid.uuid4().hex, initiator_kind="user", initiator_user=w["jj"],
                        initiator_assurance=credential, provenance={"credential": {
                            "type": credential, "id": "g", "label": "ada as jj@dimagi.com", "acting_agent": "ada"}})
    url = f"/api/canopy-sessions/{s.pk}/info"
    assert pat_client(w["jj"]).get(url).json()["started_by"] == {
        "kind": "agent", "name": "Ada", "for_name": "jj@dimagi.com"}
    # Which agent is in the turn's record, which this reader is not given: still never said to be the person.
    assert pat_client(w["mate"]).get(url).json()["started_by"] == {
        "kind": "agent", "name": "", "for_name": "jj@dimagi.com"}


def _pressed(w, by: str):  # noqa: F811
    s = Session.objects.create(workspace=w["ws"], agent=w["hal"], origin=Session.ORIGIN_RUNNER, title="check")
    SessionParticipant.objects.create(session=s, user=w["mate"], role=SessionParticipant.VIEWER)
    turn = _scheduled_run(w, s)
    Turn.objects.filter(pk=turn.pk).update(provenance={"clicked_by": by}, initiator_via="schedule:1:manual")
    return f"/api/canopy-sessions/{s.pk}/info"


def test_a_schedule_an_agent_ran_now_was_started_by_that_agent(w):  # noqa: F811
    url = _pressed(w, "ada@dimagi-ai.com")
    assert pat_client(w["jj"]).get(url).json()["started_by"] == {
        "kind": "agent", "name": "Ada", "for_name": "jj@dimagi.com"}
    # Who pressed is part of the turn's log: a reader who is not given it hears nothing of her.
    seen = pat_client(w["mate"]).get(url)
    assert seen.json()["started_by"] == {"kind": "canopy", "name": "", "for_name": "jj@dimagi.com"}
    assert "Ada" not in str(seen.json()["started_by"]) and "ada@" not in seen.content.decode()


def test_a_schedule_an_agent_ran_now_signed_in_as_a_person(w):  # noqa: F811
    url = _pressed(w, "mate@dimagi.com")
    Turn.objects.filter(initiator_via="schedule:1:manual").update(provenance={
        "clicked_by": "mate@dimagi.com", "credential": {"type": "act_as", "id": "g", "acting_agent": "ada"}})
    assert pat_client(w["jj"]).get(url).json()["started_by"] == {
        "kind": "agent", "name": "Ada", "for_name": "mate@dimagi.com"}


def test_a_schedule_a_person_or_a_job_ran_now(w):  # noqa: F811
    assert pat_client(w["jj"]).get(_pressed(w, "mate@dimagi.com")).json()["started_by"] == {
        "kind": "person", "name": "mate@dimagi.com", "for_name": ""}
    assert pat_client(w["jj"]).get(_pressed(w, "job nightly")).json()["started_by"]["kind"] == "canopy"


# ---- writing in a session of the person who asked ----------------------------------------------------

def _persons_session(w, *, reader):  # noqa: F811
    s = Session.objects.create(workspace=w["ws"], agent=w["hal"], created_by=w["jj"], title="mine")
    SessionParticipant.objects.create(session=s, user=reader, role=SessionParticipant.VIEWER)
    return s


def _send(client, session):
    return client.post(f"/api/canopy-sessions/{session.pk}/send", data={"text": "hello"}, content_type=JSON)


def test_an_agent_refused_in_its_askers_session_is_told_to_ask_to_act_as_them(w):  # noqa: F811
    give_passkey(w["jj"])
    session = _persons_session(w, reader=w["ada_login"])
    ada = agent_login(w["ada"], w["box"], by=w["jj"])
    r = _send(ada, session)
    assert r.status_code == 403, r.content
    said = r.json()["detail"]
    assert "ou can read this session but not act in it" in said
    assert "canopy act-as request" in said and "--scope write" in said and "every session" in said
    # And it is a request canopy takes.
    asked = ada.post("/api/me/act-as-requests/", data={"reason": "send your message", "scope": "write"},
                     content_type=JSON)
    assert asked.status_code == 201, asked.content


def test_act_as_is_not_named_where_it_would_not_work(w):  # noqa: F811
    session = _persons_session(w, reader=w["ada_login"])
    # A stored token acts for nobody.
    assert "act-as" not in _send(pat_client(w["ada_login"]), session).json()["detail"]
    # The person asking could not write there either.
    assert "act-as" not in _send(agent_login(w["ada"], w["box"], by=w["mate"]), session).json()["detail"]
    # They have no passkey to approve with: said, with what fixes it.
    said = _send(agent_login(w["ada"], w["box"], by=w["jj"]), session).json()["detail"]
    assert "canopy act-as request" not in said and "no passkey" in said


def test_an_unattended_turn_is_told_why_act_as_is_closed_to_it(w):  # noqa: F811
    from apps.harness import turn_agent_tokens

    give_passkey(w["jj"])
    session = _persons_session(w, reader=w["ada_login"])
    turn = asked_turn(w["jj"], agent=w["ada"], prompt="x", status=Turn.RUNNING, claimed_by=w["box"], turn_mode="auto")
    said = _send(bearer_client(turn_agent_tokens.issue(turn, w["box"])["token"]), session).json()["detail"]
    assert "canopy act-as request" not in said and "unreviewed" in said


def test_a_person_refused_in_a_session_hears_nothing_about_act_as(w):  # noqa: F811
    session = _persons_session(w, reader=w["mate"])
    assert "act-as" not in _send(pat_client(w["mate"]), session).json()["detail"]


def _new_thread(client, session):
    return client.post("/api/canopy-sessions/slack/new-thread", data={"session_id": str(session.pk), "summary": "moved"},
                       content_type=JSON)


def _transfer(client, session):
    return client.post(f"/api/canopy-sessions/{session.pk}/transfer", data={"runner": "cloud-1"}, content_type=JSON)


@pytest.mark.parametrize("write", [_new_thread, _transfer])
def test_moving_an_askers_session_or_its_thread_names_act_as_too(w, write):  # noqa: F811
    give_passkey(w["jj"])
    session = _persons_session(w, reader=w["ada_login"])
    r = write(agent_login(w["ada"], w["box"], by=w["jj"]), session)
    assert r.status_code == 403 and "canopy act-as request" in r.json()["detail"], r.content
    # Not where it would not work, and not to a person.
    assert "act-as" not in write(agent_login(w["ada"], w["box"], by=w["mate"]), session).json()["detail"]
    SessionParticipant.objects.create(session=session, user=w["mate"], role=SessionParticipant.VIEWER)
    r = write(pat_client(w["mate"]), session)
    assert r.status_code == 403 and "act-as" not in r.json()["detail"]


# ---- the report a parent conversation gets -----------------------------------------------------------

@pytest.mark.parametrize("kind,short", [("progress", True), ("final", False), ("blocked", False), ("decided", False)])
def test_only_an_interim_report_is_asked_to_be_short(w, kind, short):  # noqa: F811
    child = _managed_child(w)
    said = lineage_api.report_prompt(child, w["jj"], "Built the form. PR 3 is open.", kind=kind, agent=w["hal"])
    assert ("two or three lines" in said) is short
    assert ("keep every result" in said) is (not short)
    assert f"/sessions/{child.pk}" in said and "Built the form. PR 3 is open." in said
    if short:
        assert "what changed" in said and "needed from the person" in said


def _report(w, child, **body):  # noqa: F811
    from tests.fixtures.session_ownership import _reports_in_parent  # noqa: PLC0415 — only these need it

    r = pat_client(w["ada_login"]).post("/api/canopy-sessions/lineage/report-back", data={
        "session_id": str(child.pk), **body}, content_type=JSON)
    assert r.status_code == 200, r.content
    return _reports_in_parent(w).order_by("-created_at").first().prompt


def test_an_interim_report_keeps_the_question_nobody_has_answered(w, settings):  # noqa: F811
    settings.CHAT_STUB_EXECUTOR = False  # the reports wait in the parent, whose own turn is running
    child = _managed_child(w)
    before = _report(w, child, summary="Started.", kind="progress")
    assert "waiting for an answer" not in before
    _report(w, child, summary="May I ship it?", kind="blocked")
    for words in ("Built the form.", "Tests pass."):  # every one, not only the first
        said = _report(w, child, summary=words, kind="progress")
        assert "not the report" in said and "waiting for an answer" in said, said
        assert "Leave out everything else" not in said
    # Answered: the next interim report is news again.
    Turn.objects.create(chat_session=child, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="yes", status=Turn.DONE,
                        idempotency_key=uuid.uuid4().hex, initiator_kind="user", initiator_user=w["jj"])
    assert "waiting for an answer" not in _report(w, child, summary="Shipping.", kind="progress")


# ---- a lent GitHub token -------------------------------------------------------------------------------

def _ask_secret(w, name):  # noqa: F811
    return pat_client(w["ada_login"]).post("/api/agents/ada/secret-requests", data={"name": name, **WHY},
                                           content_type=JSON)


@pytest.mark.parametrize("name", ["github-token", "GITHUB_TOKEN", "GH_TOKEN", "github-pat"])
def test_asking_for_a_lent_github_token_names_how_it_is_replaced(w, name):  # noqa: F811
    type(w["ada"]).objects.filter(pk=w["ada"].pk).update(repo_url="https://github.com/acme/ada", runtime_secrets=[])
    r = _ask_secret(w, name)
    assert r.status_code == 422 and r.json()["error"] == "not_declared"
    said = r.json()["detail"]
    assert "jj@dimagi.com" in said  # nobody lent one yet: its owner can
    assert "https://github.com/settings/personal-access-tokens/new?" in said and "target_name=acme" in said
    assert "/w/dimagi/agents/ada/settings/accounts#cred-github" in said
    assert "https://github.com/settings/personal-access-tokens " in said and "canopy ada" in said  # the old one


@pytest.mark.parametrize("name", ["GITHUB_ACCESS_TOKEN", "GITHUB_PERSONAL_ACCESS_TOKEN", "GITHUB_API_TOKEN",
                                  "ADA_GITHUB_TOKEN", "ada-github-token", "github", "GitHub"])
def test_every_name_a_lent_github_token_goes_by_is_known(w, name):  # noqa: F811
    _lend(w, w["jj"])
    said = _ask_secret(w, name).json()["detail"]
    assert "#cred-github" in said and "jj@dimagi.com" in said


@pytest.mark.parametrize("name", ["github", "HAL_GITHUB_TOKEN", "GITHUB_APP_KEY", "GITHUB_TOKEN_URL", "MY_API_TOKEN"])
def test_a_name_that_is_not_this_agents_lent_token_is_told_what_it_was_told_before(w, name):  # noqa: F811
    if name != "github":  # with nobody's token lent, `github` could be anything
        _lend(w, w["jj"])
    said = _ask_secret(w, name).json()["detail"]
    assert "Security tab" in said and "#cred-github" not in said


def _lend(w, person, **fields):  # noqa: F811
    return AgentCredential.objects.create(**{
        "agent": w["ada"], "name": "github-token", "account": "delegated", "provider": "github",
        "delegated_by": person, "value_zk": "zks1:x", "kv": 0, **fields})


def test_a_lender_who_can_no_longer_lend_is_not_the_one_to_ask(w):  # noqa: F811
    _lend(w, w["mate"])  # an editor: was an admin of ada, is not now
    said = _ask_secret(w, "GITHUB_TOKEN").json()["detail"]
    assert "no longer an admin of ada" in said and "send mate@" not in said and "send jj@dimagi.com" in said
    AgentAdmin.objects.create(agent=w["ada"], user=w["mate"])
    said = _ask_secret(w, "GITHUB_TOKEN").json()["detail"]
    assert "no longer an admin" not in said and "send mate@dimagi.com" in said


def test_another_lent_credential_whose_lender_can_no_longer_lend(w):  # noqa: F811
    _lend(w, w["mate"], name="google-token", provider="google")
    said = _ask_secret(w, "google-token").json()["detail"]
    assert "no longer an admin of ada" in said and "an admin of ada must lend" in said and "only they" not in said


@pytest.mark.parametrize("name", ["GITHUB_TOKEN", "github", "google-token"])
@pytest.mark.parametrize("who", ["contact", "guest", "mail"])
def test_in_a_visitors_chat_the_lender_is_not_named(w, name, who):  # noqa: F811
    from apps.contacts.models import Contact  # noqa: PLC0415 — only this one needs it

    _lend(w, w["jj"])
    _lend(w, w["jj"], name="google-token", provider="google")
    chat = Session.objects.create(workspace=w["ws"], agent=w["ada"], title="visit")
    head = {"HTTP_X_CANOPY_PARENT_SESSION": str(chat.pk)}
    if who == "guest":
        chat.created_by = User.objects.create_user("g", "guest@else.org")
        chat.save(update_fields=["created_by"])
    else:
        contact = Contact.objects.create(workspace=w["ws"], email="visitor@else.org")
        if who == "contact":
            chat.contact = contact
            chat.save(update_fields=["contact"])
        else:
            turn = Turn.objects.create(agent=w["ada"], origin=Turn.ORIGIN_EMAIL, prompt="x", status=Turn.RUNNING,
                                       idempotency_key=uuid.uuid4().hex, initiator_kind="contact",
                                       initiator_contact=contact)
            head = {"HTTP_X_CANOPY_PARENT_TURN": str(turn.pk)}
    r = pat_client(w["ada_login"]).post("/api/agents/ada/secret-requests", data={"name": name, **WHY},
                                        content_type=JSON, **head)
    said = r.json()["detail"]
    assert r.status_code == 409 and r.json()["error"] == "contact_chat", said
    assert f"Don't ask for {name} in the conversation" in said and "@" not in said and "github.com" not in said


def _turn_asked_by(w, person, **fields):  # noqa: F811
    return Turn.objects.create(**{
        "agent": None if "chat_session" in fields else w["ada"], "origin": Turn.ORIGIN_API, "prompt": "x",
        "status": Turn.RUNNING, "idempotency_key": uuid.uuid4().hex, "initiator_kind": "user",
        "initiator_user": person, **fields})


@pytest.mark.parametrize("name", ["GITHUB_TOKEN", "google-token"])
@pytest.mark.parametrize("how", ["guest in a member's chat", "guest and no chat", "for a guest", "only the chat is named",
                                 "a turn's login", "outsider"])
def test_whoever_asked_the_turn_decides_whether_the_lender_is_named(w, name, how):  # noqa: F811
    from apps.harness import turn_agent_tokens  # noqa: PLC0415 — only this one needs it

    _lend(w, w["jj"])
    _lend(w, w["jj"], name="google-token", provider="google")
    guest = User.objects.create_user("g", "guest@else.org")
    if how != "outsider":
        WorkspaceMembership.objects.create(user=guest, workspace=w["ws"], role=WorkspaceMembership.GUEST)
    chat = Session.objects.create(workspace=w["ws"], agent=w["ada"], title="team", created_by=w["jj"])
    client, head = pat_client(w["ada_login"]), {}
    if how == "for a guest":  # another agent sent it on, with whom it was for
        turn = _turn_asked_by(w, w["hal"].user or w["ada_login"], origin_ref={"on_behalf_of": {"user_id": guest.pk}})
    elif how in ("guest and no chat", "a turn's login", "outsider"):
        turn = _turn_asked_by(w, guest, claimed_by=w["box"])
    else:
        turn = _turn_asked_by(w, guest, chat_session=chat)
    if how == "a turn's login":
        client = bearer_client(turn_agent_tokens.issue(turn, w["box"])["token"])
    elif how == "only the chat is named":
        head = {"HTTP_X_CANOPY_PARENT_SESSION": str(chat.pk)}
    else:
        head = {"HTTP_X_CANOPY_PARENT_TURN": str(turn.pk)}
    r = client.post("/api/agents/ada/secret-requests", data={"name": name, **WHY}, content_type=JSON, **head)
    said = r.json()["detail"]
    assert r.status_code == 409 and "@" not in said and "github.com" not in said, said

    # A member's own turn, there or with no chat, is told whom to ask.
    Turn.objects.filter(pk=turn.pk).update(status=Turn.DONE)
    for where in ({"chat_session": chat}, {}):
        turn = _turn_asked_by(w, w["mate"], **where)
        r = pat_client(w["ada_login"]).post("/api/agents/ada/secret-requests", data={"name": name, **WHY},
                                            content_type=JSON, HTTP_X_CANOPY_PARENT_TURN=str(turn.pk))
        assert r.status_code == 422 and "jj@dimagi.com" in r.json()["detail"], r.content


def test_another_lent_credential_names_who_lent_it(w):  # noqa: F811
    AgentCredential.objects.create(agent=w["ada"], name="google-token", account="delegated", provider="google",
                                   delegated_by=w["mate"], value_zk="zks1:x", kv=0)
    said = _ask_secret(w, "google-token").json()["detail"]
    assert "mate@dimagi.com" in said and "/agents/ada/settings/accounts" in said and "github.com" not in said


def test_another_undeclared_name_is_told_what_it_was_told_before(w):  # noqa: F811
    said = _ask_secret(w, "KINDORA_KEY").json()["detail"]
    assert "Security tab" in said and "github.com" not in said


def test_a_github_token_the_agent_does_declare_is_still_asked_for(w):  # noqa: F811
    type(w["ada"]).objects.filter(pk=w["ada"].pk).update(runtime_secrets=["GITHUB_TOKEN"])
    assert _ask_secret(w, "GITHUB_TOKEN").status_code == 200


# ---- a person's yes that cannot travel ------------------------------------------------------------------

def _dispatch(client):
    return client.post("/api/harness/turns/", data={
        "agent_slug": "ada", "origin": "api", "idempotency_key": uuid.uuid4().hex, "prompt": "release", "ownership":
        "managed", "approved": "release the fixes"}, content_type=JSON)


def _in_turn(w, *, after=None, **fields):  # noqa: F811
    from apps.harness import turn_agent_tokens

    turn = asked_turn(w["jj"], agent=w["ada"], prompt="x", status=Turn.RUNNING, claimed_by=w["box"], **fields)
    client = bearer_client(turn_agent_tokens.issue(turn, w["box"])["token"])
    if after:
        Turn.objects.filter(pk=turn.pk).update(**after)
    return client


def test_a_yes_refused_for_the_login_says_only_that(w):  # noqa: F811
    r = _dispatch(pat_client(w["ada_login"]))
    assert r.status_code == 403
    said = r.json()["detail"]
    assert "stored token" in said and "`canopy whoami`" in said
    assert "finished" not in said and "confined" not in said and "nobody asked" not in said


@pytest.mark.parametrize("after,says,not_says", [
    ({"status": "done", "finished_at": timezone.now()}, "no longer running", "stored token"),
    ({"capability": "read"}, "confined", "stored token"),
    ({"initiator_kind": "system", "initiator_assurance": "internal"}, "not started by a person", "no longer running"),
    ({"initiator_assurance": "widget"}, "not verified", "no longer running"),
])
def test_a_yes_refused_for_the_turn_names_the_one_condition(w, after, says, not_says):  # noqa: F811
    r = _dispatch(_in_turn(w, after=after))
    assert r.status_code == 403, r.content
    said = r.json()["detail"]
    assert says in said and not_says not in said and "approved is refused" in said


def _over_mcp(raw, **body):
    with as_token(raw), pytest.raises(ToolError) as refused:
        call_tool("enqueue_turn", {"agent_slug": "ada", "origin": "api", "idempotency_key": uuid.uuid4().hex,
                                   "prompt": "release", "ownership": "managed", "approved": "release the fixes", **body})
    return str(refused.value)


def _turn_token(w, *, after=None, **fields):  # noqa: F811
    from apps.harness import turn_agent_tokens  # noqa: PLC0415 — as `_in_turn`

    turn = asked_turn(fields.pop("by", w["jj"]), agent=w["ada"], prompt="x", status=Turn.RUNNING,
                      claimed_by=w["box"], **fields)
    raw = turn_agent_tokens.issue(turn, w["box"])["token"]
    Turn.objects.filter(pk=turn.pk).update(**(after or {"prompt": "x"}))
    return raw


def test_a_yes_the_command_line_carries_is_refused_over_mcp_for_the_door(w):  # noqa: F811
    raw = _turn_token(w)
    said = _over_mcp(raw)
    assert "could not tell which person" not in said and "stored token" not in said
    assert "cannot carry a person's yes" in said
    assert "canopy agent dispatch" in said and "--approved" in said and "file_approval" in said
    assert not Turn.objects.filter(prompt__startswith="release").exists()
    # And the step it names works, on the same login.
    assert _dispatch(bearer_client(raw)).status_code == 201


def test_over_mcp_a_yes_no_door_would_carry_is_refused_for_that(w):  # noqa: F811
    """Naming the command line would send the agent into a second refusal."""
    confined = _over_mcp(_turn_token(w, after={"initiator_kind": "system", "initiator_assurance": "internal"}))
    assert "not started by a person" in confined and "canopy agent dispatch" not in confined
    # Asked by someone whose yes does not approve the agent's outbound.
    said = _over_mcp(_turn_token(w, by=w["mate"]))
    assert "does not approve ada's outbound" in said and "canopy agent dispatch" not in said


def test_over_mcp_a_step_that_sends_it_again_names_the_door_that_takes_it(w):  # noqa: F811
    over = _over_mcp(_turn_token(w, after={"status": "done", "finished_at": timezone.now()}))
    assert "no longer running" in over and "canopy agent dispatch" in over
    stored = _over_mcp(pat_token(w["ada_login"]))
    assert "stored token" in stored and "canopy agent dispatch" in stored

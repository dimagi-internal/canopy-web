"""A message to an agent its sender may not use is answered at once, where it was sent: with the send, and in the
conversation's own status (the host site's panel and canopy's chat draw the same one), which also survives a reload.

Each case is a real send through a route a person, an agent or a site's visitor uses. What the words may hold is part
of the case: no address, nobody on the list, and nothing on a turn that ended for any other reason.
"""
from __future__ import annotations

from unittest import mock

import pytest
from django.test import Client

from apps.agents import refusals, roles, turn_context
from apps.agents.models import AgentAdmin, AgentGrant
from apps.canopy_sessions import status_feed
from apps.canopy_sessions.models import Session, SessionParticipant
from apps.harness import claim, services
from apps.harness import runner_requirements as rr
from apps.harness import turn_status as ts
from apps.harness.models import Turn
from apps.tokens.models import AppCredential, AppCredentialAgent
from apps.workspaces.models import Workspace, WorkspaceMembership
from apps.workspaces.testing import a_member, a_workspace
from tests.access_helpers import allow
from tests.fixtures.accounts import logged_in
from tests.fixtures.contact_websocket import _contact_token
from tests.fixtures.contact_websocket import _world as _contact_world
from tests.fixtures.turn_context import _chat
from tests.fixtures.turn_context_claims import _enqueue
from tests.token_helpers import bearer_client, delegated_headers, pat_client

pytestmark = pytest.mark.django_db

NO_ACCESS = ("the sender of this message does not have access to agent. agent's owner or an admin of it can give "
             "them access; then send the message again.")
NOT_HERE = ("the sender's access to agent does not cover this conversation. agent's owner or an admin of it can "
            "change that; then send the message again.")


@pytest.fixture()
def world(claim_world, settings):
    settings.CHAT_STUB_EXECUTOR = False  # as in production: a message waits for a runner
    return claim_world


def _post(client, path, body, **headers):
    r = client.post(path, data=body, content_type="application/json", **headers)
    assert r.status_code == 200, r.content
    return r.json()


def _ask(client, *, text="hello", session=None, **headers):
    """Start a chat with the agent (unless in one) and say something, as a site's page or a tool does."""
    sid = session or _post(client, "/api/w/connect/canopy-sessions/", {"agent_slug": "agent"}, **headers)["id"]
    return sid, _post(client, f"/api/canopy-sessions/{sid}/send", {"text": text}, **headers)


def _detail(client, sid, **headers):
    """What the conversation shows of its last message, read as its page does on load."""
    return client.get(f"/api/canopy-sessions/{sid}", **headers).json()["turn_status"]


def _claim(world, turn_id):
    Turn.objects.filter(pk=turn_id).update(pinned_runner=world.box)
    return claim.claim_next_turn(world.box)


def _assert_says(words, status, sent=None):
    assert (status["state"], status["detail"], status["settled"]) == ("cancelled", words, True)
    if sent is not None:
        assert sent["note"] == f"Not run: {words}"


def _site(w):
    app = AppCredential.create_credential(name="connect-labs", created_by=w.owner, workspace=w.ws)
    AppCredentialAgent.objects.create(app=app, agent=w.agent)
    return app


# --- the reported case ---------------------------------------------------------------------------------

def test_an_agent_asking_from_a_host_sites_page_is_told_it_has_no_access(world, django_capture_on_commit_callbacks):
    asker = a_member(world.ws, email="asking-agent@dimagi-ai.com", role=WorkspaceMembership.EDITOR)
    headers = delegated_headers(_site(world), asker)
    with mock.patch.object(status_feed, "publish") as publish, django_capture_on_commit_callbacks(execute=True):
        sid, sent = _ask(Client(), **headers)
    turn = Turn.objects.get(pk=sent["turn_id"])
    assert turn.status == Turn.CANCELLED and turn_context.was_refused(turn)
    _assert_says(NO_ACCESS, _detail(Client(), sid, **headers), sent)
    # An open page hears it with the send, without asking again.
    pushed = [c.args[1]["status"] for c in publish.call_args_list if c.args[1]["type"] == "session.turn_status"]
    assert pushed and pushed[-1]["detail"] == NO_ACCESS


# --- every other way to ask that has a conversation ------------------------------------------------------

def test_a_person_in_canopys_chat(world):
    sid, sent = _ask(logged_in(world.member))
    _assert_says(NO_ACCESS, _detail(logged_in(world.member), sid), sent)


def test_an_agent_over_its_token(world):
    c = pat_client(a_member(world.ws, email="asking-agent@dimagi-ai.com", role=WorkspaceMembership.EDITOR))
    sid, sent = _ask(c)
    _assert_says(NO_ACCESS, _detail(c, sid), sent)


def test_a_sites_visitor_who_is_only_a_contact():
    _owner, _ws, _app, priv = _contact_world()
    AgentGrant.objects.all().delete()
    c = bearer_client(_contact_token(priv))
    sid = _post(c, "/api/contact/sessions", {"agent_slug": "echo"})["id"]
    sent = _post(c, f"/api/contact/sessions/{sid}/send", {"text": "hello"})
    words = NO_ACCESS.replace("agent", "echo")
    _assert_says(words, status_feed.status_for_session(Session.objects.get(pk=sid)), sent)


def test_a_person_whose_place_opens_something_else(world):
    """A line for one host site, asked about from nowhere near it."""
    sid, sent = _ask(logged_in(world.site_user))
    _assert_says(NOT_HERE, _detail(logged_in(world.site_user), sid), sent)


def test_a_sensitive_conversation_says_it_and_keeps_no_words(world):
    session = _chat(world, creator=world.reader, **{rr.METADATA_KEY: [rr.SENSITIVE_DATA], "embed_app": "data-site"})
    turn = _enqueue(world.reader, session)
    assert turn.status == Turn.CANCELLED and turn.prompt == ""
    _assert_says(NOT_HERE, status_feed.status_for_session(session))


def test_a_dispatch_is_refused_where_it_is_asked(world):
    asker = a_member(world.ws, email="asking-agent@dimagi-ai.com", role=WorkspaceMembership.EDITOR)
    r = pat_client(asker).post("/api/w/connect/harness/turns/", content_type="application/json", data={
        "agent_slug": "agent", "origin": "api", "idempotency_key": "k", "prompt": "x"})
    assert r.status_code == 403 and r.json()["detail"].startswith("You are not on agent's access list.")
    assert not Turn.objects.exists()


# --- when access changes ---------------------------------------------------------------------------------

def test_access_lost_between_the_send_and_the_claim(world):
    c = logged_in(world.reader)
    sid, sent = _ask(c)
    assert sent["note"] == "" and _detail(c, sid)["detail"] is None
    AgentGrant.objects.filter(agent=world.agent, user=world.reader).delete()
    assert _claim(world, sent["turn_id"]) is None
    _assert_says(NO_ACCESS, _detail(c, sid))


def test_a_second_message_is_told_too_and_a_retry_after_access_is_given_runs(world):
    c = logged_in(world.member)
    sid, _first = _ask(c)
    _sid, second = _ask(c, text="anyone?", session=sid)
    _assert_says(NO_ACCESS, _detail(c, sid), second)
    AgentGrant.objects.create(agent=world.agent, kind=AgentGrant.PERSON, user=world.member, role=roles.READ_ONLY)
    _sid, third = _ask(c, text="again", session=sid)
    assert third["note"] == "" and _detail(c, sid)["detail"] is None
    assert str(_claim(world, third["turn_id"]).pk) == third["turn_id"]


@pytest.mark.parametrize("through", ["workspace", "team"])
def test_access_through_a_workspace_or_a_team_runs(world, through):
    if through == "workspace":
        allow(world.agent, role=roles.READ_ONLY)
    else:
        team = a_workspace("the-team", parent=world.ws, kind=Workspace.TEAM)
        WorkspaceMembership.objects.create(user=world.member, workspace=team, role=WorkspaceMembership.EDITOR)
        AgentGrant.objects.create(agent=world.agent, kind=AgentGrant.WORKSPACE, subject_workspace=team,
                                  role=roles.READ_ONLY)
    c = logged_in(world.member)
    sid, sent = _ask(c)
    assert Turn.objects.get(pk=sent["turn_id"]).status == Turn.QUEUED
    assert sent["note"] == "" and _detail(c, sid)["detail"] is None


# --- what must not change ---------------------------------------------------------------------------------

def test_a_chat_you_may_only_read_is_refused_before_a_turn_exists(world):
    session = Session.objects.create(agent=world.agent, workspace=world.ws, created_by=world.owner)
    SessionParticipant.objects.create(session=session, user=world.member, role="viewer")
    r = logged_in(world.member).post(f"/api/canopy-sessions/{session.pk}/send", data={"text": "x"},
                                     content_type="application/json")
    assert r.status_code == 403 and "can read this session but not act in it" in r.json()["detail"]
    assert not Turn.objects.exists()


def test_an_agent_the_asker_cannot_see_stays_hidden(world):
    for slug in ("agent", "nobody-by-this-name"):
        r = logged_in(a_member(a_workspace("elsewhere-" + slug[:3]), email=f"{slug}@example.org")).post(
            "/api/canopy-sessions/", data={"agent_slug": slug}, content_type="application/json")
        assert r.status_code == 404
        assert r.json()["detail"] == f"agent '{slug}' not found in this workspace"


def test_a_turn_somebody_stopped_says_nothing_about_access(world):
    c = logged_in(world.reader)
    sid, sent = _ask(c)
    services.cancel_turn(Turn.objects.get(pk=sent["turn_id"]), by="Someone")
    status = _detail(c, sid)
    assert status["state"] == "cancelled" and status["detail"] is None


@pytest.mark.parametrize("code", [refusals.Code.SENDER_BLOCKED, refusals.Code.AGENT_GONE])
def test_a_refusal_that_is_not_about_access_keeps_its_silence(code):
    turn = Turn(status=Turn.CANCELLED, result_note="not run: x",
                resolved_context={"access": "refused", "refusal": {"code": code.value}})
    assert ts.not_open_to_sender(turn) is None


def test_the_words_name_nobody_and_fit(world):
    AgentAdmin.objects.get_or_create(agent=world.agent, user=world.admin)
    for client in (logged_in(world.member), logged_in(world.site_user)):
        sid, sent = _ask(client)
        for said in (sent["note"], _detail(client, sid)["detail"]):
            assert "@" not in said and "access list" not in said and len(said) < ts.DETAIL_MAX

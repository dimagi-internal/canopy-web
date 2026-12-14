"""The canopy tools that fit a turn's situation reach the model even when its tools are deferred.

One registry (`apps/harness/situations.py`), read from canopy's own record of the turn,
surfaced in the MCP `initialize` instructions and tool listing (`apps/mcp/situational.py`)
and in the caller envelope (`situational_tools`).
"""
from __future__ import annotations

import contextlib

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth.models import User
from django.utils import timezone
from fastmcp import Client
from mcp.server.auth.middleware.auth_context import AuthenticatedUser, auth_context_var

from apps.agents.models import Agent
from apps.canopy_sessions.models import Session
from apps.harness import caller_context, situations, turn_agent_tokens
from apps.harness.models import Runner, Turn
from apps.mcp import situational
from apps.mcp.auth import CanopyPATVerifier
from apps.mcp.server import mcp
from apps.slack.services import SLACK_THREAD_KEY
from apps.workspaces.models import Workspace, WorkspaceMembership

pytestmark = pytest.mark.django_db
M = WorkspaceMembership


# ---- the registry ------------------------------------------------------------------

def test_every_registry_tool_is_a_canopy_mcp_tool():
    listed = {t.name for t in async_to_sync(mcp.list_tools)()}
    missing = [t.name for t in situations.TOOLS if t.name not in listed]
    assert not missing, f"the situational registry names tools canopy's MCP does not list: {missing}"


def test_every_registry_entry_names_known_situations_and_one_trigger_line():
    assert len(situations.BY_NAME) == len(situations.TOOLS), "a tool is in the registry twice"
    for t in situations.TOOLS:
        assert t.when and set(t.when) <= set(situations.SITUATIONS), t.name
        assert t.use_when.strip() and "\n" not in t.use_when, t.name


# ---- resolution --------------------------------------------------------------------

@pytest.fixture()
def w():
    owner = User.objects.create_user("jj", "jj@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=owner)
    M.objects.create(user=owner, workspace=ws, role=M.OWNER)
    hal = Agent.objects.create(slug="hal", name="Hal", workspace=ws, owner=owner)
    hal.user = User.objects.create_user("hal-login", "hal@dimagi-ai.com", "pw")
    hal.save(update_fields=["user"])
    M.objects.create(user=hal.user, workspace=ws, role=M.EDITOR)
    box = Runner.objects.create(name="box", kind=Runner.CLOUD, owner=owner, workspace=ws,
                                last_heartbeat_at=timezone.now(), status=Runner.ONLINE)
    return {"ws": ws, "owner": owner, "hal": hal, "box": box}


def _slack_meta(channel: str) -> dict:
    return {SLACK_THREAD_KEY: f"slack:T1:{channel}:1700000000.000100", "slack_team": "T1",
            "slack_channel": channel, "slack_thread_ts": "1700000000.000100"}


def _turn(w, *, origin=Turn.ORIGIN_SLACK, metadata=None, parent=None, key="t1") -> Turn:
    chat = Session.objects.create(workspace=w["ws"], created_by=w["owner"], title="c", agent=w["hal"],
                                  metadata=metadata or {}, parent_session=parent)
    return Turn.objects.create(chat_session=chat, origin=origin, prompt="lets offline and do all of this",
                               idempotency_key=key, status=Turn.RUNNING, claimed_by=w["box"],
                               initiator_kind="user", initiator_user=w["owner"], initiator_via="slack",
                               initiator_assurance="slack_member")


def _names_for(turn) -> list[str]:
    from apps.slack.location import location_of

    facts = situations.facts_of_turn(turn, slack=location_of(turn.chat_session))
    return [t.name for t in situations.tools_for(situations.situations(facts))]


def test_a_slack_channel_thread_offers_taking_the_work_offline(w):
    turn = _turn(w, metadata=_slack_meta("C123"))
    held = situations.situations(situations.facts_of_turn(
        turn, slack={"channel_id": "C123", "is_dm": False}))
    assert {situations.SLACK_CHANNEL_THREAD, situations.PERSON_PRESENT, situations.FULL_PROFILE} <= set(held)
    names = _names_for(turn)
    assert "take_session_offline" in names and "start_new_slack_thread" in names
    assert "share_session_to_slack" not in names            # it is in Slack already
    assert "report_back_to_parent" not in names             # it came from nowhere


def test_a_slack_dm_is_a_thread_but_not_a_channel(w):
    names = _names_for(_turn(w, metadata=_slack_meta("D123")))
    assert "detach_session_from_slack" in names
    assert "take_session_offline" not in names and "start_new_slack_thread" not in names


def test_a_web_chat_turn_is_not_offered_slack_thread_moves(w):
    names = _names_for(_turn(w, origin=Turn.ORIGIN_CANOPY_WEB_CHAT))
    assert "take_session_offline" not in names and "detach_session_from_slack" not in names
    assert "share_session_to_slack" in names


def test_a_child_session_is_offered_reporting_back(w):
    parent = _turn(w, metadata=_slack_meta("C123"), key="p").chat_session
    child = _turn(w, metadata=_slack_meta("D123"), parent=parent, key="c")
    assert "report_back_to_parent" in _names_for(child)


def test_mail_and_schedules_have_no_one_present(w):
    names = _names_for(_turn(w, origin=Turn.ORIGIN_EMAIL))
    assert "create_act_as_request" not in names and "share_session_to_slack" not in names
    assert "request_agent_secret" in names


def test_the_envelope_carries_the_block_and_a_confined_turn_is_offered_nothing(w):
    turn = _turn(w, metadata=_slack_meta("C123"))
    block = caller_context.build(turn)["situational_tools"]
    assert "slack_channel_thread" in block["situations"]
    assert "take_session_offline" in [t["name"] for t in block["tools"]]
    confined = situations.Facts(agent_turn=True, confined=True, person_present=True, in_conversation=True,
                                slack={"is_dm": False})
    assert situations.envelope_block(confined)["tools"] == []


# ---- the MCP surface ---------------------------------------------------------------

def test_instructions_put_the_situational_tools_first():
    text = situational.instructions_for([situations.BY_NAME["take_session_offline"]])
    assert text.startswith("In this conversation")
    assert "take_session_offline: when the person asks to take the work offline" in text
    assert situational.instructions_for([]) == situational.ORIENTATION


@contextlib.contextmanager
def _as_bearer(raw):
    access = async_to_sync(CanopyPATVerifier().verify_token)(raw)
    assert access is not None, "the token did not verify"
    tok = auth_context_var.set(AuthenticatedUser(access))
    try:
        yield access
    finally:
        auth_context_var.reset(tok)


def _connect():
    """initialize + tools/list, in memory, as whoever the auth context holds."""
    async def go():
        async with Client(mcp) as c:
            listed = {t.name: (t.meta or {}) for t in await c.list_tools()}
            return c.instructions or "", listed
    return async_to_sync(go)()


def test_a_slack_channel_turns_connection_is_told_about_taking_it_offline(w):
    turn = _turn(w, metadata=_slack_meta("C123"))
    with _as_bearer(turn_agent_tokens.issue(turn, w["box"])["token"]):
        text, listed = _connect()
    assert "take_session_offline: when the person asks to take the work offline" in text
    assert listed["take_session_offline"].get(situational.ALWAYS_LOAD) is True
    assert listed["report_back_to_parent"].get(situational.ALWAYS_LOAD) is None   # not this situation
    assert listed["report_back_to_parent"].get(situational.SEARCH_HINT)          # still findable


def test_a_web_chat_turns_connection_is_not(w):
    turn = _turn(w, origin=Turn.ORIGIN_CANOPY_WEB_CHAT)
    with _as_bearer(turn_agent_tokens.issue(turn, w["box"])["token"]):
        text, listed = _connect()
    assert "take_session_offline" not in text
    assert "share_session_to_slack: when" in text
    assert listed["take_session_offline"].get(situational.ALWAYS_LOAD) is None


def test_a_stored_login_with_no_turn_gets_the_orientation_only(w):
    def mint():
        from apps.tokens.models import PersonalToken

        return PersonalToken.create_for_user(user=w["hal"].user, label="stored")[0]
    with _as_bearer(mint()):
        text, listed = _connect()
    assert text == situational.ORIENTATION
    assert not any(m.get(situational.ALWAYS_LOAD) for m in listed.values())


def test_a_turn_that_ended_is_no_longer_a_situation(w):
    turn = _turn(w, metadata=_slack_meta("C123"))
    raw = turn_agent_tokens.issue(turn, w["box"])["token"]
    Turn.objects.filter(pk=turn.pk).update(status=Turn.DONE)
    with _as_bearer(raw):
        text, _ = _connect()
    assert "take_session_offline" not in text

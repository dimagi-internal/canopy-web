"""A session keeps the mode it started in, judged under today's rules (apps/harness/turn_mode.py).

Nothing that happens IN the session changes its mode: dispatches that ran manual and
stopped for approval must not turn auto when the owner replies "yes merge it" in the
same chat. A later turn takes the session's first mode — but only downward (an auto
start never lifts a turn its own sender would hold manual), and only while the first
turn would still be manual under the rules as they are now: an owner's change to a
rule reaches an open session from its next turn.
"""
from __future__ import annotations

import uuid

import pytest
from django.contrib.auth import get_user_model

from apps.agents.models import Agent
from apps.canopy_sessions.models import RunnerBinding, Session
from apps.canopy_sessions.transcript_read import with_driving_turn
from apps.harness import turn_mode as modes
from apps.harness.models import Turn
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db


@built_once
def ada():
    jj = get_user_model().objects.create_user(username="jj", email="jj@dimagi.com")
    ws = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=jj)
    WorkspaceMembership.objects.create(workspace=ws, user=jj, role=WorkspaceMembership.OWNER)
    agent = Agent.objects.create(slug="ada", name="Ada", workspace=ws, owner=jj,
                                 turn_mode=Agent.AUTO)
    session = Session.objects.create(workspace=ws, agent=agent, origin=Session.ORIGIN_RUNNER,
                                     title="dispatch")
    RunnerBinding.objects.create(session=session, session_key="claude-1")
    return {"agent": agent, "session": session}


def _turn(ada, *, mode="", chat=True, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, key="", **kw):
    return Turn.objects.create(
        agent=None if chat else ada["agent"], chat_session=ada["session"] if chat else None,
        origin=origin, idempotency_key=uuid.uuid4().hex, turn_mode=mode,
        session_key=key, **kw,
    )


def _manual_dispatch(ada):
    """A dispatch whose sender asked for manual: the session's first turn."""
    jj = ada["agent"].owner
    return _turn(ada, mode=modes.MANUAL, chat=False, origin=Turn.ORIGIN_API, key="claude-1",
                 requested_turn_mode=modes.MANUAL, requested_turn_mode_by=jj)


def test_a_reply_in_a_session_that_started_manual_stays_manual(ada):
    _manual_dispatch(ada)
    reply = _turn(ada)  # the owner's "yes merge it" — auto on its own
    resolved = modes.for_turn(reply, {}, fresh=True)
    assert resolved.mode == modes.MANUAL
    assert resolved.basis.startswith("session started manual (dispatch by jj@dimagi.com")
    assert "applies from the session's next turn" in resolved.basis


def test_an_owners_change_to_the_agents_switch_reaches_an_open_session(ada):
    Agent.objects.filter(pk=ada["agent"].pk).update(turn_mode=Agent.MANUAL)
    _turn(ada, mode=modes.MANUAL, chat=False, origin=Turn.ORIGIN_API, key="claude-1")
    ada["agent"].refresh_from_db()
    reply = _turn(ada)
    assert modes.for_turn(reply, {}, fresh=True) == modes.Resolved(
        modes.MANUAL, "session started manual (agent); a change to that rule applies from "
                      "the session's next turn")
    Agent.objects.filter(pk=ada["agent"].pk).update(turn_mode=Agent.AUTO)
    later = _turn(ada)
    later.chat_session.agent.refresh_from_db()
    assert modes.for_turn(later, {}, fresh=True) == modes.Resolved(modes.AUTO, "agent")


def test_an_owners_rule_change_reaches_an_open_session(ada):
    from apps.harness.models import TurnModeRule

    rule = TurnModeRule.objects.create(agent=ada["agent"], source=Turn.ORIGIN_API, actor="",
                                       turn_mode=modes.MANUAL)
    _turn(ada, mode=modes.MANUAL, chat=False, origin=Turn.ORIGIN_API, key="claude-1")
    reply = _turn(ada)
    assert modes.for_turn(reply, None, fresh=True).basis.startswith(
        "session started manual (rule api/anyone)")
    rule.delete()
    later = _turn(ada)
    assert modes.for_turn(later, None, fresh=True) == modes.Resolved(modes.AUTO, "agent")


def test_a_direct_turn_on_a_persons_own_machine_carries_its_manual(ada):
    _turn(ada, mode=modes.MANUAL, chat=False, origin=Turn.ORIGIN_LOCAL, key="claude-1",
          turn_mode_basis="direct turn: jj@dimagi.com — manual")
    reply = _turn(ada)
    resolved = modes.for_turn(reply, {}, fresh=True)
    assert resolved.mode == modes.MANUAL and resolved.basis.startswith(
        "session started manual (a direct turn")


def test_a_session_that_started_auto_never_lifts_a_turn_past_its_own_mode(ada):
    _turn(ada, mode=modes.AUTO)
    Agent.objects.filter(pk=ada["agent"].pk).update(turn_mode=Agent.MANUAL)
    later = _turn(ada)
    later.chat_session.agent.refresh_from_db()
    assert modes.for_turn(later, {}, fresh=True).mode == modes.MANUAL


def test_the_first_turn_is_judged_on_its_own(ada):
    first = _turn(ada)
    assert modes.for_turn(first, {}, fresh=True) == modes.Resolved(modes.AUTO, "agent")


def test_the_session_reports_the_mode_it_started_in(ada):
    _manual_dispatch(ada)
    _turn(ada, mode=modes.AUTO)  # a reply stamped before this rule existed
    row = with_driving_turn(Session.objects.filter(pk=ada["session"].pk)).get()
    assert (row._turn_mode, row._turn_origin) == (modes.MANUAL, Turn.ORIGIN_API)

"""`who_is_asking` tells a confined session who asked for ITS turns, not for the others of the conversation.

A thread can hold an owner's turn and then an outside person's. The second one's session is pinned to the
conversation (`mcp.turn_scope`), so by an earlier turn's id it was told who had asked for that one, and what canopy
knows about them."""
from __future__ import annotations

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth.models import User
from django.utils import timezone

from apps.agents.models import Agent
from apps.canopy_sessions.models import Session
from apps.contacts.models import Contact
from apps.harness import caller_tokens
from apps.harness.models import CallerToken, Runner, Turn
from apps.mcp.server import mcp
from apps.mcp.tools import caller
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.built_once import built_once
from tests.fixtures.mcp_calls import as_token
from tests.fixtures.turns import asked_turn

pytestmark = pytest.mark.django_db


@built_once
def w():
    owner = User.objects.create_user("boss", "boss@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="acme", display_name="Acme", created_by=owner)
    editor = User.objects.create_user("ed", "ed@dimagi.com", "pw")
    for user, role in ((owner, WorkspaceMembership.OWNER), (editor, WorkspaceMembership.EDITOR)):
        WorkspaceMembership.objects.get_or_create(user=user, workspace=ws, defaults={"role": role})
    agent = Agent.objects.create(slug="cee", name="Cee", workspace=ws, owner=owner)
    return {"ws": ws, "owner": owner, "editor": editor, "agent": agent,
            "ann": Contact.objects.create(workspace=ws, email="ann@example.org"),
            "bob": Contact.objects.create(workspace=ws, email="bob@example.org"),
            "chat": Session.objects.create(workspace=ws, agent=agent, created_by=owner),
            "box": Runner.objects.create(name="box", kind=Runner.CLOUD, owner=owner, workspace=ws,
                                         last_heartbeat_at=timezone.now(), status=Runner.ONLINE)}


def _turn(w, who, *, running=True, confined=True):
    asker = w[who]
    contact = isinstance(asker, Contact)
    kw = {"initiator_contact": asker, "initiator_kind": "contact"} if contact else {}
    return asked_turn(None if contact else asker, chat_session=w["chat"], prompt="hello", claimed_by=w["box"],
                      capability="read" if confined else "", status=Turn.RUNNING if running else Turn.DONE,
                      finished_at=None if running else timezone.now(), **kw)


def _asks(raw, turn) -> str:
    """The envelope the session holding `raw` is given of `turn`, or "" when it is told there is none."""
    with as_token(raw):
        try:
            return str(async_to_sync(mcp.call_tool)("who_is_asking", {"turn_id": str(turn.pk)}))
        except Exception as exc:  # noqa: BLE001 — the tool's own refusal, whatever wraps it
            assert "turn not found" in str(exc)
            return ""


@pytest.mark.parametrize("before,now", [("owner", "ann"), ("bob", "ann"), ("editor", "ann"), ("owner", "editor"), ("ann", "editor")])
@pytest.mark.parametrize("confined_before", [True, False])
def test_an_earlier_turn_of_somebody_else_is_not_found(w, before, now, confined_before):
    earlier = _turn(w, before, running=False, confined=confined_before or isinstance(w[before], Contact))
    own = _turn(w, now)
    raw = caller_tokens.mint(own)
    assert _asks(raw, earlier) == ""
    assert w[now].email in _asks(raw, own)


@pytest.mark.parametrize("who", ["ann", "editor"])
def test_an_earlier_turn_of_the_same_person_is_still_told(w, who):
    earlier, own = _turn(w, who, running=False), _turn(w, who)
    assert w[who].email in _asks(caller_tokens.mint(own), earlier)


def test_a_later_turn_is_told_once_it_is_the_sessions_to_work(w):
    own = _turn(w, "ann")
    raw = caller_tokens.mint(own)
    later = asked_turn(None, initiator_contact=w["bob"], initiator_kind="contact", chat_session=w["chat"], prompt="me too",
                       capability="read", status=Turn.QUEUED)
    assert w["ann"].email in _asks(raw, own)
    assert _asks(raw, later) == "", "it still waits: another session may be the one to get it"
    Turn.objects.filter(pk=own.pk).update(status=Turn.DONE, finished_at=timezone.now())
    Turn.objects.filter(pk=later.pk).update(status=Turn.RUNNING, claimed_by=w["box"])
    assert w["bob"].email in _asks(raw, later)
    assert w["ann"].email in _asks(raw, own)


def test_two_turns_nobody_known_asked_for_are_not_one_persons(w):
    earlier = asked_turn(None, chat_session=w["chat"], prompt="hi", claimed_by=w["box"], capability="read",
                         status=Turn.DONE, finished_at=timezone.now())
    own = asked_turn(None, chat_session=w["chat"], prompt="hi", claimed_by=w["box"], capability="read", status=Turn.RUNNING)
    raw = caller_tokens.mint(own)
    assert _asks(raw, earlier) == "" and _asks(raw, own)


def test_a_full_session_still_reads_the_conversation(w):
    earlier, own = _turn(w, "owner", running=False, confined=False), _turn(w, "editor", confined=False)
    assert w["owner"].email in _asks(caller_tokens.mint(own, scoped=True), earlier)


@pytest.mark.parametrize("end", [Turn.CANCELLED, Turn.MISSED])
def test_a_message_that_no_session_was_ever_handed_is_not_told(w, end):
    raw = caller_tokens.mint(_turn(w, "ann"))
    later = asked_turn(None, initiator_contact=w["bob"], initiator_kind="contact", chat_session=w["chat"], prompt="me too",
                       capability="read", status=end, finished_at=timezone.now())
    assert _asks(raw, later) == ""


def test_a_reused_session_hears_who_asked_for_the_turn_it_works_while_another_waits(w):
    raw = caller_tokens.mint(_turn(w, "ann", running=False))
    at_work = _turn(w, "bob")
    waiting = asked_turn(w["editor"], chat_session=w["chat"], prompt="and me", capability="read", status=Turn.QUEUED)
    assert w["bob"].email in _asks(raw, at_work)
    assert _asks(raw, waiting) == ""


@pytest.mark.parametrize("status", [Turn.CLAIMED, Turn.RUNNING, Turn.NEEDS_HUMAN])
@pytest.mark.parametrize("other", ["whole agent", "other machine"])
def test_a_turn_another_session_works_is_not_told(w, status, other):
    raw = caller_tokens.mint(_turn(w, "ann", running=False))
    box = w["box"] if other == "whole agent" else Runner.objects.create(
        name="box2", kind=Runner.CLOUD, owner=w["owner"], workspace=w["ws"])
    theirs = asked_turn(w["owner"], chat_session=w["chat"], prompt="mine", status=status, claimed_by=box,
                        capability="" if other == "whole agent" else "read")
    asked_turn(None, initiator_contact=w["ann"], initiator_kind="contact", chat_session=w["chat"], prompt="again",
               capability="read", status=Turn.QUEUED)
    assert _asks(raw, theirs) == ""


@pytest.mark.parametrize("ref", [["x"], "x", 3, {"on_behalf_of": "x"}, {"on_behalf_of": [1]}, {"reads_for": 3}])
def test_an_odd_origin_never_costs_a_session_its_own_turn(w, ref):
    """Asked of the rule itself: the token's own reading takes `origin_ref` for a dict, as `enqueue_turn` writes it."""
    earlier, own = _turn(w, "owner", running=False), _turn(w, "ann", running=False)
    caller_tokens.mint(own)
    Turn.objects.filter(pk=own.pk).update(origin_ref=ref)
    claims = {"token_id": CallerToken.objects.get(turn=own).pk}
    assert caller._may_tell(Turn.objects.get(pk=own.pk), claims)
    assert not caller._may_tell(earlier, claims)


@pytest.mark.parametrize("same", [True, False])
@pytest.mark.parametrize("carried", ["on_behalf_of", "reads_for"])
def test_two_people_one_agents_login_asked_for_are_two(w, same, carried):
    def turn(who, **kw):
        return asked_turn(w["owner"], chat_session=w["chat"], prompt="hello", claimed_by=w["box"], capability="read",
                          origin_ref={carried: {"user_id": w[who].pk, "agent": "cee", "turn": "t"}}, **kw)

    earlier = turn("editor", status=Turn.DONE, finished_at=timezone.now())
    own = turn("editor" if same else "owner", status=Turn.RUNNING)
    assert bool(_asks(caller_tokens.mint(own), earlier)) is same

"""An agent marks a message as needed before the running turn ends (`SendIn.before_turn_ends`).

The mark changes only WHEN a message is read. It is delivered into a dispatched turn for the person its sender's own
work is for, when the sender runs the agent; anyone else's waits, as it did. Once read it starts no turn of its own,
unless the turn that read it died.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import types

import pytest
from django.contrib.auth.models import User
from django.utils import timezone

from apps.agents import roles
from apps.agents.models import Agent, AgentAdmin, AgentGrant
from apps.canopy_sessions.models import Session, SessionParticipant
from apps.harness import claim, dispatch_approval, rider_standing, routing, turn_agent_tokens, turn_asker
from apps.harness import initiator as who
from apps.harness import services as harness
from apps.harness.models import Runner, RunnerLeave, Turn
from apps.workspaces.models import WorkspaceMembership
from tests.fixtures.midturn import midturn_ctx
from tests.token_helpers import bearer_client, pat_client

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def world(settings):
    """`owner` runs the agent and set its schedules up; `other` may use it; `bot` is another agent let in to use it."""
    settings.CHAT_STUB_EXECUTOR = False
    owner, ws, agent, session, runner = midturn_ctx(kind=Runner.CLOUD)
    w = types.SimpleNamespace(owner=owner, ws=ws, agent=agent, session=session, runner=runner)
    for name in ("ace", "bot", "other"):
        user = User.objects.create_user(name, f"{name}@dimagi.com", "pw")
        WorkspaceMembership.objects.create(user=user, workspace=ws, role=WorkspaceMembership.EDITOR)
        setattr(w, f"{name}_user", user)
    agent.owner, agent.user, agent.turn_mode = owner, w.ace_user, "auto"
    agent.save()
    w.bot = Agent.objects.create(slug="bot", name="Bot", workspace=ws, user=w.bot_user, owner=owner)
    for user in (w.other_user, w.bot_user):
        AgentGrant.objects.create(agent=agent, kind=AgentGrant.PERSON, user=user, role=roles.EDITOR)
        SessionParticipant.objects.create(session=session, user=user, role=SessionParticipant.EDITOR)
    SessionParticipant.objects.get_or_create(session=session, user=w.ace_user,
                                             defaults={"role": SessionParticipant.EDITOR})
    return w


def _by(user):
    return who.for_user(user, via="chat", assurance=who.SESSION)


def _schedule(user=None):
    return who.system(via="schedule:1", accountable=user)


def _running(w, by, *, ref=None, key="a1"):
    """A dispatched turn at work in `w.session`."""
    turn, _ = harness.enqueue_turn(initiator=by, agent=w.agent, origin=Turn.ORIGIN_API, idempotency_key=key,
                                   prompt="merge what is ready")
    if ref:
        Turn.objects.filter(pk=turn.pk).update(origin_ref={**turn.origin_ref, **ref})
    assert claim.claim_next_turn(w.runner) == turn
    Turn.objects.filter(pk=turn.pk).update(canopy_session=w.session, status=Turn.RUNNING, session_key="s1")
    turn.refresh_from_db()
    return turn


def _sender(w, by, *, agent=None, ref=None):
    """The login of an agent's turn at work in another conversation, which `by` started."""
    agent = agent or w.agent
    chat = Session.objects.create(workspace=w.ws, created_by=w.owner, agent=agent, title="sender")
    turn = Turn.objects.create(chat_session=chat, status=Turn.RUNNING, claimed_by=w.runner, prompt="x",
                               origin=Turn.ORIGIN_CANOPY_WEB_CHAT, idempotency_key=str(chat.pk),
                               origin_ref=ref or {}, **by.fields())
    return bearer_client(turn_agent_tokens.issue(turn, w.runner)["token"]), turn


def _send(client, w, *, marked=True, session=None):
    r = client.post(f"/api/canopy-sessions/{(session or w.session).pk}/send",
                    {"text": "hold the merge", **({"before_turn_ends": True} if marked else {})},
                    content_type="application/json")
    assert r.status_code == 200, r.content
    return Turn.objects.get(pk=r.json()["turn_id"]), r.json()


def _middle(w):
    session = Session.objects.create(workspace=w.ws, created_by=w.owner, agent=w.agent, title="middle")
    for user in (w.ace_user, w.bot_user):
        SessionParticipant.objects.create(session=session, user=user, role=SessionParticipant.EDITOR)
    return session


def _now_running(w, turn):
    """The login of `turn`, at work now."""
    Turn.objects.filter(pk=turn.pk).update(status=Turn.RUNNING, claimed_by=w.runner)
    turn.refresh_from_db()
    return bearer_client(turn_agent_tokens.issue(turn, w.runner)["token"])


def _delivered(w, holder, message):
    """The claim and `blocking_turn` (what the sender is told) agree; whether it was delivered into `holder`."""
    said = routing.blocking_turn(message) is None
    got = claim.claim_next_turn(w.runner)
    assert (got is not None) is said
    if got is not None:
        assert got == message and got.rides_turn_id == holder.pk
    return said


# --- delivered while the turn runs -----------------------------------------------------------


def test_the_agents_own_message_reaches_its_scheduled_turn(world):
    """Both turns answer to the person who set the schedule up."""
    holder = _running(world, _schedule(world.owner))
    client, _ = _sender(world, _schedule(world.owner))
    message, out = _send(client, world)
    assert out["queued_behind"] is None and out["note"] == ""
    assert _delivered(world, holder, message)


def test_whose_work_it_is_survives_a_message_in_between(world):
    """The sender was itself woken by an agent's message: the chain back to the person is canopy's own record."""
    holder = _running(world, _schedule(world.owner))
    first, _ = _sender(world, _schedule(world.owner))
    woken, _ = _send(first, world, marked=False, session=_middle(world))
    message, _ = _send(_now_running(world, woken), world)
    assert _delivered(world, holder, message)


def test_a_message_sent_for_a_person_reaches_their_schedules_turn(world):
    holder = _running(world, _schedule(world.owner))
    client, _ = _sender(world, _by(world.owner))
    message, _ = _send(client, world)
    assert _delivered(world, holder, message)


def test_work_nobody_asked_for_reaches_work_nobody_asked_for(world):
    holder = _running(world, _schedule())
    client, _ = _sender(world, _schedule())
    message, _ = _send(client, world)
    assert _delivered(world, holder, message)


def test_a_machine_that_is_leaving_still_takes_it_and_nothing_else(world):
    """After the move the turn it was for is over. Everything else waits for the move, as before."""
    holder = _running(world, _schedule(world.owner))
    RunnerLeave.objects.create(runner=world.runner, started_by=world.owner)
    client, _ = _sender(world, _schedule(world.owner))
    _send(client, world, marked=False)
    harness.enqueue_turn(initiator=_schedule(world.owner), agent=world.agent, origin=Turn.ORIGIN_API, idempotency_key="new", prompt="x")
    _send(client, world, session=_middle(world))   # marked, for a conversation with nothing running
    assert claim.claim_next_turn(world.runner) is None

    message, _ = _send(client, world)
    assert _delivered(world, holder, message)
    assert claim.claim_next_turn(world.runner) is None


def test_two_marked_messages_both_arrive(world):
    holder = _running(world, _schedule(world.owner))
    client, _ = _sender(world, _schedule(world.owner))
    one, two = _send(client, world)[0], _send(client, world)[0]
    got = [claim.claim_next_turn(world.runner) for _ in range(3)]
    assert got == [one, two, None] and {t.rides_turn_id for t in got[:2]} == {holder.pk}


def test_the_mark_does_not_change_what_already_was_delivered(world):
    """A chat's own running turn takes any message of the conversation, marked or not."""
    chat, _ = harness.enqueue_turn(initiator=_by(world.owner), session=world.session, idempotency_key="c",
                                   origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="x")
    assert claim.claim_next_turn(world.runner) == chat
    client, _ = _sender(world, _schedule(world.owner))
    for marked in (True, False):
        message, _ = _send(client, world, marked=marked)
        assert _delivered(world, chat, message)


# --- waits, as before ------------------------------------------------------------------------


def test_one_that_is_not_marked_waits_and_the_sender_is_told_of_the_mark(world):
    holder = _running(world, _schedule(world.owner))
    client, _ = _sender(world, _schedule(world.owner))
    message, out = _send(client, world, marked=False)
    assert out["queued_behind"]["turn_id"] == str(holder.pk) and "before_turn_ends" in out["note"]
    assert not _delivered(world, holder, message)
    harness.finish_turn(holder, status=Turn.DONE)
    assert claim.claim_next_turn(world.runner) == message


@pytest.mark.parametrize("holder, sender", [("owner", "other"), ("other", "owner"), ("owner", None), (None, "owner")])
def test_work_for_someone_else_is_never_reached(world, holder, sender):
    user = {"owner": world.owner, "other": world.other_user, None: None}
    running = _running(world, _schedule(user[holder]))
    client, _ = _sender(world, _schedule(user[sender]))
    message, out = _send(client, world)
    assert "before_turn_ends" not in out["note"] and "Not delivered yet" in out["note"]
    assert not _delivered(world, running, message)


@pytest.mark.parametrize("by", [_by, _schedule])
def test_a_turn_a_person_asked_for_keeps_its_own_rule(world, by):
    """It may act as them, which the message's own turn may not."""
    holder = _running(world, _by(world.owner))
    client, _ = _sender(world, by(world.owner))
    assert not _delivered(world, holder, _send(client, world)[0])


@pytest.mark.parametrize("by, runs_it, delivered", [
    ("person", True, True), ("person", False, False), ("schedule", True, False)])
def test_another_agent_gets_only_what_its_own_turn_would_have(world, by, runs_it, delivered):
    """Sent for a person who asked, its own turn here answers to them too. On a schedule's account it answers to nobody."""
    if runs_it:
        AgentAdmin.objects.create(agent=world.agent, user=world.bot_user, granted_by=world.owner)
    holder = _running(world, _schedule(world.owner))
    client, _ = _sender(world, (_by if by == "person" else _schedule)(world.owner), agent=world.bot)
    assert _delivered(world, holder, _send(client, world)[0]) is delivered


def test_another_agents_turn_in_between_breaks_the_chain(world):
    holder = _running(world, _schedule(world.owner))
    client, _ = _sender(world, _schedule(world.owner), agent=world.bot)
    middle = _middle(world)
    woken, _ = _send(client, world, marked=False, session=middle)
    assert not _delivered(world, holder, _send(_now_running(world, woken), world)[0])


def test_a_persons_mark_does_nothing(world, client):
    holder = _running(world, _schedule(world.owner))
    client.force_login(world.other_user)
    assert not _delivered(world, holder, _send(client, world)[0])


def test_a_stored_token_speaks_for_nobodys_work(world):
    holder = _running(world, _schedule(world.owner))
    assert not _delivered(world, holder, _send(pat_client(world.ace_user), world)[0])


def test_a_sender_cannot_name_the_person_itself(world):
    turn, _ = harness.enqueue_turn(
        initiator=_by(world.ace_user), session=world.session, origin=Turn.ORIGIN_API, idempotency_key="k", prompt="hi",
        origin_ref={turn_asker.ON_ACCOUNT_OF: {"user_id": world.owner.pk, "agent_id": world.agent.pk}, "kept": 1})
    assert turn_asker.ON_ACCOUNT_OF not in turn.origin_ref and turn.origin_ref["kept"] == 1


def _private(w, holder):
    Session.objects.filter(pk=w.session.pk).update(metadata={"runner_requirements": ["sensitive_data"]})


def _confined(w, holder):
    Turn.objects.filter(pk=holder.pk).update(capability="ask")


def _learning(w, holder):
    Turn.objects.filter(pk=holder.pk).update(initiator_via="brain-run")


def _carries_a_yes(w, holder):
    yes = {"user_id": w.owner.pk, "email": w.owner.email, "scope": "send it"}
    Turn.objects.filter(pk=holder.pk).update(origin_ref={dispatch_approval.KEY: yes})


def _for_one_person(w, holder):
    Turn.objects.filter(pk=holder.pk).update(origin_ref={turn_asker.READS_FOR: {"user_id": w.other_user.pk}})


def _unreviewed(w, holder):
    """The turn runs auto by a rule; the message's own would be reviewed."""
    Agent.objects.filter(pk=w.agent.pk).update(turn_mode="manual")


def _old_box(w, holder):
    Runner.objects.filter(pk=w.runner.pk).update(capabilities={"sessions": True})


@pytest.mark.parametrize("make", [_private, _confined, _learning, _carries_a_yes, _for_one_person, _unreviewed, _old_box])
def test_a_private_or_narrower_turn_keeps_its_way(world, make):
    holder = _running(world, _schedule(world.owner))
    client, _ = _sender(world, _schedule(world.owner))
    message, _ = _send(client, world)
    assert routing.may_ride(message, holder)
    make(world, holder)
    assert not routing.may_ride(Turn.objects.get(pk=message.pk), Turn.objects.get(pk=holder.pk))


@pytest.mark.parametrize("by", [_by, _schedule])
@pytest.mark.parametrize("hops", [1, 2])
def test_work_started_in_a_lower_role_waits_however_far_down(world, by, hops):
    holder = _running(world, _schedule(world.owner))
    client, _ = _sender(world, by(world.owner), ref={"acts_as": "editor"})
    if hops == 2:
        client = _now_running(world, _send(client, world, marked=False, session=_middle(world))[0])
    assert not _delivered(world, holder, _send(client, world)[0])


def test_work_canopy_woke_in_a_conversation_once_held_to_a_lower_role_waits(world):
    """Canopy's own turn there names the person and not the role."""
    holder = _running(world, _schedule(world.owner))
    _, capped = _sender(world, _by(world.owner), ref={"acts_as": "editor"})
    Turn.objects.filter(pk=capped.pk).update(status=Turn.DONE)
    woken, _ = harness.enqueue_turn(initiator=who.system(via="wake_up", accountable=world.owner),
                                    session=capped.chat_session, origin=Turn.ORIGIN_CANOPY_WEB_CHAT,
                                    idempotency_key="w", prompt="go on")
    assert not _delivered(world, holder, _send(_now_running(world, woken), world)[0])


def test_nor_one_conversation_further_on(world):
    holder = _running(world, _schedule(world.owner))
    client, _ = _sender(world, _by(world.owner), ref={"acts_as": "editor"})
    sent, _ = _send(client, world, marked=False, session=_middle(world))
    Turn.objects.filter(pk=sent.pk).update(status=Turn.DONE)
    woken, _ = harness.enqueue_turn(initiator=who.system(via="wake_up", accountable=world.owner),
                                    session=sent.chat_session, origin=Turn.ORIGIN_CANOPY_WEB_CHAT,
                                    idempotency_key="w", prompt="go on")
    assert not _delivered(world, holder, _send(_now_running(world, woken), world)[0])


def test_a_turn_another_agent_wrote_says_nothing_of_whose_work_it_is(world):
    holder = _running(world, _schedule(world.owner))
    by = dataclasses.replace(_schedule(world.owner), written_by={"name": "Bot", "agent": "bot"})
    report, _ = harness.enqueue_turn(initiator=by, session=_middle(world), origin=Turn.ORIGIN_CANOPY_WEB_CHAT,
                                     idempotency_key="r", prompt="done")
    assert not _delivered(world, holder, _send(_now_running(world, report), world)[0])


@pytest.mark.parametrize("marked", [True, False])
def test_a_close_out_writes_neither_the_mark_nor_whose_work_it_is(world, marked):
    """Whoever closes a turn out writes its report, not who it is for or when it is read."""
    holder = _running(world, _schedule(world.owner))
    sender = pat_client(world.ace_user) if marked else _sender(world, _schedule(world.owner))[0]
    message, _ = _send(sender, world, marked=marked)
    forged = {"on_account_of": {"user_id": world.owner.pk, "agent_id": world.agent.pk}, "before_turn_ends": True}
    r = pat_client(world.owner).post("/api/agents/ace/turns/", {"turn_id": str(message.pk), "cli_session_id": "c1",
                                     "title": "t", "origin_ref": forged}, content_type="application/json")
    assert r.status_code in (200, 201), r.content
    assert not _delivered(world, holder, Turn.objects.get(pk=message.pk))


@pytest.mark.parametrize("stamp", ["x", 1, [], {}, {"user_id": None, "agent_id": None}, {"user_id": True, "agent_id": 1}])
def test_a_stamp_that_cannot_be_read_is_none_and_stops_no_claim(world, stamp):
    holder = _running(world, _schedule(world.owner))
    client, _ = _sender(world, _schedule(world.owner))
    message, _ = _send(client, world)
    Turn.objects.filter(pk=message.pk).update(origin_ref={**message.origin_ref, "on_account_of": stamp})
    assert not _delivered(world, holder, Turn.objects.get(pk=message.pk))


# --- once, and never lost --------------------------------------------------------------------


@pytest.fixture
def read(world):
    """(the running turn, a marked message its agent was given)."""
    holder = _running(world, _schedule(world.owner))
    client, _ = _sender(world, _schedule(world.owner))
    message, _ = _send(client, world)
    assert _delivered(world, holder, message)
    message.refresh_from_db()
    harness.mark_running(message)
    return holder, message


def _lapse(*turns):
    Turn.objects.filter(pk__in=[t.pk for t in turns]).update(lease_expires_at=timezone.now() - dt.timedelta(minutes=1))


def _again(message):
    message.refresh_from_db()
    return (message.status, message.rides_turn_id, message.claimed_by_id, message.session_key) == (
        Turn.QUEUED, None, None, "")


def test_a_message_that_was_read_starts_no_turn_of_its_own(world, read):
    holder, message = read
    harness.finish_turn(holder, status=Turn.DONE)
    message.refresh_from_db()
    assert message.status == Turn.DONE and claim.claim_next_turn(world.runner) is None


@pytest.mark.parametrize("how", ["failed", "moved", "box lost", "message swept first"])
def test_a_message_whose_reader_died_is_said_again(world, read, how):
    holder, message = read
    if how == "failed":
        harness.finish_turn(holder, status=Turn.FAILED)
    elif how == "moved":
        harness.cancel_turn(holder, by="Canopy", for_move=True)
        harness.finish_turn(holder, status=Turn.CANCELLED)
    elif how == "box lost":
        _lapse(holder, message)
        claim.sweep_expired_leases()
    else:
        _lapse(message)
        claim.sweep_expired_leases()
        _lapse(holder)
        claim.sweep_expired_leases()
    assert _again(message)
    assert claim.claim_next_turn(world.runner) == message


@pytest.mark.parametrize("ended", [Turn.CANCELLED, Turn.FAILED])
def test_a_stopped_turn_takes_the_message_with_it(world, read, ended):
    holder, message = read
    harness.cancel_turn(holder, by="Jo")
    harness.finish_turn(holder, status=ended)
    message.refresh_from_db()
    assert message.status not in (Turn.QUEUED, Turn.CLAIMED)


def test_a_message_taken_back_is_not_delivered(world):
    _running(world, _schedule(world.owner))
    client, _ = _sender(world, _schedule(world.owner))
    message, _ = _send(client, world)
    harness.cancel_turn(message)
    assert claim.claim_next_turn(world.runner) is None


def test_the_turn_ended_before_the_message_was_put_in(world):
    holder = _running(world, _schedule(world.owner))
    client, _ = _sender(world, _schedule(world.owner))
    message, _ = _send(client, world)
    assert _delivered(world, holder, message)
    harness.finish_turn(holder, status=Turn.DONE)
    assert _again(message)


def test_only_an_agents_message_counts_as_marked(world):
    turn, _ = harness.enqueue_turn(initiator=_by(world.owner), session=world.session, origin=Turn.ORIGIN_API,
                                   idempotency_key="k", prompt="hi", origin_ref={rider_standing.BEFORE_TURN_ENDS: True})
    assert not rider_standing.marked(turn)

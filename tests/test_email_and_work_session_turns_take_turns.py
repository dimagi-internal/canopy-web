"""An email turn and a turn started in that email's work session never run at once.

The email turn's `chat_session` is its thread's own record; a woken turn, an approval's outcome or a person's message is
sent into the work session. Their box resumes ONE Claude session for both, and a second process resuming a session
another still holds ends the first. So whichever is second waits, whether or not the box delivers mid-turn.
"""
from __future__ import annotations

import threading

import pytest
from django.db import connection, connections
from django.utils import timezone

from apps.canopy_sessions.models import RunnerBinding, Session
from apps.canopy_sessions.send import _merge_origin_ref
from apps.harness import claim, routing, session_sync
from apps.harness import services as harness
from apps.harness.models import Runner, Turn
from tests.fixtures.midturn import BY_CANOPY, midturn_ctx

pytestmark = pytest.mark.django_db(transaction=True)
MAIL = "1a2c32b76bdb2426"
BOXES = [{"kind": k, "midturn": m} for k in (Runner.CLOUD, Runner.EMDASH) for m in (True, False)]


class Thread:
    def __init__(self, **box):
        _user, _ws, self.agent, _session, self.box = midturn_ctx(**box)
        self.anchor = session_sync.email_thread_session(self.agent, MAIL, "The site is down")
        first = self.mail("m0")
        assert claim.claim_next_turn(self.box) == first
        self.link(first)
        harness.finish_turn(first, status=Turn.DONE)
        self.work = Session.objects.get(pk=Turn.objects.get(pk=first.pk).canopy_session_id)
        assert self.work.pk != self.anchor.pk

    def mail(self, key):
        turn, _ = harness.enqueue_turn(initiator=BY_CANOPY, session=self.anchor, origin=Turn.ORIGIN_EMAIL,
                                       idempotency_key=key, prompt="mail", origin_ref={"thread_id": MAIL})
        return turn

    def wake(self, key):
        turn, _ = harness.enqueue_turn(
            initiator=BY_CANOPY, session=self.work, origin=Turn.ORIGIN_API, idempotency_key=key, prompt="it is over",
            origin_ref=_merge_origin_ref({}, thread_key=self.work.runner_binding.thread_key, session=self.work))
        return turn

    def dispatch(self, key, **kw):
        """A turn somebody gives the agent that goes on with the thread by its key: in no canopy session of its own."""
        turn, _ = harness.enqueue_turn(initiator=BY_CANOPY, agent=self.agent, origin=Turn.ORIGIN_API,
                                       idempotency_key=key, prompt="go on", **({"origin_ref": {"thread_key": MAIL}} | kw))
        return turn

    def link(self, turn):
        """The box says which session it runs the turn in, moments after the claim."""
        session_sync.record_session(self.agent, MAIL, runner=self.box, session_key="05c619da", turn=turn)
        Turn.objects.filter(pk=turn.pk).update(session_key="05c619da")

    def send(self, which, key):
        return getattr(self, which)(key)


ORDERS = pytest.mark.parametrize("order", [("mail", "wake"), ("wake", "mail")], ids="-then-".join)


@pytest.mark.parametrize("linked", [True, False], ids=["linked", "just claimed"])
@pytest.mark.parametrize("box", BOXES, ids=lambda b: f"{b['kind']}-midturn-{b['midturn']}")
@ORDERS
def test_the_second_waits_until_the_first_ends(order, box, linked):
    t = Thread(**box)
    first = t.send(order[0], "k1")
    assert claim.claim_next_turn(t.box) == first
    if linked:
        t.link(first)
    second = t.send(order[1], "k2")
    assert claim.claim_next_turn(t.box) is None
    assert claim.claim_next_turn(t.box, riders_only=True) is None
    assert routing.blocking_turn(second) == first

    harness.finish_turn(first, status=Turn.DONE)
    assert routing.blocking_turn(second) is None
    got = claim.claim_next_turn(t.box)
    assert got == second and got.rides_turn_id is None


@pytest.mark.parametrize("linked", [True, False], ids=["linked", "just claimed"])
@pytest.mark.parametrize("box", BOXES, ids=lambda b: f"{b['kind']}-midturn-{b['midturn']}")
@pytest.mark.parametrize("order", [("mail", "dispatch"), ("dispatch", "mail"), ("wake", "dispatch"), ("dispatch", "wake")],
                         ids="-then-".join)
def test_a_dispatched_turn_that_continues_the_thread_takes_turns_too(order, box, linked):
    t = Thread(**box)
    first = t.send(order[0], "k1")
    assert claim.claim_next_turn(t.box) == first
    if linked:
        t.link(first)
    second = t.send(order[1], "k2")
    if order[1] == "wake" and linked and box == {"kind": Runner.CLOUD, "midturn": True}:
        # Canopy's message for the same asker goes into the process that runs, as it does in any session.
        assert routing.blocking_turn(second) is None
        assert claim.claim_next_turn(t.box).rides_turn_id == first.pk
        return
    assert routing.blocking_turn(second) == first
    assert claim.turn_reach(second).behind == first
    assert claim.claim_next_turn(t.box) is None

    harness.finish_turn(first, status=Turn.DONE)
    assert routing.blocking_turn(second) is None
    got = claim.claim_next_turn(t.box)
    assert got == second and got.rides_turn_id is None


def test_dispatched_turns_of_one_key_and_of_a_key_that_is_no_mail_run_as_before():
    """Their box is told a session is busy, and opens another (`resolve_session`). Only email work is held to one turn."""
    t = Thread(kind=Runner.CLOUD, midturn=True)
    first, second = t.dispatch("k1"), t.dispatch("k2")
    assert [claim.claim_next_turn(t.box), claim.claim_next_turn(t.box)] == [first, second]
    chat = Session.objects.create(workspace=t.agent.workspace, agent=t.agent, title="chat")
    asked, _ = harness.enqueue_turn(initiator=BY_CANOPY, session=chat, origin=Turn.ORIGIN_API, idempotency_key="c1",
                                    prompt="x", origin_ref={"thread_key": str(chat.pk)})
    assert claim.claim_next_turn(t.box) == asked
    beside = t.dispatch("k3", origin_ref={"thread_key": str(chat.pk)})
    assert routing.blocking_turn(beside) is None and claim.claim_next_turn(t.box) == beside


@pytest.mark.parametrize("order", [("mail", "dispatch"), ("dispatch", "mail")], ids="-then-".join)
def test_neither_is_told_to_resume_the_session_the_other_runs_in(order):
    t = Thread(kind=Runner.CLOUD, midturn=True)
    turns = {which: t.send(which, which) for which in order}
    Turn.objects.filter(pk__in=[x.pk for x in turns.values()]).update(status=Turn.RUNNING, claimed_by=t.box)
    for which, other in (order, order[::-1]):
        plan = session_sync.resolve_session(t.agent, MAIL, t.box, turn_id=turns[which].pk)
        assert not plan["reuse"] and str(turns[other].pk) in plan["busy"]


def _laptop(t, name):
    """Another laptop, and a chat it found open there in a task called "site-fix"."""
    box = Runner.objects.create(name=name, kind=Runner.EMDASH, host=name, owner=t.box.owner, workspace_id="w1",
                                status=Runner.ONLINE, last_heartbeat_at=timezone.now(), capabilities={"sessions": True})
    chat = Session.objects.create(workspace=t.agent.workspace, agent=t.agent, title="site-fix", origin="runner")
    RunnerBinding.objects.create(session=chat, runner=box, host=name, session_key="site-fix",
                                 emdash_project=t.agent.slug, thread_key="emdash:site-fix")
    turn, _ = harness.enqueue_turn(
        initiator=BY_CANOPY, session=chat, origin=Turn.ORIGIN_API, idempotency_key=name, prompt="x",
        origin_ref=_merge_origin_ref({}, thread_key="emdash:site-fix", session=chat))
    return box, turn


def test_tasks_of_one_name_on_two_laptops_do_not_wait_for_each_other():
    t = Thread(kind=Runner.EMDASH, midturn=False)
    (one, first), (two, second) = _laptop(t, "one"), _laptop(t, "two")
    assert claim.claim_next_turn(one) == first
    assert routing.blocking_turn(second) is None
    assert claim.claim_next_turn(two) == second


@ORDERS
def test_a_mail_thread_is_one_lane_whichever_machine_asks(order):
    """Before the box says so, nobody knows that it will not find the thread's session: the second waits all the same."""
    t = Thread(kind=Runner.CLOUD, midturn=True)
    other = Runner.objects.create(name="other", kind=Runner.CLOUD, host="other", owner=t.box.owner, workspace_id="w1")
    first = t.send(order[0], "k1")
    Turn.objects.filter(pk=first.pk).update(status=Turn.RUNNING, claimed_by=other)
    second = t.send(order[1], "k2")
    assert routing.blocking_turn(second) == first and claim.claim_next_turn(t.box) is None


def test_another_mail_still_joins_the_mail_being_answered():
    t = Thread(kind=Runner.CLOUD, midturn=True)
    first = t.mail("k1")
    assert claim.claim_next_turn(t.box) == first
    second = t.mail("k2")
    assert routing.blocking_turn(second) is None
    assert claim.claim_next_turn(t.box).rides_turn_id == first.pk


def test_another_thread_and_a_confined_callers_turn_have_sessions_of_their_own():
    t = Thread(kind=Runner.CLOUD, midturn=True)
    first = t.wake("k1")
    assert claim.claim_next_turn(t.box) == first
    elsewhere = session_sync.email_thread_session(t.agent, "1a2c32b76bdb9999", "Another")
    other, _ = harness.enqueue_turn(initiator=BY_CANOPY, session=elsewhere, origin=Turn.ORIGIN_EMAIL, prompt="mail",
                                    idempotency_key="o1", origin_ref={"thread_id": "1a2c32b76bdb9999"})
    confined = t.mail("k2")
    Turn.objects.filter(pk=confined.pk).update(capability="ask")
    confined.refresh_from_db()
    assert routing.blocking_turn(other) is None and routing.blocking_turn(confined) is None
    assert claim.claim_next_turn(t.box) == other


@ORDERS
def test_a_mail_is_not_told_to_resume_a_session_another_turn_runs_in(order):
    """Behind the claim, for turns already running side by side when this began to hold them apart."""
    t = Thread(kind=Runner.CLOUD, midturn=True)
    turns = {which: t.send(which, which) for which in order}
    Turn.objects.filter(pk__in=[x.pk for x in turns.values()]).update(status=Turn.RUNNING, claimed_by=t.box)
    plan = session_sync.resolve_session(t.agent, MAIL, t.box, turn_id=turns["mail"].pk)
    assert not plan["reuse"] and str(turns["wake"].pk) in plan["busy"]
    harness.finish_turn(Turn.objects.get(pk=turns["wake"].pk), status=Turn.DONE)
    plan = session_sync.resolve_session(t.agent, MAIL, t.box, turn_id=turns["mail"].pk)
    assert plan["reuse"] and plan["busy"] == ""


@pytest.mark.skipif(connection.vendor != "postgresql", reason="claims at the same moment need PostgreSQL")
@pytest.mark.parametrize("other", ["wake", "dispatch"])
def test_two_claims_at_the_same_moment_start_one_of_them(monkeypatch, other):
    t = Thread(kind=Runner.CLOUD, midturn=True)
    t.mail("k1"), t.send(other, "k2")
    ready, real = threading.Barrier(2, timeout=20), claim.hold_back_drills

    def together(runner, candidates):
        """Both have read what is running before either claims, and each goes for a different one."""
        kept = real(runner, candidates)
        ready.wait()
        mail = threading.current_thread().name == "mail"
        return [c for c in kept if (c.chat_session_id == t.anchor.pk) == mail]

    monkeypatch.setattr(claim, "hold_back_drills", together)
    got = []

    def claims():
        try:
            got.append(claim.claim_next_turn(t.box))
        finally:
            connections.close_all()

    both = [threading.Thread(target=claims, name=name) for name in ("mail", other)]
    for x in both:
        x.start()
    for x in both:
        x.join(60)
    assert len(got) == 2 and len([x for x in got if x is not None]) == 1

"""An email turn and a turn started in that email's work session never run at once.

The email turn's `chat_session` is its thread's own record; a woken turn, an approval's outcome or a person's message is
sent into the work session. Their box resumes ONE Claude session for both, and a second process resuming a session
another still holds ends the first. So whichever is second waits, whether or not the box delivers mid-turn.
"""
from __future__ import annotations

import threading

import pytest
from django.db import connection, connections

from apps.canopy_sessions.models import Session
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
def test_two_claims_at_the_same_moment_start_one_of_them(monkeypatch):
    t = Thread(kind=Runner.CLOUD, midturn=True)
    t.mail("k1"), t.wake("k2")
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

    both = [threading.Thread(target=claims, name=name) for name in ("mail", "wake")]
    for x in both:
        x.start()
    for x in both:
        x.join(60)
    assert len(got) == 2 and len([x for x in got if x is not None]) == 1

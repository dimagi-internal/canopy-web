"""A message joining a turn that is ending: each order the claim and the finish can take their row lock in.

`claim.claim_next_turn` locks the turn a message is to ride before making it a rider, and the finish writes that
row before it looks for riders. So whichever is first, the message ends up queued or ended, never left riding a
turn that is over. One side is held inside its transaction until PostgreSQL reports the other waiting for its lock.

Skipped on SQLite, which has no row locks; CI's `Backend pytest` job runs it.
"""
from __future__ import annotations

import threading
import time

import pytest
from django.db import connection, connections, transaction

from apps.harness import claim
from apps.harness import services as harness
from apps.harness.models import Runner, Turn
from tests.fixtures.midturn import BY_CANOPY, midturn_ctx, send_message

pytestmark = [
    pytest.mark.skipif(connection.vendor != "postgresql", reason="row locks need PostgreSQL"),
    pytest.mark.django_db(transaction=True),
]

WAIT = 20


@pytest.fixture
def ending():
    """(runner, a dispatched turn it runs, a message queued for that turn's conversation)."""
    _user, _ws, agent, session, runner = midturn_ctx(kind=Runner.CLOUD)
    first, _ = harness.enqueue_turn(initiator=BY_CANOPY, agent=agent, origin=Turn.ORIGIN_API,
                                    idempotency_key="a1", prompt="improve the targeting")
    assert claim.claim_next_turn(runner) == first
    Turn.objects.filter(pk=first.pk).update(canopy_session=session, session_key="s1", status=Turn.RUNNING)
    return runner, Turn.objects.get(pk=first.pk), send_message(session, "k2", "stop: the plan changed")


def _blocked_statement():
    """The statement another connection is waiting for a row lock with, once there is one; "" if none comes."""
    deadline = time.monotonic() + WAIT
    while time.monotonic() < deadline:
        with connection.cursor() as cursor:
            cursor.execute("SELECT pg_stat_clear_snapshot()")   # else one transaction keeps its first look
            cursor.execute("SELECT query FROM pg_stat_activity WHERE datname = current_database() "
                           "AND wait_event_type = 'Lock' AND pid <> pg_backend_pid()")
            if row := cursor.fetchone():
                return row[0]
        time.sleep(0.02)
    return ""


def _in_thread(fn):
    out: dict = {}

    def run():
        try:
            out["value"] = fn()
        except BaseException as exc:  # noqa: BLE001 — carried back to the test's own thread
            out["error"] = exc
        finally:
            connections.close_all()

    thread = threading.Thread(target=run)
    thread.start()

    def result():
        thread.join(2 * WAIT)
        assert not thread.is_alive(), "it hung"
        if "error" in out:
            raise out["error"]
        return out["value"]

    return result


def _runs_alone(message, runner):
    message.refresh_from_db()
    assert (message.status, message.rides_turn_id) == (Turn.QUEUED, None)
    got = claim.claim_next_turn(runner)
    assert got == message and got.rides_turn_id is None


def test_the_claim_first_the_finish_waits_and_then_finds_the_rider(ending):
    runner, first, message = ending
    joining, go_on = threading.Event(), threading.Event()

    def hold(execute, sql, params, many, context):
        """Stop the claim between its lock on the running turn and its commit."""
        done = execute(sql, params, many, context)
        if sql.startswith('UPDATE "harness_turn"') and '"rides_turn_id" = ' in sql and not joining.is_set():
            joining.set()
            assert go_on.wait(2 * WAIT)
        return done

    def claims():
        with connection.execute_wrapper(hold):
            return claim.claim_next_turn(runner)

    claimed = _in_thread(claims)
    assert joining.wait(WAIT), "the claim never made the message a rider"
    finished = _in_thread(lambda: harness.finish_turn(first, status=Turn.DONE))
    try:
        waiting = _blocked_statement()
    finally:
        go_on.set()
    rider = claimed()
    finished()

    assert waiting.startswith('UPDATE "harness_turn"'), "the finish did not wait for the claim"
    assert rider == message and rider.rides_turn_id == first.pk
    assert Turn.objects.get(pk=first.pk).status == Turn.DONE
    _runs_alone(message, runner)


def test_the_finish_first_the_claim_waits_and_then_leaves_the_message_queued(ending):
    runner, first, message = ending
    with transaction.atomic():
        harness.finish_turn(first, status=Turn.DONE)
        claimed = _in_thread(lambda: claim.claim_next_turn(runner))
        waiting = _blocked_statement()
    assert "FOR UPDATE" in waiting, "the claim did not wait for the finish"
    assert claimed() is None
    _runs_alone(message, runner)

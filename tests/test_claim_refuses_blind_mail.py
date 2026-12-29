"""An email turn is never given to a machine that reports it cannot read that agent's mailbox.

A laptop whose own Google sign-in had expired kept being given an agent's email turns and
failed each one, while a cloud machine that could read the mailbox stood ready. The runner's
`mailboxes_unreadable` report (Google refused its token, or it holds none) is a floor, like
its report that it cannot run the agent: such a machine neither claims the email nor holds
it back from another. With no other machine the email waits, and says why. A machine that
reports nothing, a report gone stale, mail canopy itself hosts and every other kind of turn
are treated as before.
"""
from __future__ import annotations

import datetime as dt

import pytest
from django.utils import timezone

from apps.attention import alerts
from apps.attention.models import Alert
from apps.harness import claim, mail_reading, waiting
from apps.harness.alerts import stuck_message, unclaimable
from apps.harness.models import Runner, RunnerAssignment, Turn, TurnEvent
from tests.test_claim_refuses_unservable_agents import _beat, _offline, fleet  # noqa: F401  (fixture)

pytestmark = pytest.mark.django_db

BOX = "fizzy@example.org"
OTHER = "other@example.org"


def _mail(fizzy, key="m", age=3600, mailbox="Fizzy@Example.org", **more):
    ref = {"backend": "gmail", "mailbox": mailbox, "thread_id": key}
    t = Turn.objects.create(**{"agent": fizzy, "origin": Turn.ORIGIN_EMAIL, "idempotency_key": key, "routing": Turn.ANY,
                               "prompt": "an email", "origin_ref": ref, **more})
    Turn.objects.filter(pk=t.pk).update(created_at=timezone.now() - dt.timedelta(seconds=age))
    return t


def _blind(runner, *boxes, readable=()):
    _beat(runner, mailboxes_readable=list(readable), mailboxes_unreadable=list(boxes or [BOX]))


@pytest.fixture
def routed(fleet):  # noqa: F811
    """The laptop first, the cloud machine second: the order in which the email went wrong."""
    RunnerAssignment.objects.create(agent=fleet["fizzy"], runner=fleet["laptop"], rank=0)
    RunnerAssignment.objects.create(agent=fleet["fizzy"], runner=fleet["cloud"], rank=1)
    # The laptop's beats carry its projects, as a real one's do.
    return fleet


def _row(world, turn):
    return {r["turn_id"]: r for r in claim.unclaimable_queued_turns(world["jj"])}.get(str(turn.pk))


def test_a_machine_that_cannot_read_the_mailbox_is_not_given_its_mail(routed):
    laptop, cloud = routed["laptop"], routed["cloud"]
    _blind(laptop)
    t = _mail(routed["fizzy"], age=0)
    assert claim.claim_next_turn(laptop) is None
    said = TurnEvent.objects.filter(turn=t, kind="waiting").last().payload["skipped"]
    assert "cannot read" in said and BOX in said
    # Out of the list, not merely passed over: the next machine takes it at once, not after the grace.
    assert claim.claim_next_turn(cloud).pk == t.pk


def test_it_takes_the_mail_again_once_it_reads_the_mailbox(routed):
    laptop = routed["laptop"]
    _blind(laptop)
    t = _mail(routed["fizzy"])
    assert claim.claim_next_turn(laptop) is None
    _beat(laptop, mailboxes_readable=[BOX])
    assert claim.claim_next_turn(laptop).pk == t.pk


@pytest.mark.parametrize("beat", [
    {},                                                                    # an older runner: nothing at all
    {"mailboxes_readable": []},                                            # reads none, and names none it was refused
    {"mailboxes_readable": [OTHER]},
    {"mailboxes_readable": [], "mailboxes_unreadable": [OTHER]},
    {"mailboxes_readable": [BOX], "mailboxes_unreadable": [BOX]},          # says both: it reads it
])
def test_a_machine_that_does_not_say_so_is_treated_as_before(routed, beat):
    laptop = routed["laptop"]
    _beat(laptop, **beat)
    t = _mail(routed["fizzy"])
    assert claim.claim_next_turn(laptop).pk == t.pk


@pytest.mark.parametrize("turn", [
    {"origin": Turn.ORIGIN_API},                                           # not an email
    {"origin_ref": {"backend": "ses", "mailbox": BOX, "thread_id": "m"}},  # mail canopy hosts: no Google sign-in
    {"origin_ref": {"thread_id": "m"}},                                    # names no mailbox
    {"origin_ref": {"backend": "gmail", "mailbox": None}},
])
def test_only_mail_that_needs_the_sign_in_is_held(routed, turn):
    laptop = routed["laptop"]
    _blind(laptop)
    t = _mail(routed["fizzy"], **turn)
    assert claim.claim_next_turn(laptop).pk == t.pk


def _aged(runner, *, checked, beat):
    now = timezone.now()
    Runner.objects.filter(pk=runner.pk).update(mailboxes_checked_at=now - checked, last_heartbeat_at=now - beat)
    runner.refresh_from_db()


def test_a_stale_report_strands_no_mail(routed):
    laptop, t = routed["laptop"], _mail(routed["fizzy"])
    _blind(laptop)
    # Off for the night, then for longer than its word is believed.
    _aged(laptop, checked=dt.timedelta(hours=5), beat=dt.timedelta(hours=5))
    assert mail_reading.refusal(laptop, t)
    _aged(laptop, checked=dt.timedelta(hours=7), beat=dt.timedelta(hours=7))
    assert mail_reading.refusal(laptop, t) is None
    # It beats on, and stopped saying what it reads.
    _aged(laptop, checked=dt.timedelta(minutes=16), beat=dt.timedelta(0))
    assert claim.claim_next_turn(laptop).pk == t.pk


def test_neither_a_pin_nor_a_threads_own_machine_gets_past_it(routed):
    from apps.canopy_sessions.models import RunnerBinding, Session

    laptop, cloud, fizzy = routed["laptop"], routed["cloud"], routed["fizzy"]
    _blind(laptop)
    pinned = _mail(fizzy, key="p", pinned_runner=laptop)
    assert claim.claim_next_turn(laptop) is None
    pinned.delete()
    held = Session.objects.create(agent=fizzy, workspace_id="strategy", created_by=routed["jj"])
    RunnerBinding.objects.create(session=held, runner=laptop, thread_key="m", session_key="k")
    t = _mail(fizzy, age=0)
    assert claim.claim_next_turn(laptop) is None
    assert claim.claim_next_turn(cloud).pk == t.pk


def test_a_strict_rule_waits_and_does_not_fall_through(routed):
    RunnerAssignment.objects.create(agent=routed["fizzy"], runner=routed["laptop"], rank=0,
                                    source=Turn.ORIGIN_EMAIL, strict=True)
    _blind(routed["laptop"])
    _mail(routed["fizzy"])
    assert claim.claim_next_turn(routed["laptop"]) is None and claim.claim_next_turn(routed["cloud"]) is None


@pytest.mark.parametrize("cloud", ["blind", "offline"])
def test_with_no_other_machine_it_waits_and_says_why_where_waiting_turns_show(routed, cloud, monkeypatch):
    monkeypatch.setattr(alerts, "SOURCES", [unclaimable.__name__])
    monkeypatch.setattr(alerts, "send_to_user", lambda *a, **k: False)
    _blind(routed["laptop"])
    _blind(routed["cloud"]) if cloud == "blind" else _offline(routed["cloud"])
    t = _mail(routed["fizzy"])
    assert claim.claim_next_turn(routed["laptop"]) is None
    row = _row(routed, t)
    assert row["kind"] == "config", "the kind the alert for turns nobody can take reads"
    for words in (row["reason"], waiting.explain(t)):
        assert BOX in words and "shayoni-win-cdp" in words and "sign in" in words.lower(), words
        assert cloud == "offline" or "cloud-ec2-2" in words
    assert "sign-in" in stuck_message._why_waiting(t, claim.turn_reach(t)), "what its sender is told"
    unclaimable.forget()
    alerts.tick(timezone.now())
    assert BOX in str(Alert.objects.filter(kind=unclaimable.KIND).values().get()), "its owner's alert names the mailbox"


@pytest.mark.parametrize("held", ["pinned", "bound"])
def test_an_email_held_to_one_machine_says_so_and_does_not_blame_the_others(routed, held):
    from apps.canopy_sessions.models import RunnerBinding, Session

    laptop, fizzy = routed["laptop"], routed["fizzy"]
    Runner.objects.filter(pk=laptop.pk).update(capabilities={**laptop.capabilities, "sessions": True})
    _blind(laptop)
    if held == "pinned":
        t = _mail(fizzy, pinned_runner=laptop)
    else:
        chat = Session.objects.create(agent=fizzy, workspace_id="strategy", created_by=routed["jj"])
        RunnerBinding.objects.create(session=chat, runner=laptop, session_key="k")
        t = _mail(fizzy, agent=None, chat_session=chat)
    assert claim.claim_next_turn(laptop) is None and claim.claim_next_turn(routed["cloud"]) is None
    for words in (_row(routed, t)["reason"], waiting.explain(t)):
        assert "shayoni-win-cdp" in words and BOX in words and "no other machine takes it" in words, words


def test_a_machine_that_can_take_it_raises_nothing(routed):
    _blind(routed["laptop"])
    t = _mail(routed["fizzy"])
    assert _row(routed, t) is None
    assert claim.turn_reach(t).kind == claim.LIVE and [r.name for r in claim.turn_reach(t).runners] == ["cloud-ec2-2"]


def test_the_report_is_the_machines_own_and_never_set_by_hand(routed, client):
    laptop = routed["laptop"]
    _blind(laptop)
    _beat(laptop)  # a beat that did not look says nothing about it
    assert laptop.capabilities["mail_unreadable"] == [BOX]
    client.force_login(laptop.owner)
    r = client.patch(f"/api/harness/runners/{laptop.pk}", data={"capabilities": {"mail_unreadable": []}},
                     content_type="application/json")
    assert r.status_code == 422


def test_the_claim_asks_no_query_more_for_it(routed):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    laptop = routed["laptop"]
    counts = []
    for beat in ({"mailboxes_readable": []}, {"mailboxes_readable": [], "mailboxes_unreadable": [BOX]}):
        Turn.objects.all().delete()
        RunnerAssignment.objects.filter(runner=laptop).update(enabled=False)  # so neither claims
        _beat(laptop, **beat)
        _mail(routed["fizzy"])
        claim.claim_next_turn(laptop)
        with CaptureQueriesContext(connection) as seen:
            claim.claim_next_turn(laptop)
        counts.append(len(seen))
    assert counts[1] <= counts[0]

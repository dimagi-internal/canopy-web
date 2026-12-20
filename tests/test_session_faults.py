"""Faults are the fleet's, not the person's (apps/canopy_sessions/faults.py, feed.py).

A session whose turn failed, stalled or was never picked up is `working` with a `delayed`
marker: never on the person's feed, never a push, and handed to a failure investigation
whose holder the marker names. The one thing a person can fix — their own unsent text in
the prompt box — is `yours` and blocking. A paused/offline box is told to its OWNER once,
per runner (`feed_status` "parked"), and to nobody else.
"""
from __future__ import annotations

import datetime as dt
from types import SimpleNamespace

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from apps.agents.models import Agent
from apps.canopy_sessions import faults, feed, provenance
from apps.canopy_sessions.models import Message, RunnerBinding, Session, SessionParticipant
from apps.harness.ledger import append_events
from apps.harness.models import FailureInvestigation, Runner, Turn
from apps.harness.testing import enrolled
from apps.push import services as push_services
from apps.workspaces.models import Workspace, WorkspaceMembership

pytestmark = pytest.mark.django_db


@pytest.fixture
def world(settings):
    settings.CANOPY_AUTO_DEBUG, settings.CANOPY_AUTO_DEBUG_AGENT = True, "ada"
    jj = User.objects.create_user("jj", "jj@dimagi.com", "pw")
    mate = User.objects.create_user("mate", "mate@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="w1", display_name="W1", created_by=jj)
    for u, role in ((jj, WorkspaceMembership.OWNER), (mate, WorkspaceMembership.EDITOR)):
        WorkspaceMembership.objects.create(user=u, workspace=ws, role=role)
    for slug in ("hal", "ada"):
        login = User.objects.create_user(slug, f"{slug}@dimagi-ai.com", "pw")
        WorkspaceMembership.objects.create(user=login, workspace=ws, role=WorkspaceMembership.EDITOR)
        Agent.objects.create(slug=slug, name=slug.title(), workspace=ws, owner=jj, user=login)
    laptop = enrolled(Runner.objects.create(
        name="jj-laptop", workspace=ws, kind=Runner.LOCAL, status=Runner.ONLINE, host="mac",
        last_heartbeat_at=timezone.now(), owner=jj))
    c = Client()
    c.force_login(jj)
    return SimpleNamespace(jj=jj, mate=mate, ws=ws, hal=Agent.objects.get(slug="hal"), laptop=laptop, c=c)


def _chat(w, *, runner=None, created_by=None, said=(("user", "Ship it"),)):
    s = Session.objects.create(workspace=w.ws, agent=w.hal, title="chat", created_by=created_by or w.jj)
    for u in {w.jj, w.mate}:
        SessionParticipant.objects.create(session=s, user=u, role=SessionParticipant.EDITOR)
    if runner is not None:
        RunnerBinding.objects.create(session=s, runner=runner, session_key="task-1", live_seen_at=timezone.now())
    for i, (role, text) in enumerate(said):
        Message.objects.create(session=s, turn_index=i, role=role, plaintext=text, typed=role == "user")
    return s


def _turn(w, s, status, *, ago=dt.timedelta(minutes=2), claimed=True, **kw):
    now = timezone.now()
    return Turn.objects.create(
        chat_session=s, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="Ship it", status=status,
        idempotency_key=f"t-{Turn.objects.count()}", initiator_kind="user", initiator_user=w.jj,
        claimed_by=w.laptop if claimed else None, claimed_at=now - ago if claimed else None,
        finished_at=now - ago if status not in Turn.NON_TERMINAL else None, **kw)


def _row(w, s, *, as_=None):
    c = w.c
    if as_ is not None:
        c = Client()
        c.force_login(as_)
    rows = c.get("/api/canopy-sessions/", {"reply": "true", "state": "active"}).json()
    return next(r for r in rows if r["id"] == str(s.id))


# --- the person's own: held prompt --------------------------------------------------

def test_a_held_prompt_is_yours_and_blocking(world):
    s = _chat(world, runner=world.laptop)
    t = _turn(world, s, Turn.FAILED)
    append_events(t, [{"kind": "status", "payload": {"status": "collision"}}])
    row = _row(world, s)
    assert row["attention"]["move"] == "yours" and row["attention"]["blocking"] is True
    assert "send or clear the text" in row["attention"]["why"]
    assert row["attention"]["delayed"] is None
    assert row["feed_status"] == feed.WAITING


# --- the fleet's: each fault -------------------------------------------------------

def test_a_failed_turn_is_working_and_delayed_off_the_feed_with_no_push(world):
    s = _chat(world, runner=world.laptop, said=(("user", "Ship it"), ("assistant", "On it.")))
    t = _turn(world, s, Turn.FAILED)
    row = _row(world, s)
    assert row["attention"]["move"] == "working"
    assert row["attention"]["delayed"]["kind"] == "failed"
    assert row["feed_status"] == ""
    assert push_services._worth_a_push(s, world.jj) is False
    # The investigation that holds it names who has it.
    inv = FailureInvestigation.objects.create(
        workspace=world.ws, fingerprint="fp-1", first_seen=timezone.now(), last_seen=timezone.now(),
        turn_ids=[str(t.pk)])
    delayed = _row(world, s)["attention"]["delayed"]
    assert (delayed["handled_by"], delayed["investigation_id"]) == ("Ada", inv.pk)
    # Handed to a person, it names them.
    FailureInvestigation.objects.filter(pk=inv.pk).update(status=FailureInvestigation.ESCALATED, handler=world.mate)
    assert _row(world, s)["attention"]["delayed"]["handled_by"] == "mate"


def test_a_message_never_picked_up_is_investigated_once_and_names_who_has_it(world):
    s = _chat(world, runner=world.laptop, said=(("user", "Ship it"),))
    _turn(world, s, Turn.DONE)
    before = _row(world, s)["attention"]
    assert before["move"] == "working" and before["delayed"]["kind"] == "unpicked"
    assert before["delayed"]["handled_by"] == "canopy"
    assert faults.sweep() == {"retried": 0, "opened": 1}
    inv = FailureInvestigation.objects.get(fingerprint__isnull=False, normalized_note__startswith="session-unpicked")
    delayed = _row(world, s)["attention"]["delayed"]
    assert (delayed["handled_by"], delayed["investigation_id"]) == ("Ada", inv.pk)
    assert _row(world, s)["feed_status"] == ""
    assert push_services._worth_a_push(s, world.jj) is False
    # Deduplicated per session: the next pass opens nothing and adds no occurrence.
    assert faults.sweep()["opened"] == 0
    inv.refresh_from_db()
    assert inv.occurrences == 1
    # The fault is counted in how the session went (Brain provenance).
    assert provenance.of(s)["faults"] == 1


def test_a_message_withdrawn_by_stop_is_the_persons_not_a_fault(world):
    """Stop cancels the queued message behind the running one: the person withdrew it, so
    the session is theirs and the sweep opens nothing."""
    from apps.harness import services as harness_services

    s = _chat(world, runner=world.laptop, said=(("user", "Ship it"), ("assistant", "On it."), ("user", "Done")))
    running = _turn(world, s, Turn.RUNNING)
    queued = _turn(world, s, Turn.QUEUED, claimed=False, ago=dt.timedelta(seconds=10))
    harness_services.cancel_turn(running, by="jj")
    harness_services.cancel_turn(queued, by="jj")
    Turn.objects.filter(pk=running.pk).update(status=Turn.CANCELLED, finished_at=timezone.now())
    queued.refresh_from_db()
    assert queued.status == Turn.CANCELLED
    attention = _row(world, s)["attention"]
    assert (attention["move"], attention["why"], attention["delayed"]) == ("yours", "stopped", None)
    assert faults.sweep() == {"retried": 0, "opened": 0}
    assert not FailureInvestigation.objects.filter(normalized_note__startswith="session-unpicked").exists()


def test_a_cancel_nobody_asked_for_still_reads_as_unpicked(world):
    s = _chat(world, runner=world.laptop, said=(("user", "Ship it"),))
    _turn(world, s, Turn.CANCELLED, claimed=False)
    assert _row(world, s)["attention"]["delayed"]["kind"] == "unpicked"


def test_a_stall_is_investigated(world, monkeypatch):
    s = _chat(world, runner=world.laptop, said=(("user", "Ship it"), ("assistant", "Working on it.")))
    _turn(world, s, Turn.DONE, ago=dt.timedelta(hours=1))
    stalled = feed.Facts(engine_running=True, last_activity_at=timezone.now() - dt.timedelta(minutes=45))
    monkeypatch.setattr(feed, "facts_for_page", lambda rows, viewer=None: [stalled for _ in rows])
    assert faults.sweep()["opened"] == 1
    assert FailureInvestigation.objects.filter(normalized_note__startswith="session-stalled").count() == 1


def test_a_dropped_unclaimed_message_is_offered_again_once(world):
    s = _chat(world, runner=world.laptop, said=(("user", "Ship it"),))
    t = _turn(world, s, Turn.MISSED, claimed=False)
    assert faults.sweep()["retried"] == 1
    t.refresh_from_db()
    assert t.status == Turn.QUEUED and t.origin_ref[faults.RETRIED] == "reoffered"
    assert _row(world, s)["attention"]["why"] == "queued"
    # Once only: dropped again, it is investigated, not offered a third time.
    Turn.objects.filter(pk=t.pk).update(status=Turn.MISSED, finished_at=timezone.now())
    assert faults.sweep() == {"retried": 0, "opened": 1}


def test_a_failed_delivery_that_never_landed_is_retried_once(world):
    s = _chat(world, runner=world.laptop, said=(("user", "Ship it"), ("assistant", "Done before.")))
    t = _turn(world, s, Turn.FAILED)
    append_events(t, [{"kind": "status", "payload": {"status": "delivery_failed", "landed": "no"}}])
    assert faults.sweep()["retried"] == 1
    t.refresh_from_db()
    assert t.status == Turn.QUEUED and t.claimed_by_id is None and t.origin_ref[faults.RETRIED] == "retried"


def test_a_failed_turn_that_did_run_is_not_retried(world):
    s = _chat(world, runner=world.laptop, said=(("user", "Ship it"), ("assistant", "Half done.")))
    t = _turn(world, s, Turn.FAILED)
    append_events(t, [{"kind": "status", "payload": {"status": "delivery_confirmed", "landed": "yes"}}])
    faults.sweep()
    t.refresh_from_db()
    assert t.status == Turn.FAILED


# --- the box: one notice for its owner ---------------------------------------------

def test_the_owner_of_a_paused_box_gets_the_notice_and_nobody_else_does(world):
    Runner.objects.filter(pk=world.laptop.pk).update(status=Runner.PAUSED)
    s = _chat(world, runner=world.laptop, created_by=world.mate)
    _turn(world, s, Turn.QUEUED, claimed=False)
    mine = _row(world, s)
    assert mine["attention"]["move"] == "working"
    assert mine["attention"]["why"] == "waiting for jj-laptop"
    assert mine["feed_status"] == feed.PARKED
    # The colleague whose session it is: not their box, so no notice (and not their move).
    theirs = _row(world, s, as_=world.mate)
    assert theirs["attention"]["move"] == "working" and theirs["feed_status"] == ""
    assert push_services._worth_a_push(s, world.mate) is False


def test_someone_elses_box_tells_me_nothing(world):
    box = enrolled(Runner.objects.create(
        name="mate-laptop", workspace=world.ws, kind=Runner.LOCAL, status=Runner.PAUSED, host="mac",
        last_heartbeat_at=timezone.now(), owner=world.mate))
    s = _chat(world, runner=box)
    _turn(world, s, Turn.QUEUED, claimed=False)
    row = _row(world, s)
    assert row["attention"]["why"] == "waiting for mate-laptop"
    assert row["feed_status"] == ""


"""An unattended session whose agent stopped mid-work (apps/canopy_sessions/stopped_midwork.py):
the settle opens ONE failure investigation for it, and for nothing that is not clearly that."""
from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from django.test import override_settings
from django.utils import timezone

from apps.canopy_sessions import housekeeping, stopped_midwork
from apps.canopy_sessions.models import Message, RunnerBinding, Session, SessionParticipant
from apps.harness import auto_debug, sweeps
from apps.harness import initiator as who
from apps.harness.models import FailureInvestigation, Runner, RunnerDrill, Turn

from .fixtures.session_ownership import _as, w  # noqa: F401 — the fixture

pytestmark = pytest.mark.django_db
_WORLD = w

U, A, CALL, RESULT = Message.USER, Message.ASSISTANT, Message.TOOL_USE, Message.TOOL_RESULT
DIED = ((U, "/hal:turn alarm"), (CALL, ""), (RESULT, "Exit code 137"))


def _session(w, rows=DIED, *, idle_min=20, origin=Turn.ORIGIN_EMAIL, turn=None, **binding):
    """A session the laptop made for an alarm: its turn done at creation, its box reporting it."""
    now = timezone.now()
    then = now - timedelta(minutes=idle_min)
    s = Session.objects.create(workspace=w["ws"], agent=w["hal"], title="hal: alarm", origin="runner")
    t = Turn.objects.create(**{**dict(
        agent=w["hal"], canopy_session=s, origin=origin, prompt="/hal:turn alarm", status=Turn.DONE, turn_mode="auto",
        initiator_kind="system", claimed_by=w["box"], finished_at=then - timedelta(minutes=2),
        idempotency_key=uuid.uuid4().hex), **(turn or {})})
    for i, (role, text) in enumerate(rows):
        Message.objects.create(session=s, role=role, plaintext=text, turn_index=i)
    Message.objects.filter(session=s).update(created_at=then)
    Session.objects.filter(pk=s.pk).update(created_at=then - timedelta(minutes=3))
    Turn.objects.filter(pk=t.pk).update(created_at=then - timedelta(minutes=3))
    RunnerBinding.objects.create(**{**dict(
        session=s, runner=w["box"], session_key=f"c-{s.pk}", agent_status="idle", reported_at=now, live_seen_at=now,
        last_interacted_at=then), **binding})
    return s, t


def _actions():
    return [r.action for r in housekeeping.settle(dry_run=False)]


@pytest.mark.parametrize("rows", [
    DIED,
    ((U, "go"), (CALL, "")),
    # Words said on the way are not a closing reply, and such a session is not archived as done.
    ((U, "go"), (A, "Checking the disk."), (CALL, ""), (RESULT, "Exit code 137")),
])
def test_a_session_that_stopped_mid_work_is_investigated_once(w, rows):
    s, turn = _session(w, rows)
    assert _actions() == ["investigated"]
    inv = FailureInvestigation.objects.get()
    assert inv.turn_ids == [str(turn.pk)] and inv.agents == ["hal"] and inv.status == FailureInvestigation.OPEN
    assert inv.debug_turn.prompt.startswith(f"/ada:debug-failure --investigation {inv.pk}\n")
    assert str(s.pk) in inv.debug_turn.prompt
    assert "Exit code 137" not in inv.sample_note and "Checking the disk" not in inv.sample_note
    s.refresh_from_db()
    assert (s.status, s.reap_state) == (Session.ACTIVE, "")
    # Never a second, not even once the first is resolved.
    assert _actions() == ["left_open"]
    auto_debug.resolve(inv, note="the box ran out of memory")
    assert _actions() == ["left_open"]
    inv.refresh_from_db()
    assert inv.occurrences == 1 and auto_debug.debug_turns().count() == 1


@override_settings(SESSION_SETTLE_ENABLED=True)
def test_the_clock_does_it_and_the_switch_stops_it(w):
    _session(w)
    housekeeping.set_state(housekeeping.SETTLE, enabled=False, reason="hold", user=w["jj"])
    sweeps.settle_unattended_sessions()
    assert not FailureInvestigation.objects.exists()
    housekeeping.set_state(housekeeping.SETTLE, enabled=True, reason="go", user=w["jj"])
    sweeps.settle_unattended_sessions()
    assert FailureInvestigation.objects.count() == 1


def test_a_dry_run_says_so_and_opens_nothing(w):
    s, _ = _session(w)
    body = _as(w["jj"]).post("/api/canopy-sessions/settle/run", {"dry_run": True},
                             content_type="application/json").json()
    assert [(r["id"], r["action"]) for r in body["rows"]] == [(str(s.pk), "investigated")]
    assert not FailureInvestigation.objects.exists() and not s.ownership_events.exists()


def _fires_not(expect=("left_open",)):
    assert tuple(_actions()) == tuple(expect)
    assert not FailureInvestigation.objects.exists()


def test_not_before_it_has_been_quiet_long_enough(w):
    _session(w, ((U, "go"), (A, "Checking."), (CALL, "")), idle_min=5)
    _fires_not()   # and not archived as done either


@pytest.mark.parametrize("binding", [
    {"agent_status": "working"},          # a tool still running, however long it is silent
    {"agent_status": "awaiting-input"}, {"agent_status": "interrupted"}, {"agent_status": "completed"},
    {"agent_status": ""},                 # the box cannot say
    {"agent_status_stale": True},         # still writing
    {"subagents": [{"state": "running"}]},
    {"pending_question": {"question": "Which one?", "options": []}},
    {"pending_answer": {"id": "x", "option": 1}},
    {"backfill_requested": True}, {"close_requested": True},
])
def test_not_while_anything_runs_or_waits_on_it(w, binding):
    _session(w, **binding)
    _fires_not()


def test_not_while_a_turn_is_queued_on_it(w):
    s, _ = _session(w)
    Turn.objects.create(agent=w["hal"], canopy_session=s, origin=Turn.ORIGIN_EMAIL, prompt="again",
                        status=Turn.QUEUED, idempotency_key=uuid.uuid4().hex)
    _fires_not()


@pytest.mark.parametrize("rows", [(), ((U, "/hal:turn alarm"),)])
def test_not_when_the_transcript_has_not_arrived(w, rows):
    _session(w, rows)
    _fires_not()


def test_not_when_the_stored_transcript_is_behind_the_box(w):
    _session(w, last_interacted_at=timezone.now() - timedelta(minutes=16))
    _session(w, tail=[{"role": "user", "text": "go"}, {"role": "assistant", "text": "All handled."}])
    assert "investigated" not in _actions()
    assert not FailureInvestigation.objects.exists()


def test_not_when_its_box_is_gone_or_no_longer_reports_it(w):
    _session(w, reported_at=timezone.now() - timedelta(minutes=10))
    _fires_not()
    RunnerBinding.objects.update(reported_at=timezone.now())
    Runner.objects.filter(pk=w["box"].pk).update(last_heartbeat_at=timezone.now() - timedelta(hours=1))
    _fires_not()


def test_not_with_a_closing_reply(w):
    _session(w, (*DIED, (A, "The disk alarm is handled.")))
    _fires_not(("settled",))


@pytest.mark.parametrize("turn", [
    {"turn_mode": "manual"}, {"origin": Turn.ORIGIN_CANOPY_WEB_CHAT, "initiator_kind": "user"},
    {"initiator_kind": "user"},           # mail a member sent
])
def test_not_a_persons_conversation(w, turn):
    _session(w, turn=turn)
    _fires_not(())


@pytest.mark.parametrize("how", ["participant", "chat", "typed"])
def test_not_once_a_person_joined(w, how):
    s, _ = _session(w)
    if how == "participant":
        SessionParticipant.objects.create(session=s, user=w["mate"], role=SessionParticipant.EDITOR)
    elif how == "chat":
        t = Turn.objects.create(chat_session=s, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="hi",
                                status=Turn.DONE, initiator_kind="user", initiator_user=w["mate"],
                                idempotency_key=uuid.uuid4().hex)
        Turn.objects.filter(pk=t.pk).update(created_at=timezone.now() - timedelta(minutes=30))
    else:
        Message.objects.filter(session=s, turn_index=0).update(typed=True)
        Message.objects.create(session=s, role=U, plaintext="stop there", typed=True, turn_index=50)
        Message.objects.create(session=s, role=CALL, plaintext="", turn_index=51)
        Message.objects.filter(session=s).update(created_at=timezone.now() - timedelta(minutes=20))
    _fires_not()


def test_an_agents_own_login_in_it_is_not_a_person(w):
    s, _ = _session(w)
    SessionParticipant.objects.create(session=s, user=w["ada_login"], role=SessionParticipant.OWNER)
    assert _actions() == ["investigated"]


def test_not_when_its_turn_is_already_in_an_open_investigation(w):
    _, turn = _session(w)
    auto_debug.on_turn_troubled(turn, kind="something-else", note="Already known.")
    assert _actions() == ["left_open"]
    assert FailureInvestigation.objects.count() == 1


def test_not_a_readiness_drill(w):
    _, turn = _session(w)
    RunnerDrill.objects.create(turn=turn, runner=w["box"], agent=w["hal"])
    _fires_not()


def test_a_run_opens_only_so_many_and_the_next_takes_the_rest(w):
    for _ in range(stopped_midwork.MAX_PER_RUN + 1):
        _session(w)
    assert sorted(_actions()) == ["investigated"] * stopped_midwork.MAX_PER_RUN + ["left_open"]
    assert _actions().count("investigated") == 1
    # auto-debug's own hourly cap still holds the turns back.
    assert auto_debug.debug_turns().count() <= 3


@override_settings(CANOPY_AUTO_DEBUG=False)
def test_with_auto_debug_off_nothing_is_recorded_and_it_may_still_be_investigated_later(w):
    s, _ = _session(w)
    _fires_not()
    assert not s.ownership_events.exists()


def test_the_debuggers_own_stopped_session_starts_no_other(w):
    _, failed = _session(w)
    _actions()
    inv = FailureInvestigation.objects.get()
    debug = inv.debug_turn
    s, t = _session(w)
    t.delete()
    then = timezone.now() - timedelta(minutes=30)
    Turn.objects.filter(pk=debug.pk).update(status=Turn.DONE, canopy_session=s, turn_mode="auto", finished_at=then,
                                            created_at=then)
    assert debug.initiator_kind == who.SYSTEM
    assert "investigated" not in _actions()
    inv.refresh_from_db()
    assert inv.status == FailureInvestigation.DEBUGGER_FAILED and auto_debug.debug_turns().count() == 1

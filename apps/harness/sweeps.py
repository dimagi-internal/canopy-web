"""The harness's periodic jobs, run on the off-request clock (apps/common/ticks.py).

They do not ride runner traffic (the queue sweeps every claim poll, the
scheduled unpause every heartbeat), which would stop whenever no runner was
polling. Registered from HarnessConfig.ready().
"""
from __future__ import annotations

import logging
from datetime import timedelta

from django.conf import settings
from django.db.models import Max
from django.utils import timezone

from . import sensitivity
from .claim import sweep_expired_leases
from .drills import check_updated_runners, expire_stale_drills
from .models import FleetHold, Turn
from .schedule_turns import release_stale_occurrence_turns_all, skip_late_scheduled_turns
from .services import wake_due_runners as _wake_due_runners
from .turn_close import close_turn
from .waiting import note_waiting_turns

logger = logging.getLogger(__name__)


def queue_sweeps_every_s() -> float:
    return float(getattr(settings, "HARNESS_QUEUE_SWEEP_TICK_S", 15) or 0)


def queue_sweeps() -> None:
    """Close what can no longer run: expired leases, stale schedule-occurrence
    turns, scheduled slots too late to fire (MISSED), stale readiness drills.

    Not while the FLEET-WIDE hold is on: `skip_late_scheduled_turns` would close a
    held schedule slot as MISSED after 30 minutes, erasing it from the very queue
    the hold exists to show. On release the next tick runs them, so stale slots
    close then instead of firing as a burst. Each sweep is guarded on its own: one
    failing must not stop the rest."""
    if FleetHold.is_held():
        return
    for sweep in (sweep_expired_leases, release_stale_occurrence_turns_all,
                  skip_late_scheduled_turns, expire_stale_drills):
        try:
            sweep()
        except Exception:  # noqa: BLE001
            logger.exception("queue sweep %s failed", sweep.__name__)


#: Why `expire_unrun_sensitive_turns` closed a turn: said on the turn, in its note.
UNRUN_SENSITIVE_NOTE = ("a sensitive turn that no runner started within its deadline is closed, "
                        "so its words are not kept waiting")


def sensitive_turn_deadline() -> timedelta:
    return timedelta(seconds=int(getattr(settings, "CANOPY_SENSITIVE_TURN_DEADLINE_SECONDS", 3600)))


def expire_unrun_sensitive_turns(now=None) -> int:
    """Close every sensitive turn still QUEUED or CLAIMED past its deadline
    (`CANOPY_SENSITIVE_TURN_DEADLINE_SECONDS` after it could first run:
    `_unrun_past_deadline`) through
    `close_turn`, which wipes its prompt — the person's words, in clear, held only so
    a runner could run it. Runs whatever the fleet hold says: a held turn's words
    are no safer for waiting. A turn that started (RUNNING, NEEDS_HUMAN) is live and
    ends the ordinary way. Returns how many it closed."""
    now = now or timezone.now()
    stale = (Turn.objects.filter(status__in=[Turn.QUEUED, Turn.CLAIMED],
                                 created_at__lt=now - sensitive_turn_deadline())
             .select_related("chat_session", "canopy_session", "parent_session", "parent_turn__chat_session",
                             "parent_turn__parent_session"))
    closed = 0
    for turn in stale.iterator(chunk_size=200):
        if not sensitivity.is_sensitive(turn):
            continue
        if not _unrun_past_deadline(turn, now):
            continue
        if close_turn(turn, Turn.MISSED, UNRUN_SENSITIVE_NOTE,
                      from_states=[Turn.QUEUED, Turn.CLAIMED], now=now,
                      event={"reason": "sensitive_deadline"}, auto_debug=False):
            closed += 1
    return closed


def _unrun_past_deadline(turn, now) -> bool:
    """Whether a queued sensitive turn has waited out its deadline since it could
    first RUN. A follow-up queued behind a turn of its conversation still running
    is not stale, however long that turn takes; once the conversation is free, its
    clock starts from when the last turn before it that ran ended (`finished_at`),
    or from when it was asked if that is later."""
    conversation = turn.chat_session_id or turn.canopy_session_id
    if not conversation:
        return True
    others = Turn.objects.filter(sensitivity.turns_of_q(conversation)).exclude(pk=turn.pk)
    if others.filter(status__in=[Turn.RUNNING, Turn.NEEDS_HUMAN]).exists():
        return False
    # Only a turn that RAN held the conversation; one closed unrun (by this sweep) did not.
    last_end = others.filter(status__in=list(Turn.TERMINAL), started_at__isnull=False,
                             created_at__lte=turn.created_at).aggregate(m=Max("finished_at"))["m"]
    runnable_since = max(turn.created_at, last_end) if last_end else turn.created_at
    return runnable_since < now - sensitive_turn_deadline()


def wake_due_runners() -> None:
    """Run every scheduled unpause that has come due, fleet-wide. The runner
    learns it on its next heartbeat reply (its pause fields are read there)."""
    _wake_due_runners(timezone.now())


def mail_anchor_sweep_every_s() -> float:
    return float(getattr(settings, "HARNESS_MAIL_ANCHOR_SWEEP_TICK_S", 600) or 0)


def retire_mail_anchors() -> None:
    """The backstop for mail-thread anchor sessions whose last turn or work session
    closed down a path that sends no signal (apps/harness/mail_anchor.py)."""
    from . import mail_anchor  # noqa: PLC0415 — cycle: mail_anchor -> session_sync -> services

    retired = mail_anchor.sweep()
    if retired:
        logger.info("retired %d mail anchor session(s)", len(retired))


def release_held_mail() -> None:
    """Start the one turn each mail thread held for its quiet window is owed
    (apps/harness/mail_coalesce.py). Not while the fleet is held: it waits, like
    any turn would."""
    if FleetHold.is_held():
        return
    from . import mail_coalesce  # noqa: PLC0415 — cycle: mail_coalesce -> services

    mail_coalesce.release_due()


def start_mailbox_turns() -> None:
    """Start the turn each `mailbox` trigger owes the mail waiting at its address
    (apps/harness/mailbox_trigger.py). Not while the fleet is held: it waits."""
    if FleetHold.is_held():
        return
    from . import mailbox_trigger  # noqa: PLC0415 — cycle: mailbox_trigger -> services

    mailbox_trigger.start_due()


def orphan_reap_every_s() -> float:
    return float(getattr(settings, "SESSION_ORPHAN_REAP_TICK_S", 600) or 0)


def reap_orphan_sessions() -> None:
    """The managed-child reaper (apps/canopy_sessions/reaper.py::reap), judging by
    progress: a child that reported back and is clearly inert is archived; one quiet for
    `SESSION_ORPHAN_TTL` without reporting back is marked `needs_judgment`; one still working
    is left alone. Never closes on doubt. With it, the long-quiet close
    (`housekeeping.close_quiet`). Nothing while its kill switch is off
    (`housekeeping.reaper_tick`)."""
    from apps.canopy_sessions import housekeeping, reaper  # noqa: PLC0415 — canopy_sessions imports harness

    rows = housekeeping.reaper_tick()
    if rows:
        logger.info("orphan reaper: %s", reaper.counts(rows))


def tell_quiet_children() -> None:
    """A managed child whose turn ended before its reply arrived: its parent hears now
    (`child_signals.idle_tick`, the backstop for the turn-end check). Apart from the reaper,
    whose slower clock would leave the parent waiting; off with the same kill switch."""
    from apps.canopy_sessions import child_signals, housekeeping  # noqa: PLC0415 — canopy_sessions imports harness

    if housekeeping.is_on(housekeeping.REAPER):
        child_signals.idle_tick()


def settle_every_s() -> float:
    return float(getattr(settings, "SESSION_SETTLE_TICK_S", 900) or 0)


def settle_unattended_sessions() -> None:
    """The turn-end settle's backstop (apps/canopy_sessions/housekeeping.py::settle): a
    finished unattended top-level session whose last reply had not arrived when its turn
    ended. Nothing while `SESSION_SETTLE_ENABLED` is off or its kill switch is."""
    from apps.canopy_sessions import housekeeping, reaper  # noqa: PLC0415 — canopy_sessions imports harness

    rows = housekeeping.settle_tick()
    if rows:
        logger.info("settle: %s", reaper.counts(rows, keys=()))


def handoff_nudge_every_s() -> float:
    return float(getattr(settings, "SESSION_HANDOFF_NUDGE_TICK_S", 1800) or 0)


def nudge_stale_handoffs() -> None:
    """One push per handoff left untouched past `SESSION_HANDOFF_STALE`
    (apps/canopy_sessions/housekeeping.py::nudge_stale_handoffs)."""
    from apps.canopy_sessions import housekeeping  # noqa: PLC0415 — canopy_sessions imports harness

    rows = housekeeping.nudge_tick()
    if rows:
        logger.info("stale handoffs nudged: %d", len(rows))


def register() -> None:
    from apps.common import ticks

    from . import fleet_minutes, machine_samples  # noqa: PLC0415 — cycle: machine_samples -> turn_queries -> services

    ticks.register("harness.prune_machine_samples", machine_samples.prune, 3600)
    ticks.register("harness.prune_fleet_minutes", fleet_minutes.prune, 3600)
    ticks.register("harness.queue_sweeps", queue_sweeps, queue_sweeps_every_s)
    ticks.register("harness.wake_due_runners", wake_due_runners, queue_sweeps_every_s)
    ticks.register("harness.note_waiting_turns", note_waiting_turns, 60)
    ticks.register("harness.check_updated_runners", check_updated_runners, 5 * 60)
    ticks.register("harness.sensitive_turn_deadline", expire_unrun_sensitive_turns, 60)
    ticks.register("harness.retire_mail_anchors", retire_mail_anchors, mail_anchor_sweep_every_s)
    ticks.register("harness.release_held_mail", release_held_mail, 60)
    ticks.register("harness.start_mailbox_turns", start_mailbox_turns, 60)
    ticks.register("harness.tell_quiet_children", tell_quiet_children, 60)
    ticks.register("harness.reap_orphan_sessions", reap_orphan_sessions, orphan_reap_every_s)
    ticks.register("harness.settle_unattended_sessions", settle_unattended_sessions, settle_every_s)
    ticks.register("harness.nudge_stale_handoffs", nudge_stale_handoffs, handoff_nudge_every_s)

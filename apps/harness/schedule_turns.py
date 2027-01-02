"""What an `AgentSchedule` does to the turn queue.

canopy-web's own clock (`schedule_clock`) — and any laptop runner still doing
it — evaluates the cron and reports a due slot; `fire_schedule` turns it into an
ordinary Turn. Superseding a still-open occurrence, releasing one that
held the agent past its grace window, retiring slots that could not start in
time, and the review ask an unattended occurrence raises (and a later DONE one
dismisses) all live here — there is no occurrence table; the Turn IS the
occurrence.

`schedule_services.py` is the request-free CRUD over the schedule CONFIG (and its
own `run_schedule_now(user, ...)` resolves and authorizes, then calls the one
here). `enqueue_turn` and `finish_turn` stay in `services.py` and are imported
inside the functions that need them, because `services.py` imports this module.
Split out of `services.py`; import these names from here.
"""
from __future__ import annotations

import datetime as dt
import logging
import uuid

from canopy_cron import next_slots
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.agents.models import AgentTask

from . import schedule_hooks, triggers
from .models import (
    AgentSchedule,
    Turn,
)
from .routing import EXECUTING
from .session_ownership import NONE, Declared, own

logger = logging.getLogger(__name__)

# --------------------------------------------------------------------------------------
# AgentSchedule — recurring turns. schedule_clock (and any runner) calls fire_schedule;
# the server materializes a normal Turn. See models.AgentSchedule.
# --------------------------------------------------------------------------------------

def _occurrences(schedule):
    """This schedule's turns — scheduled AND manual. Occurrence-based, not
    origin-based: a "Run now" turn is an attempt at the same work, so it must
    participate in latest/supersede/release exactly as a fired slot does.

    A schedule an announcer owns may start its turn in a conversation of the
    agent (a learning target's brain run, `schedule_hooks`): a session turn names
    no agent, so the agent is matched through its conversation too."""
    mine = Q(agent_id=schedule.agent_id)
    if schedule_hooks.owns(schedule):
        mine |= Q(chat_session__agent_id=schedule.agent_id)
    if schedule.kind == AgentSchedule.MAILBOX:   # its turns are no slots (`mailbox_trigger`)
        return Turn.objects.filter(mine, origin_ref__trigger_id=schedule.id)
    return Turn.objects.filter(mine, origin_ref__schedule_id=schedule.id)


def latest_occurrence_turn(schedule) -> Turn | None:
    """The newest turn this schedule produced — scheduled or manual run-now —
    whatever its status."""
    return _occurrences(schedule).order_by("-created_at").first()


def supersede_open_turns(schedule, *, reason: str, spare_executing: bool = False) -> int:
    """Terminate this schedule's non-terminal turns as MISSED. Supersede and
    grace-release are the same operation at two timescales.

    `spare_executing`: leave a turn that is running alone, retire only the queued."""
    from .services import cancel_turn, finish_turn  # services.py imports this module

    open_turns = _occurrences(schedule).filter(
        status__in=[Turn.QUEUED] if spare_executing else list(Turn.NON_TERMINAL))
    count = 0
    for turn in open_turns:
        if turn.status in EXECUTING:
            cancel_turn(turn)      # its machine is still at it, and ending the turn here tells it nothing
        finish_turn(turn, status=Turn.MISSED, result_note=reason, allow_queued=True)
        count += 1
    return count


def _take_over(schedule, *, reason: str, spare_executing: bool = False) -> None:
    """Make way for a new run: end the earlier ones' open turns, and close the sessions it takes over or replaces
    (`canopy_sessions/schedule_takeover.py`)."""
    from apps.canopy_sessions import schedule_takeover  # noqa: PLC0415 — canopy_sessions imports harness

    earlier = [] if schedule.job else schedule_takeover.earlier_runs(_occurrences(schedule))
    supersede_open_turns(schedule, reason=reason, spare_executing=spare_executing)
    schedule_takeover.close(earlier, close_previous=schedule.close_previous)


def schedule_initiator(schedule, *, manual: bool = False):
    from . import initiator as who
    via = f"schedule:{schedule.id}" + (":manual" if manual else "")
    return who.system(via=via, accountable=schedule.created_by)


def fire_after_of(schedule) -> dt.datetime:
    """The lower bound a due-slot search starts from — the one anchor every firer
    (the server's own clock, `schedule_clock`, and a runner, via
    `ScheduleOut.fire_after`) passes to `canopy_cron.due_slot(after=...)`.

    `last_slot or created_at`: last_slot is NULL until the first fire, and an
    unbounded backward look would fire a slot that predates the schedule. A
    one-off's anchor is pinned a minute before its instant, so the derived
    cron's earlier-year matches can never be due (schedule_services.one_off_cron).

    A slot before `paused_until` is never owed, during the pause or after it; one
    on that instant is, hence the microsecond.
    """
    after = schedule.last_slot or schedule.created_at
    if schedule.paused_until:
        after = max(after, schedule.paused_until - dt.timedelta(microseconds=1))
    if schedule.run_once_at:
        after = max(after, schedule.run_once_at - dt.timedelta(minutes=1))
    return after


def paused_until(schedule, *, now: dt.datetime | None = None) -> dt.datetime | None:
    """When the schedule's pause ends, or None when it is not in one."""
    until = schedule.paused_until
    return until if until and until > (now or timezone.now()) else None


def next_runs(schedule, *, count: int = 3) -> list[dt.datetime]:
    """A repeating schedule's next slots, from the end of its pause when it is in one."""
    now = timezone.now()
    until = paused_until(schedule, now=now)
    return next_slots(schedule.cron, schedule.timezone, count=count,
                      now=until - dt.timedelta(microseconds=1) if until else now)


def _refuse_if_stopped(schedule, *, slot: dt.datetime | None = None) -> None:
    """Raise `triggers.TriggerRefused` when the trigger's creator no longer holds the
    right to it (`triggers.refusal`). Loud, never silent: the refusal is written to
    the workspace event log here, and `alerts.trigger` keeps an alert open on the
    agent until it is fixed. A refused SLOT is consumed (`last_slot`), so the clock
    and every runner stop re-reporting it each tick; the next slot is judged afresh."""
    reason = triggers.refusal(schedule)
    if reason is None:
        return
    if slot is not None and (schedule.last_slot is None or slot > schedule.last_slot):
        schedule.last_slot = schedule.excused_slot = slot
        schedule.save(update_fields=["last_slot", "excused_slot", "updated_at"])
        _record_refusal(schedule, reason, slot=slot)
    raise triggers.TriggerRefused(schedule, reason)


def _record_refusal(schedule, reason: str, *, slot=None) -> None:
    """One line in the workspace event log (admins read it). Best-effort."""
    try:
        from apps.events.services import record  # noqa: PLC0415 — events reaches the harness

        record([{
            "source": "harness.triggers", "kind": "trigger.refused", "level": "warn",
            "key": f"trigger:{schedule.pk}:refused",
            "summary": f"{schedule.agent.slug}'s trigger {schedule.name!r} did not fire: {reason}"[:500],
            "payload": {"trigger_id": schedule.pk, "slot": slot.isoformat() if slot else None},
        }], workspace=schedule.agent.workspace)
    except Exception:  # noqa: BLE001 — a log line must never fail the fire path
        logger.exception("could not record refusal of trigger %s", schedule.pk)


def _job_fields(schedule) -> dict:
    """A job schedule's turn carries the job's name and repo, and no prompt: what the
    command is, only the repo says. Blank for an ordinary schedule."""
    return {"job": schedule.job, "job_repo": schedule.job_repo} if schedule.job else {}


def _job_access(schedule) -> dict:
    """Tells the box to ask canopy for the job's login (`job_access`); it says nothing of what it opens."""
    return {"job_access": True} if schedule.job and any((schedule.job_access or {}).values()) else {}


STILL_RUNNING_NOTE = "the previous run was still going, so this one was not started"


def _job_running(schedule) -> bool:
    """A job schedule whose last run is still executing. A new slot must not retire it:
    its box would read as free, take another job, and the first's cleanup would kill the
    second (jobs share one Unix user). A new slot is recorded as missed instead, and Run now
    is refused."""
    return bool(schedule.job) and _occurrences(schedule).filter(status__in=EXECUTING).exists()


class JobStillRunning(Exception):
    """Run now on a job whose last run is still going. Nothing was queued or retired."""

    def __init__(self) -> None:
        super().__init__("This job is still running.")


def _skip_if_running(turn: Turn, was_running: bool) -> Turn:
    if was_running and turn.status == Turn.QUEUED:
        from .services import finish_turn  # noqa: PLC0415 — services.py imports this module

        finish_turn(turn, status=Turn.MISSED, result_note=STILL_RUNNING_NOTE, allow_queued=True)
        turn.refresh_from_db()
    return turn


#: Said to every scheduled run, after its own prompt. A run that could not do its work and ended like one that did
#: tells nobody: an abort ends it failed, which its schedule shows and its person hears (`stuck_message._missed_runs`).
IF_IT_CANNOT_BE_DONE = (
    "(canopy adds this to every scheduled run.) Nobody is watching this run. If it cannot do what it is for, because a "
    "login is missing or refused or something it needs is down, do not end it as if it were done: make `canopy turn "
    "abort --reason \"<what stopped it, in one line>\"` your last step. That tells the person the schedule is for and "
    "starts a repair. Finding nothing to do is a run that is done.")


#: Said after that to a run whose schedule reports to the chat it was set up in (`canopy_sessions/schedule_results.py`).
REPORT_TO_CHAT = (
    "(canopy adds this too.) This schedule reports to the chat it was set up in. When you have the result, post it there "
    "with canopy's `post_schedule_result`: once, whole and in plain words, since a run posts one. It starts nothing there, "
    "and you cannot read that chat. If it is refused, say so and give the result in your closing message.")


#: Said to a run whose session closes itself. Its `finished` is what closes it, and only a session set to close takes
#: one (`access.own_handback_session`), so a run is told rather than left to find out.
CLOSES_ITSELF = (
    "(canopy adds this too.) This run's session closes itself once you say it is finished. As your last step, call "
    "canopy's `set_handback` with your turn's id: `finished` when the work is done and you need nothing from anybody, "
    "`asks` when a person must answer or approve something first, a draft included. It stays open until you say so.")


def _closing(schedule):
    """What the run's session is born with (`close_policy.Setting`); None for a job, which opens no session."""
    from apps.canopy_sessions import close_policy  # noqa: PLC0415 — canopy_sessions imports harness

    return None if schedule.job else close_policy.Setting(schedule.close_when_finished)


def _prompt(schedule) -> str:
    """What a run is told: nothing for a job. The schedule's own prompt stays first, alone on its lines: a slash
    command is read from the first one."""
    if schedule.job:
        return ""
    said = [schedule.prompt, IF_IT_CANNOT_BE_DONE, *([REPORT_TO_CHAT] if schedule.report_to_chat else []),
            *([CLOSES_ITSELF] if schedule.close_when_finished else [])]
    return "\n\n".join(said)


def _turn_routing(schedule) -> str:
    """A job's turn goes only to a cloud box that can run it, whatever the row says."""
    return Turn.CLOUD_ONLY if schedule.job else schedule.routing


class OneOffSlotMismatch(Exception):
    """A runner reported a slot for a one-off schedule other than its one instant."""


class SchedulePaused(Exception):
    """A runner reported a slot from before the schedule's `paused_until`."""


def _consume_idle_slot(schedule, slot: dt.datetime, why: str) -> None:
    """`slot` needs no turn (`schedule_hooks.nothing_to_do`): use it up, and record the result a turn would have
    given. One row per schedule, counting its idle slots."""
    from apps.events import services as events  # noqa: PLC0415 — as sole_holdings

    if schedule.last_slot is not None and slot <= schedule.last_slot:
        return
    schedule.last_slot = schedule.excused_slot = slot
    schedule.save(update_fields=["last_slot", "excused_slot", "updated_at"])
    events.record([{"source": "harness.schedule", "kind": "schedule.nothing_to_do",
                    "summary": f"{schedule.name} did not start a turn: {why}",
                    "key": f"schedule:{schedule.pk}:nothing-to-do",
                    "payload": {"schedule": schedule.pk, "agent": schedule.agent.slug, "slot": slot.isoformat(),
                                "why": why}}], workspace=schedule.agent.workspace)


def fire_schedule(schedule, slot: dt.datetime) -> tuple[Turn | None, bool]:
    """Materialize `slot` as a queued Turn. Supersedes any still-open occurrence
    of the same schedule first — you only ever owe the newest.

    Safe to call concurrently from the server clock and any runner: the
    slot-derived idempotency_key collapses the race inside enqueue_turn.

    A ONE-OFF (run_once_at set) fires only its own instant and then disables
    itself in the same transaction, so it drops out of every runner's sync. Its
    stored cron repeats yearly; this guard is what makes that repetition inert
    even for a runner whose clock or anchor is wrong.

    A PROJECT CHECK-IN's schedule (apps/huddles) does not enqueue a turn here: it
    makes the run and returns (None, created). With a channel it announces the
    run there, and the turn comes later, once the lead confirms and the channel
    has been read; without one the check-in queues the turn itself.

    A slot an app knows has nothing to do (`schedule_hooks.nothing_to_do`: a coaching pass with nobody enrolled) is
    consumed and recorded, and returns (None, False). Run now always starts a turn.

    A `finish_first` schedule whose last run is still executing, or still at work in its
    session (`other_runs.still_at_work`: carried on, being moved, waiting to be woken),
    starts nothing: the slot is consumed and that run returned (a run past `grace_minutes` is released
    as any other is, `release_stale_occurrence_turns`, so none holds it forever).
    """
    from .sent_to_fix import of_schedule  # noqa: PLC0415 — cycle: sent_to_fix -> turn_asker -> services -> this
    from .services import enqueue_turn  # services.py imports this module

    if schedule.paused_until and slot < schedule.paused_until:
        # The clock never gets here (`fire_after_of`); a runner's copy of the schedule can be old.
        raise SchedulePaused(f"schedule {schedule.id} is paused until {schedule.paused_until.isoformat()}")
    _refuse_if_stopped(schedule, slot=slot)
    if schedule.run_once_at and slot != schedule.run_once_at:
        raise OneOffSlotMismatch(
            f"schedule {schedule.id} is a one-off for {schedule.run_once_at.isoformat()}, "
            f"not {slot.isoformat()}"
        )
    if schedule_hooks.owns(schedule):
        _run, created = schedule_hooks.announce(schedule, slot)
        return None, created
    if not schedule.run_once_at and (why := schedule_hooks.nothing_to_do(schedule)):
        _consume_idle_slot(schedule, slot, why)
        return None, False
    if schedule.finish_first and not schedule.run_once_at:
        busy = _occurrences(schedule).filter(status__in=EXECUTING).order_by("-created_at").first()
        if busy is None:
            from .other_runs import still_at_work  # noqa: PLC0415 — cycle: other_runs -> same_work -> services -> this

            busy = still_at_work(schedule, timezone.now())
        if busy is not None:
            if schedule.last_slot is None or slot > schedule.last_slot:
                schedule.last_slot = slot
                schedule.save(update_fields=["last_slot", "updated_at"])
            return busy, False
    key = f"sched:{schedule.id}:{slot.isoformat()}"
    with transaction.atomic():
        running = _job_running(schedule)
        if not Turn.keyed(key, Turn.scope_for(agent=schedule.agent)).exists():
            _take_over(schedule, reason=f"superseded by slot {slot.isoformat()}", spare_executing=running)
        turn, created = enqueue_turn(
            agent=schedule.agent,
            origin=Turn.ORIGIN_CANOPY_SCHEDULER,
            idempotency_key=key,
            prompt=_prompt(schedule),
            # `schedule_name` is carried for the emdash session NAME. Without it the
            # runner names a cron turn after the prompt's slash command, so every
            # schedule an agent has reads `c-turn-<disc>` in the sidebar; with it
            # they read `c-weekly-manager-report`, which is what the human called it.
            origin_ref={"schedule_id": schedule.id, "slot": slot.isoformat(),
                        "schedule_name": schedule.name, **_job_access(schedule)},
            routing=_turn_routing(schedule),
            **_job_fields(schedule),
            requested_cli=schedule.cli,
            # canopy fired it; the schedule's creator is the person accountable
            # for it (spec D3), recorded so a later phase can bound the turn.
            initiator=schedule_initiator(schedule),
            ownership=own(schedule.agent),
            closing=_closing(schedule),
            # The one finding it checks. Not on Run now: somebody pressed that.
            fixes=of_schedule(schedule),
        )
        if created:
            turn = _skip_if_running(turn, running)
        if created and (schedule.last_slot is None or slot > schedule.last_slot):
            schedule.last_slot = slot
            update = ["last_slot", "updated_at"]
            if schedule.run_once_at:
                schedule.enabled = False
                update.append("enabled")
            schedule.save(update_fields=update)
    return turn, created


def job_press_key(schedule, by_job: Turn) -> str:
    return f"sched:{schedule.id}:job:{by_job.pk}"


def run_schedule_now(schedule, clicked_by=None, *, ownership: Declared = NONE, by_job: Turn | None = None
                     ) -> Turn | None:
    """Manual off-cycle trigger. Supersedes any still-open occurrence first,
    exactly as fire_schedule does — you only ever owe the newest, however it was
    launched. Run now is the designed remediation for an unfinished slot, so it
    must retire the slot it remediates; otherwise finishing the manual turn
    clears the nag (it is the newest occurrence) while the slot turn sits queued
    and still owed, and the work runs a second time when it is claimed later.

    origin=canopy_scheduler with origin_ref["manual"]=True and a uuid-suffixed
    key, so an ad-hoc run never collides with a real slot, and last_slot is
    untouched — the CADENCE is unaffected (the next real slot still fires on
    time). The manual flag lives in origin_ref rather than in origin because WHO
    fired it is not a different SOURCE: both route as scheduler work, which is
    the point of naming the source.

    `by_job` is the plain job's turn that pressed it (`job_access`): its key makes that one
    press per run of the job.

    `ownership` is what an agent that pressed it declared; unsaid, the occurrence is the
    schedule's agent's own work, as when the clock fires it.

    A project check-in's schedule announces now instead (returns None) —
    pressing Run now never reads the channel; the lead's Confirm does.

    A job whose last run is still going is refused (`JobStillRunning`): it can't be
    retired (`_job_running`), and a press of the button is not a slot to record as missed.
    """
    from .services import enqueue_turn  # services.py imports this module

    _refuse_if_stopped(schedule)
    if schedule_hooks.owns(schedule):
        schedule_hooks.announce(schedule, timezone.now(), manual=True)
        return None

    with transaction.atomic():
        if _job_running(schedule):
            raise JobStillRunning()
        _take_over(schedule, reason="superseded by a manual run")
        turn, _created = enqueue_turn(
            agent=schedule.agent,
            origin=Turn.ORIGIN_CANOPY_SCHEDULER,
            idempotency_key=(job_press_key(schedule, by_job) if by_job is not None
                             else f"sched:{schedule.id}:manual:{uuid.uuid4()}"),
            prompt=_prompt(schedule),
            origin_ref={"schedule_id": schedule.id, "manual": True,
                        "schedule_name": schedule.name, **_job_access(schedule)},
            routing=_turn_routing(schedule),
            **_job_fields(schedule),
            requested_cli=schedule.cli,
            initiator=schedule_initiator(schedule, manual=True),
            ownership=ownership or own(schedule.agent),
            closing=_closing(schedule),
            # The schedule's creator is who it is FOR; this is who pressed the
            # button, which is the reason it ran now.
            provenance_extra={"clicked_by": (f"job {by_job.job}" if by_job is not None
                                             else getattr(clicked_by, "email", "") or "")},
        )
    return turn


def release_stale_occurrence_turns(schedule, *, now: dt.datetime | None = None) -> int:
    """Release this schedule's turns that have HELD the agent past grace_minutes.

    This is what keeps a forgotten session from wedging the agent: an executing
    turn occupies a runner, and the runner's heartbeat keeps
    renewing its lease for as long as the emdash session is open, so the ordinary
    lease sweep never rescues it.

    Scoped to EXECUTING (not NON_TERMINAL) and anchored on claimed_at (not
    created_at) because both are statements about *holding*, which is what
    grace_minutes bounds:
      - a QUEUED turn holds nothing (the index does not cover it), so releasing
        it could not unwedge anything. Retiring a stale queued occurrence is
        supersede_open_turns' job (a newer slot) or skip_late_scheduled_turns'
        (a slot too late to be worth running).
      - created_at measures *owed* time, so a turn queued longer than grace would
        be born past-grace and get aborted on its first sweep after being claimed
        — killing live human work in the function meant to protect it.
    claimed_at is non-null for every EXECUTING turn: claim_next_turn writes it,
    and claiming is the only route into those states.
    """
    from .services import finish_turn  # services.py imports this module

    now = now or timezone.now()
    cutoff = now - dt.timedelta(minutes=schedule.grace_minutes)
    stale = _occurrences(schedule).filter(status__in=EXECUTING, claimed_at__lt=cutoff)
    count = 0
    for turn in stale:
        finish_turn(
            turn, status=Turn.MISSED,
            result_note=f"released after {schedule.grace_minutes}m unattended",
        )
        _raise_schedule_nag(schedule, turn)
        count += 1
    return count


#: How late past its slot a scheduled turn may still be claimed. Past it, the slot
#: is skipped as MISSED rather than run, unless its schedule is `always_run`.
LATE_SLOT_WINDOW_MINUTES = 30

#: Why a job's slot was skipped as late: its review says it, and its row (`missed_reason`).
JOB_NOT_TAKEN_NOTE = "No cloud machine that can run jobs took it in time."


def skip_late_scheduled_turns(*, now: dt.datetime | None = None) -> int:
    """Retire QUEUED slot turns that could not start within LATE_SLOT_WINDOW_MINUTES
    of their slot. Runs lazily on the claim tick, like the grace release.

    WHY. No-backfill already collapses a long outage to one slot per schedule, but
    it still fires that one however stale it is: a laptop reopened at
    19:21Z would fire all five schedules at once, for slots from 14:00Z to 18:00Z. A
    morning briefing or a chief-of-staff sweep five hours late is noise, not work
    owed. The next slot fires on time as usual.

    Anchored on the SLOT, not created_at, so it covers both ways of being late:
    fired late (runner offline) and fired on time but queued behind a busy agent.
    Manual "Run now" turns carry no slot and are never touched; `always_run`
    schedules opt out. MISSED with no nag: skipping is the designed outcome, not
    an unattended turn that needs a human.

    A JOB is the exception, because a person chose it to run unattended and its slot
    not running says something is wrong: nothing that can run jobs took it. It raises
    the review any missed job does, saying so (`JOB_NOT_TAKEN_NOTE`).
    """
    from .services import finish_turn  # services.py imports this module

    now = now or timezone.now()
    cutoff = now - dt.timedelta(minutes=LATE_SLOT_WINDOW_MINUTES)
    # Manual is filtered in Python, not with .exclude(origin_ref__manual=True): a
    # slot turn has no "manual" key, the negated JSON lookup evaluates to NULL for
    # it, and SQL would silently exclude every row this function exists to find.
    queued = [
        t for t in Turn.objects.filter(
            status=Turn.QUEUED, origin=Turn.ORIGIN_CANOPY_SCHEDULER
        ).only("id", "origin_ref", "status", "job")
        # A check-in run's turn is queued when the lead confirms, hours after
        # its slot by design — the slot dates the announcement, not the turn.
        if not t.origin_ref.get("manual") and t.origin_ref.get("kind") not in ("checkin_run", "huddle_group_run")
    ]
    if not queued:
        return 0
    # A one-off is exempt like always_run: skipping it would not defer it to "the
    # next slot" — there is none — it would silently drop the only occurrence.
    always = set(
        AgentSchedule.objects.filter(
            Q(always_run=True) | Q(run_once_at__isnull=False),
            id__in={t.origin_ref.get("schedule_id") for t in queued},
        ).values_list("id", flat=True)
    )
    count = 0
    for turn in queued:
        if turn.origin_ref.get("schedule_id") in always:
            continue
        try:
            slot = dt.datetime.fromisoformat(turn.origin_ref.get("slot", ""))
        except (TypeError, ValueError):
            continue
        if slot.tzinfo is None:
            slot = slot.replace(tzinfo=dt.UTC)
        if slot >= cutoff:
            continue
        late = int((now - slot).total_seconds() // 60)
        if turn.job:
            finish_turn(turn, status=Turn.MISSED, allow_queued=True, result_note=JOB_NOT_TAKEN_NOTE)
            job_ended_badly(turn)
            count += 1
            continue
        finish_turn(
            turn, status=Turn.MISSED, allow_queued=True,
            result_note=f"skipped: not started within {LATE_SLOT_WINDOW_MINUTES}m of "
            f"its slot ({late}m late); the next slot fires on schedule",
        )
        count += 1
    return count


def release_stale_occurrence_turns_all(*, now: dt.datetime | None = None) -> int:
    """Fleet-wide release, run lazily on the claim tick (see claim_next_turn).

    Release belongs here, not on the fire tick: fire already supersedes
    everything release would touch, and a weekly schedule's fire tick is 10,080
    minutes apart — it could never honour a 120-minute grace between
    occurrences. On claim, a release unblocks the very same claim.

    The scan is a handful of rows: the executing-turn index caps this at ~one
    turn per agent.
    """
    now = now or timezone.now()
    schedule_ids = {
        turn.origin_ref.get("schedule_id")
        for turn in Turn.objects.filter(status__in=EXECUTING).only("origin_ref")
    }
    schedule_ids.discard(None)
    if not schedule_ids:
        return 0
    return sum(
        release_stale_occurrence_turns(schedule, now=now)
        for schedule in AgentSchedule.objects.filter(id__in=schedule_ids)
    )


# ---------------------------------------------------------------------------
# Schedule nags — an unattended occurrence becomes a real task ask (not a projection)
# ---------------------------------------------------------------------------


def _raise_schedule_nag(schedule, turn: Turn) -> None:
    """A grace-released (unattended) scheduled occurrence becomes a review task.

    Approving it re-runs the schedule's prompt as a fresh turn (its `on_approve`)
    — the generic task action replaces the old bespoke "Run now" nag button;
    declining retires it. Idempotent per released turn: a re-raise of the same
    occurrence collapses on the idempotency key, and a later abandonment gets its
    own row (keyed by the new turn), so a declined nag can legitimately return.

    Honours the schedule's `notify` channel list — the "inbox" channel is what
    materializes this task; a schedule that opts out raises nothing.
    """
    if "inbox" not in (schedule.notify or []):
        return
    if schedule.job:
        _raise_job_nag(schedule, turn)
        return
    from apps.agents import services as agent_services

    again = {"prompt": schedule.prompt, "origin_ref": {"schedule_id": schedule.id, "manual": True,
                                                       "schedule_name": schedule.name}}
    if (turn.origin_ref or {}).get("kind") in ("checkin_run", "huddle_group_run"):
        # Re-run the same check-in run from its stored material — never a new read.
        again = {"prompt": turn.prompt, "origin_ref": {**turn.origin_ref, "manual": True}}
    agent_services.create_tasks(schedule.agent, [{
        "ask_kind": "review",
        "title": f"Scheduled turn unattended: {schedule.name}",
        "ask_body": (
            f"“{schedule.name}” fired but was left unattended past "
            f"{schedule.grace_minutes}m. Approve to run it now, or decline."
        ),
        "origin": Turn.ORIGIN_CANOPY_SCHEDULER,
        "origin_ref": {
            "schedule_id": schedule.id, "turn_id": str(turn.id), "kind": "schedule_nag",
        },
        "on_approve": [{
            "prompt": again["prompt"],
            "origin": Turn.ORIGIN_CANOPY_SCHEDULER,
            "origin_ref": again["origin_ref"],
            "routing": schedule.routing,
        }],
        "idempotency_key": f"sched-nag:{schedule.id}:{turn.id}",
    }])


_JOB_ENDINGS = {
    Turn.FAILED: "failed",
    Turn.LOST: "was lost (the machine running it went away)",
    Turn.MISSED: "was released as missed",
}


def _raise_job_nag(schedule, turn: Turn) -> None:
    """A job that did not finish well becomes a review task: what happened, the last
    lines it printed, and where to run it again. NO `on_approve`: approving a nag
    re-runs a schedule as an ordinary turn with its prompt, which for a job would be an
    empty prompt handed to a model. "Run now" on the schedule is how a job runs again;
    a later DONE occurrence closes the nag like any other (`resolve_schedule_nags`).

    One open review per schedule: through an outage every slot ends the same way, and what
    the person has to do about the second is what they already have to do about the first.
    One they closed may be raised again by the next bad ending."""
    from apps.agents import services as agent_services  # noqa: PLC0415 — agents.services reaches harness

    if AgentTask.objects.filter(ask_closed_at__isnull=True, origin_ref__schedule_id=schedule.id,
                                origin_ref__kind="schedule_nag").exclude(ask_kind="").exists():
        return
    ended = _JOB_ENDINGS.get(turn.status, turn.status)
    lines = [ln for ln in (turn.result_note or "").strip().splitlines() if ln.strip()][-8:]
    tail = "\n".join(lines)[-800:]
    body = (f"The job “{schedule.job}” from {schedule.job_repo}, run by “{schedule.name}”, "
            f"{ended}.")
    if tail and turn.status == Turn.FAILED:
        body += f"\n\nThe last lines it printed:\n{tail}"
    elif tail:
        # A lost or missed job's note is canopy's own sentence: nothing the job printed.
        body += f"\n\n{tail}"
    body += ("\n\nOpen the schedule and press Run now to try it again once it is fixed; "
             "a later successful run closes this.")
    agent_services.create_tasks(schedule.agent, [{
        "ask_kind": "review",
        "title": f"Scheduled job {ended.split(' (')[0]}: {schedule.name}",
        "ask_body": body,
        "origin": Turn.ORIGIN_CANOPY_SCHEDULER,
        "origin_ref": {"schedule_id": schedule.id, "turn_id": str(turn.id),
                       "kind": "schedule_nag", "job": schedule.job},
        "idempotency_key": f"sched-nag:{schedule.id}:{turn.id}",
    }])


def job_ended_badly(turn: Turn) -> None:
    """Called when a job turn ends FAILED or LOST, or its slot is skipped as late (a grace
    release calls the nag itself): tell the people who own the schedule. Never raises into a
    close."""
    sid = (turn.origin_ref or {}).get("schedule_id")
    schedule = AgentSchedule.objects.filter(pk=sid).select_related("agent").first() if sid else None
    if schedule is None or not schedule.job:
        return
    try:
        if "inbox" in (schedule.notify or []):
            _raise_job_nag(schedule, turn)
    except Exception:  # noqa: BLE001 — a nag is never worth a failed close
        logger.exception("could not raise the nag for job turn %s", turn.pk)


def resolve_schedule_nags(schedule_id: int) -> int:
    """Decline every open nag for a schedule — a later occurrence finished, so the
    owed attention is discharged. Called from finish_turn on a DONE occurrence."""
    from apps.agents import services as agent_services

    count = 0
    open_nags = (
        AgentTask.objects.filter(ask_closed_at__isnull=True, origin_ref__schedule_id=schedule_id)
        .exclude(ask_kind="")
    )
    for task in open_nags:
        # The read above is unlocked: a person may approve/decline the nag before
        # act() takes its lock. That is a closed nag, not an error — and this runs
        # inside finish_turn for an unrelated turn, which must not fail over it.
        try:
            agent_services.act(task, action="decline", by="system:schedule",
                               actor_workspace_ids=set())
        except agent_services.ClosedAskError:
            continue
        count += 1
    return count

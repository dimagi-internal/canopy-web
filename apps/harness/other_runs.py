"""The other runs of one schedule, told to each of its runs (`situational_tools` in the caller envelope).

A run that was stopped (a machine move, say) keeps its open session, and the schedule's next run may take over what it
left. Started again after that, both would push to the same branches. So:

* a run that **starts** is told of the earlier ones left unfinished, whose session is not closed: one that is working,
  or one that stopped part way or that canopy stopped and closed for the new run (`schedule_takeover`), until a later run that started after the stop has ended well. One that ended well is never
  told: it is open mostly because it waits for a person. A later turn in the run is told only of one working again;
* any turn in the session of an **earlier** run, in a fork of it or in a child of the same agent it manages, is told of
  the later ones that started, closed ones too: they may have finished its work. Once that run has ended well, only of
  one that is working or stopped part way.

`same_work` cannot see this: a schedule's prompt names no pull request. It reads turns alone (`schedule_of`), so a
deleted schedule's runs count still, and a slot no runner took does not. A run an app starts (`schedule_hooks.owns`) and
a job, which has no session, are left out. Only runs that the agent's own login, which is handed the name, and everybody
in `same_work.readers_of` may read, turn and session both, are told; an agent with no login is told of none.
"""
from __future__ import annotations

import datetime as dt

from django.db.models import F, OuterRef, Q, Subquery
from django.db.models.functions import Coalesce

from apps.workspaces import links

from . import initiator as who
from . import same_work, sensitivity, turn_access
from .models import Turn

#: The other runs looked through, newest first, and how much of a line the canopy plugin prints.
LOOKED_AT, SHOWN = 50, 240


def _vias(pk: int) -> tuple[str, str]:
    """How `schedule_turns.schedule_initiator` marks a run: fired, or started by hand."""
    return f"schedule:{pk}", f"schedule:{pk}:manual"


def schedule_of(turn: Turn) -> int | None:
    """The id of the schedule canopy started `turn` for (`schedule_turns`), or None. Both marks must agree: a repeat of a
    run, or a turn that carries one on, holds only one of them, and a client's own `origin_ref` never the other."""
    pk = turn.origin_ref.get("schedule_id") if isinstance(turn.origin_ref, dict) else None
    if (turn.origin != Turn.ORIGIN_CANOPY_SCHEDULER or turn.initiator_kind != who.SYSTEM or turn.job
            or not isinstance(pk, int) or turn.initiator_via not in _vias(pk)):
        return None
    return pk


def _run_of(turn: Turn) -> Turn | None:
    """The scheduled run whose session `turn` is in: itself, or the one that started the session, or the one of the same
    agent that the session is a fork or a managed child of (another agent may not read it, whoever asked). One indexed
    lookup; a child's own run is newer than its parent's. With how the last turn there before `turn` ended."""
    from apps.canopy_sessions import lineage, ownership  # noqa: PLC0415 — harness ↛ canopy_sessions at import

    if schedule_of(turn) is not None:
        return turn
    born = turn.home_session or turn       # a child's first turn has no session yet
    from_parent = born.ownership == ownership.MANAGED or getattr(born, "relation", "") == lineage.FORK
    sessions = [pk for pk in (turn.home_session_id, born.parent_session_id if from_parent else None) if pk]
    if not sessions:
        return None
    return (_with_last_turn(Turn.objects, besides=turn.pk)
            .filter(canopy_session_id__in=sessions, agent__isnull=False, agent=turn.acting_agent,
                    initiator_kind=who.SYSTEM, initiator_via__startswith="schedule:",
                    origin_ref__schedule_id__isnull=False).order_by("-created_at").first())


def still_at_work(schedule, now) -> Turn | None:
    """The run of a `finish_first` schedule whose first turn is over and whose session canopy still has at work: a turn
    that carries it on after a cut is open there, it is being moved to another machine, or it ended its turn to be woken
    (a pull request, a deploy, a time). Such a turn names no schedule, so the occurrences do not show it. Not a run a
    person talks in, nor a parked one (a `quiet` move), and none older than `grace_minutes`, so none holds the schedule."""
    from apps.canopy_sessions import staleness  # noqa: PLC0415 — harness ↛ canopy_sessions at import
    from apps.canopy_sessions.models import PullRequestWatch, SessionHandoff  # noqa: PLC0415 — as above

    runs = (Turn.objects.filter(agent_id=schedule.agent_id, origin=Turn.ORIGIN_CANOPY_SCHEDULER,
                                origin_ref__schedule_id=schedule.pk, initiator_via__in=_vias(schedule.pk),
                                created_at__gte=now - dt.timedelta(minutes=schedule.grace_minutes),
                                canopy_session__status="active")
            .select_related("canopy_session__runner_binding").order_by("-created_at")[:LOOKED_AT])
    for run in runs:
        session = run.canopy_session
        if (staleness.driving_turns_of(session).filter(status__in=Turn.NON_TERMINAL, initiator_kind=who.SYSTEM).exists()
                or SessionHandoff.objects.filter(session=session, settled_at__isnull=True, quiet=False).exists()
                or PullRequestWatch.objects.filter(session=session, ended_at__isnull=True).exists()):
            return run
    return None


def lines_for(turn: Turn, reader=None) -> list[str]:
    """What `turn`'s agent is told of the other runs of its schedule, a line each way; [] for nearly every turn."""
    login = turn.acting_agent.user if turn.acting_agent is not None else None
    if turn.job or login is None or not (readers := same_work.readers_of(turn, reader)):
        return []
    run = _run_of(turn)
    pk = schedule_of(run) if run is not None else None
    if pk is None:
        return []
    later = Q(created_at__gt=run.created_at) & (Q(claimed_at__isnull=False) | Q(canopy_session__isnull=False))
    earlier = Q(created_at__lt=run.created_at, canopy_session__isnull=False)
    if run.pk != turn.pk:
        earlier &= Q(canopy_session__status="active")
    others = (_with_last_turn(Turn.objects)
              .filter(later | earlier, agent_id=run.agent_id, origin=Turn.ORIGIN_CANOPY_SCHEDULER,
                      initiator_kind=who.SYSTEM, initiator_via__in=_vias(pk), origin_ref__schedule_id=pk)
              .exclude(pk=run.pk).select_related("agent", "canopy_session__runner_binding__runner", "claimed_by",
                                                 "raised_from_task__project").order_by("-created_at")[:LOOKED_AT])
    others = [o for o in _readable(others, {login, *readers}) if o.canopy_session_id is None
              or o.canopy_session_id not in (turn.home_session_id, run.canopy_session_id)]
    if not others:
        return []
    from apps.canopy_sessions import session_state  # noqa: PLC0415 — as `_readable`

    session_state.prime_working_runners(session_state.prime_state([o.canopy_session for o in others if o.canopy_session]))
    taken = _taken_over(others)
    runs = [(o, _working(o) and o.canopy_session_id not in taken) for o in others]
    well = max((o.created_at for o, working in runs if not working and _ended_well(o)), default=None)
    unfinished = [(o, working) for o, working in runs if working or (
        o.canopy_session_id in taken or not _ended_well(o)) and (
        well is None or (taken.get(o.canopy_session_id) or _stopped_at(o)) > well)]
    # Its engine's word is no help here: it may be of `turn` itself.
    run_ended_well = run.pk != turn.pk and run.last_status == Turn.DONE
    after = [x for x in (unfinished if run_ended_well else runs) if x[0].created_at > run.created_at]
    before = [(o, working) for o, working in unfinished if o.created_at < run.created_at
              and (o.canopy_session.status == "active" or o.canopy_session_id in taken) and (working or run.pk == turn.pk)]
    out = []
    if after:
        last, working = next((x for x in after if x[1]), after[0])
        out.append(_line(last, len(after), "you go on: a later run of this schedule began after this one and is "
                         f"{'' if working else 'not '}running now: ",
                         ". Check what it took over before you do anything"))
    if before:
        last, working = next((x for x in before if x[1]), before[0])
        state = ("is running now" if working else "was stopped and closed for you to take over"
                 if last.canopy_session_id in taken else "stopped part way")
        out.append(_line(last, len(before), f"you start: an earlier run of this schedule {state}: ",
                         ". See what it left unfinished, and settle who does it before you push"))
    return out


def _taken_over(runs) -> dict:
    """{session: when} of those a later run took over and that are closed since."""
    from apps.canopy_sessions import ownership  # noqa: PLC0415 — as `_readable`
    from apps.canopy_sessions.models import SessionOwnershipEvent  # noqa: PLC0415 — as `_readable`

    closed = [o.canopy_session_id for o in runs if o.canopy_session and o.canopy_session.status != "active"]
    return dict(SessionOwnershipEvent.objects.filter(session__in=closed, system=ownership.SYS_TAKEOVER)
                .order_by("at").values_list("session_id", "at")) if closed else {}


def _readable(runs, readers) -> list[Turn]:
    from apps.canopy_sessions import access  # noqa: PLC0415 — harness ↛ canopy_sessions at import

    runs = list(runs)
    for user in readers:
        memo: dict = {}
        sessions = access.readable_ids(user, [r.canopy_session_id for r in runs if r.canopy_session_id])
        runs = [r for r in runs if (r.canopy_session_id is None or r.canopy_session_id in sessions)
                and turn_access.can_read_turn_content(user, r, memo)]
    return [r for r in runs if not sensitivity.is_sensitive(r.canopy_session)]


def _working(run: Turn) -> bool:
    """Is a turn open in the run's session, or its engine at work? Of a session `lines_for` primed."""
    from apps.canopy_sessions import session_state  # noqa: PLC0415 — as `_readable`

    if run.canopy_session is None:
        return run.status in Turn.NON_TERMINAL
    return session_state.turn_open(run.canopy_session) or session_state.is_running(run.canopy_session)


def _with_last_turn(turns, besides=None):
    """Each run with how the last turn in its session ended, and when. Not a turn no machine took, nor a message put into
    a running one (as `runner_leave` and `cap_pause` read it); a run with no session yet is its own last turn."""
    from apps.canopy_sessions import staleness  # noqa: PLC0415 — as `_readable`

    newest = Turn.objects.filter(
        staleness.driving_q(OuterRef("canopy_session"), OuterRef("canopy_session__agent"),
                            OuterRef("canopy_session__runner_binding__session_key")),
        claimed_at__isnull=False, rides_turn__isnull=True).exclude(pk=besides).order_by("-created_at")
    return turns.annotate(
        last_status=Coalesce(Subquery(newest.values("status")[:1]), F("status")),
        last_at=Coalesce(Subquery(newest.values(at=Coalesce("finished_at", "created_at"))[:1]), F("created_at")))


def _stopped_at(run: Turn):
    """When `run`, which did not end well, stopped: a laptop's, whose turn was done long before, as it was last seen."""
    binding = getattr(run.canopy_session, "runner_binding", None)
    return (binding.live_seen_at if run.last_status == Turn.DONE else None) or run.last_at


def _ended_well(run: Turn) -> bool:
    """Did the last turn in the session of `run`, which is not working, end by itself? A laptop's turn is done once its
    session exists, so there the engine's last word counts too: still "working" on a box gone quiet is a run cut off."""
    from apps.canopy_sessions import transcript_read  # noqa: PLC0415 — as `_readable`

    binding = getattr(run.canopy_session, "runner_binding", None)
    return run.last_status == Turn.DONE and (
        binding is None or binding.agent_status not in transcript_read.WORKING_STATUSES)


def _line(run: Turn, count: int, before: str, after: str) -> str:
    after = (f" and {count - 1} more" if count > 1 else "") + after
    session = run.canopy_session
    if session is None:
        return f"{before}turn {run.pk}{after}"
    url = links.scoped_url_or_none(session.workspace_id, f"/sessions/{session.pk}")
    if url and len(before) + len(url) + len(after) <= SHOWN:
        return f"{before}{url}{after}"
    return f"{before}session {session.pk}{after}"

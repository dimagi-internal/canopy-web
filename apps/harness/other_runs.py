"""The other runs of one schedule, told to each of its runs (`situational_tools` in the caller envelope).

A run that was stopped (a machine move, say) keeps its open session, and the schedule's next run may take over what it
left. Started again after that, both would push to the same branches. So:

* a run that **starts** is told of the earlier ones left unfinished, whose session is not closed: one that is working,
  or one that stopped part way, until a later run that started after the stop has ended well. One that ended well is never
  told: it is open mostly because it waits for a person. A later turn in the run is told only of one working again;
* any turn in the session of an **earlier** run, in a fork of it or in a child of the same agent it manages, is told of
  the later ones that started, closed ones too: they may have finished its work.

`same_work` cannot see this: a schedule's prompt names no pull request. It reads turns alone (`schedule_of`), so a
deleted schedule's runs count still, and a slot no runner took does not. A run an app starts (`schedule_hooks.owns`) and
a job, which has no session, are left out. Only runs that everybody in `same_work.readers_of` may read, turn and session
both, are told.
"""
from __future__ import annotations

from django.db.models import OuterRef, Q, Subquery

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
    lookup; a child's own run is newer than its parent's."""
    from apps.canopy_sessions import lineage, ownership  # noqa: PLC0415 — harness ↛ canopy_sessions at import

    if schedule_of(turn) is not None:
        return turn
    born = turn.home_session or turn       # a child's first turn has no session yet
    from_parent = born.ownership == ownership.MANAGED or getattr(born, "relation", "") == lineage.FORK
    sessions = [pk for pk in (turn.home_session_id, born.parent_session_id if from_parent else None) if pk]
    if not sessions:
        return None
    return (Turn.objects.filter(canopy_session_id__in=sessions, agent__isnull=False, agent=turn.acting_agent,
                                initiator_kind=who.SYSTEM, initiator_via__startswith="schedule:",
                                origin_ref__schedule_id__isnull=False).order_by("-created_at").first())


def lines_for(turn: Turn, reader=None) -> list[str]:
    """What `turn`'s agent is told of the other runs of its schedule, a line each way; [] for nearly every turn."""
    if turn.job or not (readers := same_work.readers_of(turn, reader)):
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
    others = [o for o in _readable(others, readers) if o.canopy_session_id is None
              or o.canopy_session_id not in (turn.home_session_id, run.canopy_session_id)]
    if not others:
        return []
    from apps.canopy_sessions import session_state  # noqa: PLC0415 — as `_readable`

    session_state.prime_working_runners(session_state.prime_state([o.canopy_session for o in others if o.canopy_session]))
    after = [(o, _working(o)) for o in others if o.created_at > run.created_at]
    earlier_runs = [(o, _working(o)) for o in others if o.created_at < run.created_at]
    well = max((o.created_at for o, working in earlier_runs if not working and _ended_well(o)), default=None)
    before = [(o, working) for o, working in earlier_runs if o.canopy_session.status == "active" and (
        working or run.pk == turn.pk and not _ended_well(o) and (well is None or o.last_at > well))]
    out = []
    if after:
        last, working = next((x for x in after if x[1]), after[0])
        out.append(_line(last, len(after), "you go on: a later run of this schedule began after this one and is "
                         f"{'' if working else 'not '}running now: ",
                         ". Check what it took over before you do anything"))
    if before:
        last, working = next((x for x in before if x[1]), before[0])
        state = "is running now" if working else "stopped part way"
        out.append(_line(last, len(before), f"you start: an earlier run of this schedule {state}: ",
                         ". See what it left unfinished, and settle who does it before you push"))
    return out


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


def _with_last_turn(turns):
    """Each run with how the last turn in its session ended, and when that turn was made."""
    from apps.canopy_sessions import staleness  # noqa: PLC0415 — as `_readable`

    newest = Turn.objects.filter(staleness.driving_q(
        OuterRef("canopy_session"), OuterRef("canopy_session__agent"),
        OuterRef("canopy_session__runner_binding__session_key"))).order_by("-created_at")
    return turns.annotate(last_status=Subquery(newest.values("status")[:1]),
                          last_at=Subquery(newest.values("created_at")[:1]))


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

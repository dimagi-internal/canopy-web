"""The other runs of one schedule, told to each of its runs (`situational_tools` in the caller envelope).

A run that was stopped (a machine move, say) keeps its open session, and the schedule's next run may take over what it
left. Started again after that, both would push to the same branches. So:

* a run that **starts** is told of the earlier ones whose session is not closed. A later turn in it is told only of
  one that is working again;
* any turn in the session of an **earlier** run is told of the later ones that started, closed ones too: they may
  have finished its work.

`same_work` cannot see this: a schedule's prompt names no pull request. It reads turns alone (`schedule_of`), so a
deleted schedule's runs count still, and a slot no runner took does not. A run an app starts (`schedule_hooks.owns`) and
a job, which has no session, are left out. Only runs that everybody in `same_work.readers_of` may read, turn and session
both, are told.
"""
from __future__ import annotations

from django.db.models import Q

from apps.workspaces import links

from . import initiator as who
from . import same_work, sensitivity, turn_access
from .models import Turn

#: The other runs looked through, newest first, and how much of a line the canopy plugin prints.
LOOKED_AT, SHOWN = 20, 240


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
    """The scheduled run whose session `turn` is in: itself, or the one that started the session."""
    if schedule_of(turn) is not None:
        return turn
    if turn.home_session_id is None:
        return None
    return (Turn.objects.filter(canopy_session_id=turn.home_session_id, agent__isnull=False,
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
    earlier = Q(created_at__lt=run.created_at, canopy_session__status="active")
    others = (Turn.objects.filter(later | earlier, agent_id=run.agent_id, origin=Turn.ORIGIN_CANOPY_SCHEDULER,
                                  initiator_kind=who.SYSTEM, initiator_via__in=_vias(pk), origin_ref__schedule_id=pk)
              .exclude(pk=run.pk).select_related("agent", "canopy_session__runner_binding__runner", "claimed_by",
                                                 "raised_from_task__project").order_by("-created_at")[:LOOKED_AT])
    others = [o for o in _readable(others, readers) if o.canopy_session_id is None
              or o.canopy_session_id != turn.home_session_id]
    if not others:
        return []
    from apps.canopy_sessions import session_state  # noqa: PLC0415 — as `_readable`

    session_state.prime_working_runners(session_state.prime_state([o.canopy_session for o in others if o.canopy_session]))
    after = [(o, _working(o)) for o in others if o.created_at > run.created_at]
    before = [(o, _working(o)) for o in others if o.created_at < run.created_at]
    if run.pk != turn.pk:
        before = [(o, working) for o, working in before if working]
    out = []
    if after:
        last, working = next((x for x in after if x[1]), after[0])
        out.append(_line(last, len(after), "you go on: a later run of this schedule began after this one and is "
                         f"{'' if working else 'not '}running now: ",
                         ". Check what it took over before you do anything"))
    if before:
        last, working = next((x for x in before if x[1]), before[0])
        state = "is running now" if working else "is still open" if _ended_well(last) else "stopped part way"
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


def _ended_well(run: Turn) -> bool:
    """Did the last turn in the run's session end by itself?"""
    from apps.canopy_sessions import staleness  # noqa: PLC0415 — as `_readable`

    last = staleness.driving_turns_of(run.canopy_session).order_by("-created_at").values_list("status", flat=True).first()
    return last == Turn.DONE


def _line(run: Turn, count: int, before: str, after: str) -> str:
    after = (f" and {count - 1} more" if count > 1 else "") + after
    session = run.canopy_session
    if session is None:
        return f"{before}turn {run.pk}{after}"
    url = links.scoped_url_or_none(session.workspace_id, f"/sessions/{session.pk}")
    if url and len(before) + len(url) + len(after) <= SHOWN:
        return f"{before}{url}{after}"
    return f"{before}session {session.pk}{after}"

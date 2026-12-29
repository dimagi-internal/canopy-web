"""/api/harness runner routes: retire, unretire, pause, unpause and leave.
"""
from __future__ import annotations

import datetime as dt
import uuid

from django.http import HttpRequest
from django.utils import timezone
from ninja import Query
from ninja.errors import HttpError

from apps.api.errors import refusals
from apps.api.route_gates import gate
from apps.workspaces import teams

from . import (
    fleet_retire,
    fleets,
    retirement,
    services,
    sole_holdings,
)
from .api import (  # noqa: E402
    router,
    runner_admin_or_404,
    runner_or_404,
)
from .api_runners import _with_roots
from .models import (
    Runner,
    RunnerAssignment,
    RunnerFleet,
    RunnerFleetTree,
    RunnerLeave,
    Turn,
    WorkspaceRunnerOrder,
)
from .schemas import (
    PauseIn,
    RetireIntoFleetIn,
    RetireIntoFleetOut,
    RetireOut,
    RunnerLeaveIn,
    RunnerLeaveOut,
    RunnerOut,
    SoleHoldingsOut,
)


@router.get("/runners/{runner_id}/sole-holdings", response=SoleHoldingsOut,
            summary="The secrets nobody could open once this runner is gone")
@gate("runner-admin")  # names, never a value; what the caller may not see is only counted
def runner_sole_holdings(request: HttpRequest, runner_id: uuid.UUID, machine: bool = False,
                         also: list[uuid.UUID] = Query([], max_length=50)):
    """Ask before a machine is retired or destroyed: every vault value and lent token that only
    this runner can open, by agent and name. `machine=true` asks for the whole machine, every
    runner on it going together; `also` names more runners that go with it. Values are never
    returned; `hidden` counts those of agents and vaults you cannot see."""
    if not request.user.is_superuser:
        raise HttpError(404, "not found")
    going = [runner_admin_or_404(request, pk) for pk in dict.fromkeys([runner_id, *also])]
    if machine:
        going = [r for one in going for r in sole_holdings.on_its_machine(one)]
    return sole_holdings.shown_to(request.user, sole_holdings.of(going))


@router.post("/runners/{runner_id}/retire", response={200: RetireOut, **refusals(409)})
@gate("runner", setting=True)
def retire_runner(request: HttpRequest, runner_id: uuid.UUID, accept_loss: bool = False):
    """Retire a runner — a decommission, not a liveness state (see
    Runner.live_status). Retiring an already-retired runner is a 404 at lookup
    (_runner_or_404 excludes retired runners), not a no-op. Reversible via
    /unretire — but see the caveat below.

    Retires it through `retirement.retire`, the one retirement every path uses: its
    assignments and workspace orders, vault copies and attachments, tokens and pinned
    turns go (its identity stays, for /unretire). A
    retired runner is invisible to _runner_visibility_q, but its stale
    assignment rows were NOT — GET /agents/{slug}/runners kept listing them,
    and PUT /agents/{slug}/runners round-trips that same list to save any
    unrelated change, so a lingering row would 422 every matrix save with "unknown
    or retired runner id". Ranks of the
    survivors need not be compacted — RunnerAssignment.rank is only ever
    compared relatively (0 = first choice), never assumed contiguous.

    CAVEAT: /unretire brings the runner back but does NOT restore these deleted
    assignments — re-add it to the agents that should route to it via the
    matrix (PUT /agents/{slug}/runners). Restoring the runner's identity keeps
    its bindings/credentials; its routing membership is intentionally not
    resurrected, since the fleet may have moved on while it was retired.

    409 `sole_holder`, changing nothing, while this runner alone can open a vault value or
    a lent token: `holdings` names them (`GET …/sole-holdings`). `accept_loss=true` retires
    it anyway; each has to be given again."""
    runner = runner_or_404(request, runner_id, say_who=True)
    lost = sole_holdings.refuse_loss(request.user, runner.name, [runner], accept_loss=accept_loss)
    # What it is dropped from, read first to say so below; then the one retirement
    # (`retirement.retire`): its routing, vault copies and attachments, tokens and pinned turns.
    rows = list(RunnerAssignment.objects.filter(runner=runner).select_related("agent__workspace")
                .order_by("agent__slug", "source", "actor"))
    orders = [row.workspace for row in WorkspaceRunnerOrder.objects.filter(runner=runner)
              .select_related("workspace")]
    retirement.retire(runner)
    sole_holdings.record(lost, runner.name, by=request.user.email)
    hidden = teams.hidden_from(request.user)
    dropped = [{"agent": r.agent.slug, "source": r.source, "actor": r.actor} for r in rows
               if r.agent.workspace_id not in hidden]
    if orders:
        from apps.events import services as events

        for ws in orders:
            events.record([{
                "source": "harness.runners", "kind": "runner.route_dropped", "level": "warning",
                "summary": (f"{request.user.email} retired {runner.name}: it is no longer in "
                            f"{ws.slug}'s default runner order"),
                "payload": {"runner": str(runner.pk), "workspace_order": ws.slug},
            }], workspace=ws)
    homes: dict = {}  # a team's routes are told in the team, every other where the box lives
    for r in rows:
        ws = r.agent.workspace if r.agent.workspace.is_team else runner.workspace
        if ws is not None:
            homes.setdefault(ws, []).append({"agent": r.agent.slug, "source": r.source, "actor": r.actor})
    for ws, lost in homes.items():
        from apps.events import services as events

        events.record([
            {"source": "harness.runners", "kind": "runner.route_dropped", "level": "warning",
             "summary": (f"{request.user.email} retired {runner.name}: {d['agent']} "
                         f"{d['source'] or 'default order'}"
                         + (f" for {d['actor']}" if d["actor"] else "")
                         + " no longer routes there"),
             "payload": {"runner": str(runner.pk), **d}}
            for d in lost
        ], workspace=ws)
    return {"runner": runner.name, "dropped_routes": dropped}


@router.post("/runners/{runner_id}/unretire", response=RunnerOut)
@gate("runner", setting=True)
def unretire_runner(request: HttpRequest, runner_id: uuid.UUID):
    """Bring a retired runner back, keeping its identity — and therefore every
    RunnerBinding, assignment and session that points at it.

    A retired runner is 404 to its own daemon's heartbeat, claim and session-report
    calls, and re-pairing would mint a new id and orphan the old one's bindings;
    this is the way back that keeps the identity.

    Restores DISCONNECTED, not ONLINE: liveness is observed, never asserted — the
    next heartbeat is what makes it online (Runner.live_status). Idempotent for an
    already-live runner. What retiring removed (`retirement.RULES`: its routing, vault
    attachments and copies, tokens) does not come back: attach its vault again
    (`POST …/vault`) and route it again.
    """
    runner = runner_or_404(request, runner_id, include_retired=True)
    if runner.status == Runner.RETIRED:
        runner.status = Runner.DISCONNECTED
        runner.save(update_fields=["status"])
    return _with_roots(request, runner)


@router.post("/runners/{runner_id}/pause", response=RunnerOut)
@gate("runner", setting=True)
def pause_runner(request: HttpRequest, runner_id: uuid.UUID, payload: PauseIn):
    """Stop ROUTING work to this runner, without decommissioning it.

    The remote half of the runner's local `~/.canopy/PAUSED` sentinel, so work can
    be moved off a box (a rate-limited account, say) from anywhere. Unlike `retire`,
    which is a decommission, this destroys nothing and is reversible by
    construction.

    ENFORCED SERVER-SIDE, so it does not depend on the runner cooperating or even
    being up to date: `live_status` reports PAUSED, and `claim_next_turn`'s first
    guard already refuses anything that is not ONLINE. A paused runner may poll as
    often as it likes and will simply never be handed a turn. That also means a
    pause takes effect against an OLD runner binary with no deploy on that box.

    It outranks a PIN. `claim_next_turn` returns before pin matching, deliberately:
    a pin is operator intent, but so is a pause, and it is the more specific and
    more recent one. Letting a pin resurrect a parked box would re-open the exact
    hole this closes — work landing on an account that must not spend tokens. A
    turn pinned to a paused runner stays QUEUED (queued turns never expire) and
    lands when it comes back.

    Pause stops STARTING work, never finishing it: an executing turn keeps its
    lease and reports completion normally, matching the local sentinel's behavior.

    Idempotent — pausing an already-paused runner refreshes the note and returns
    200 rather than erroring, so a retry after a dropped response is safe.

    `until` also schedules the unpause (`Runner.unpause_at`) — what a runner sends
    when its Claude subscription hits a usage cap, with the reset the CLI named,
    so the box is parked exactly as long as it cannot work and the server's sweep
    (`services.wake_due_runners`) lifts it. A scheduled unpause never weakens a
    stronger pause: it is not added to an operator's open-ended pause, and a
    second cap only ever moves it later. A pause without `until` cancels any
    scheduled unpause — the operator outranks the clock.
    """
    runner = runner_or_404(request, runner_id, say_who=True)
    services.pause(runner, note=payload.note or "", until=payload.until, by=request.user)
    return _with_roots(request, runner)


@router.post("/runners/{runner_id}/unpause", response=RunnerOut)
@gate("runner", setting=True)
def unpause_runner(request: HttpRequest, runner_id: uuid.UUID):
    """Resume routing to a paused runner. The exact inverse of /pause — it clears
    the flag and nothing else, because /pause destroyed nothing to restore.

    Contrast `unretire`, which cannot undo its own side effects (the deleted
    assignment rows) and says so. That asymmetry is the whole argument for pause
    existing as its own verb rather than people reaching for retire.

    Does NOT assert liveness: the runner comes back to whatever its heartbeat says
    it is, exactly as `unretire` restores DISCONNECTED rather than ONLINE. Liveness
    is observed, never asserted. Idempotent on an already-running runner.
    """
    runner = runner_or_404(request, runner_id, say_who=True)
    services.unpause(runner)
    return _with_roots(request, runner)


def _leave_out(request: HttpRequest, runner: Runner, report: dict) -> dict:
    """The report with each session's name, for those the asker may read: a runner's
    administrator may empty it without reading what its people say."""
    from apps.canopy_sessions import access  # noqa: PLC0415 — canopy_sessions imports harness

    names = {str(pk): (title, ws) for pk, title, ws in access.readable_sessions(request.user)
             .filter(pk__in=[s["session_id"] for s in report["sessions"]])
             .values_list("pk", "title", "workspace_id")}
    for s in report["sessions"]:
        s["title"], s["workspace"] = names.get(s["session_id"], ("", ""))
    report["sole_holdings"], only_here = sole_holdings.left_behind(request.user, runner)
    if only_here:
        report["summary"] = (only_here if report["done"] else f"{report['summary']} {only_here}")
        report["done"] = False
    return report


@router.post("/runners/{runner_id}/leave", response=RunnerLeaveOut)
@gate("runner", setting=True)
def leave_runner(request: HttpRequest, runner_id: uuid.UUID, payload: RunnerLeaveIn):
    """Empty this runner without losing anyone's work, so its machine can be
    terminated: mark it leaving for `to_runner` (a runner's id or name; "" for any
    runner you administer that can take each session).

    From now on it claims no new work — only turns of the sessions it keeps — and
    finishes the turns it holds. Each open session on it moves as soon as no turn
    drives it, carrying its work (the transfer's handoff): idle ones now, a busy one
    the moment its turn ends.

    Running work gets `time_limit_minutes` (30 unless you say otherwise, 0 for no limit)
    to finish by itself. Past it, what still runs in a session is stopped, and once this
    runner reports it stopped the session moves and carries on with the work, after
    checking what was already done. A session waiting for a person's answer is not work
    in progress: it moves at once and asks again. A sensitive conversation, a plain job
    and a turn with no open session are never stopped.

    A message sent to one meanwhile runs on the target
    after the move. A session the session housekeeping would close (the orphan
    reaper, the turn-end settle) is closed instead. One that cannot move (the
    target lacks its agent CLI or its sensitive-data requirement, you may not move
    it) is refused with the reason and stays on the box, which keeps serving it.

    The answer is the box's state (also `GET …/leave`): `done` says nothing
    remains, runs, is owed or was left behind, and the box can be terminated. It is never
    `done` while this box alone can open a vault value or a lent token (`sole_holdings`).
    Calling it again re-tries what it refused and keeps the deadline already running,
    unless it names a `time_limit_minutes`, which then counts from now; `POST …/leave/cancel` stops it.
    403 for a target you do not administer (each move would wait for its
    administrators); 422 for one that cannot take sessions."""
    from apps.canopy_sessions import runner_leave, transfer_requests  # noqa: PLC0415 — canopy_sessions imports harness

    runner = runner_or_404(request, runner_id, say_who=True)
    target = None
    if payload.to_runner.strip():
        target = transfer_requests.resolve_runner(payload.to_runner)
        if target is None:
            raise HttpError(404, f"no runner {payload.to_runner!r}")
    try:
        runner_leave.start(runner=runner, to_runner=target, user=request.user, note=payload.note,
                           **({} if payload.time_limit_minutes is None else
                              {"time_limit_minutes": payload.time_limit_minutes or None}))
    except PermissionError as exc:
        raise HttpError(403, str(exc))
    except ValueError as exc:
        raise HttpError(422, str(exc))
    out = runner_leave.drain(runner.pk)
    if out is None:  # a drain already running holds it; it answers on the next read
        out = runner_leave.report(runner.leave)
    return _leave_out(request, runner, out)


@router.get("/runners/{runner_id}/leave", response=RunnerLeaveOut)
@gate("runner")
def get_runner_leave(request: HttpRequest, runner_id: uuid.UUID):
    """Where emptying this runner stands: what remains, what moved, was closed or
    refused and why, what it still owes, and `done` once it can be terminated.
    `leaving: false` when it is not leaving."""
    from apps.canopy_sessions import runner_leave  # noqa: PLC0415 — canopy_sessions imports harness

    runner = runner_or_404(request, runner_id, say_who=True)
    leave = RunnerLeave.objects.select_related("runner", "to_runner", "started_by").filter(
        runner=runner).first()
    if leave is None:
        return {"runner": runner.name, "leaving": False}
    return _leave_out(request, runner, runner_leave.report(leave))


@router.post("/runners/{runner_id}/leave/cancel", response=RunnerLeaveOut)
@gate("runner", setting=True)
def cancel_runner_leave(request: HttpRequest, runner_id: uuid.UUID):
    """Stop emptying this runner: it claims work again. Sessions already moved or
    closed stay where they are; a run it had stopped to move its session carries on
    here. Idempotent."""
    from apps.canopy_sessions import runner_leave  # noqa: PLC0415 — canopy_sessions imports harness

    runner = runner_or_404(request, runner_id, say_who=True)
    runner_leave.cancel(runner)
    return {"runner": runner.name, "leaving": False}


@router.post("/runners/{runner_id}/retire-into-fleet", response={200: RetireIntoFleetOut, **refusals(409)})
@gate("runner", setting=True)
def retire_runner_into_fleet(request: HttpRequest, runner_id: uuid.UUID, payload: RetireIntoFleetIn):
    """Move everything that routes to this runner onto a runner fleet, so its machine
    can be retired: every workspace runner order, agent runner order and agent runner
    rule (per source and person) in the runner's tree that names it names the fleet
    instead, at the same rank, strict staying strict. Where the fleet is already in
    that list or rule, the two become one row (the better rank). The fleet's runners
    are routed as the fleet, so the rows follow its machines as they are replaced.

    Then the runner starts leaving for the fleet (as `POST …/leave`): it claims nothing
    new, queued turns pinned to it are released, and each open session moves to the
    fleet's runner of this tree in service when it moves. With
    `close_quiet_after_days`, a session nothing drives that has been quiet longer is
    closed instead (its history kept). The leave's clock does the moving;
    `GET …/leave` reports it and says `done` once the box can be terminated.

    409 `sole_holder`, changing nothing, while the runner alone can open a vault value or a
    lent token the fleet cannot (`sole_holdings` on a dry run); `accept_loss` goes ahead.

    `dry_run` changes nothing and answers the same list. A reference in another
    organisation's tree is left in place and listed in `skipped`.

    For whoever administers the runner, owns the fleet (or the fleet's tree for this
    organisation) and may decide routing at the tree's root. 404 for a fleet none of
    whose machines you are listed; 403 without the rest; 422 when the fleet serves none of the
    organisations the runner serves."""
    from apps.canopy_sessions import runner_leave, transcript_read  # noqa: PLC0415 — canopy_sessions imports harness
    from apps.canopy_sessions.models import Session  # noqa: PLC0415 — canopy_sessions imports harness

    from .api_runner_fleets import _fleet_refusal  # noqa: PLC0415 — the fleet routes are registered after these

    runner = runner_or_404(request, runner_id, say_who=True)
    fleet = RunnerFleet.objects.select_related("owner").filter(pk=payload.fleet_id).first()
    if fleet is None:
        raise HttpError(404, "fleet not found")
    try:
        holder = fleet_retire.holder_for(fleet, runner)
    except fleet_retire.RetireRefusedError as exc:
        if request.user.pk != fleet.owner_id:
            raise _fleet_refusal(request, fleet.pk, retire=True) from exc
        raise HttpError(422, str(exc)) from exc
    why = fleet_retire.may_retire(request.user, runner, fleet, holder)
    if why:
        if request.user.pk not in {fleet.owner_id, getattr(holder, "owner_id", None)} and not (
                isinstance(holder, RunnerFleetTree) and fleets.is_tree_admin(request.user, holder)):
            raise _fleet_refusal(request, fleet.pk, retire=True)
        raise HttpError(403, why)
    try:
        plan = fleet_retire.plan(runner, fleet)
    except fleet_retire.RetireRefusedError as exc:
        raise HttpError(422, str(exc)) from exc

    opened = runner_leave.open_sessions(runner)
    quiet = 0
    if payload.close_quiet_after_days is not None:
        floor = timezone.now() - dt.timedelta(days=payload.close_quiet_after_days)
        quiet = (transcript_read.with_activity(Session.objects.filter(pk__in=opened.values("pk")))
                 .filter(_activity__lt=floor)
                 .exclude(pk__in=Turn.objects.filter(status=Turn.QUEUED, chat_session__isnull=False)
                          .values("chat_session_id")).count())
    members = [m.name for m in fleets._members_of(holder).exclude(status=Runner.RETIRED)
               if m.live_status == Runner.ONLINE and m.power == Runner.POWER_ON]
    out = {
        "runner": runner.name, "fleet": fleet.name, "tree": fleets.tree_root(holder.workspace_id),
        "dry_run": payload.dry_run, "counts": plan.counts(), "routes": plan.changes,
        "skipped": plan.skipped, "pinned_turns": fleet_retire.pinned_turns(runner),
        "open_sessions": opened.count(), "quiet_sessions": quiet, "fleet_runners": sorted(members),
    }
    if payload.dry_run:
        out["sole_holdings"] = sole_holdings.shown_to(request.user, sole_holdings.of([runner]))
        from apps.events import audit  # noqa: PLC0415 — events imports harness

        audit.note_change(scope=f"runner:{runner.name} retire into fleet", before=None, after=None)
        return out
    # Nothing is lost yet: the runner keeps its keys until it is retired, which asks again.
    sole_holdings.refuse_loss(request.user, runner.name, [runner], accept_loss=payload.accept_loss)
    fleet_retire.apply(plan)
    try:
        leave = runner_leave.start(
            runner=runner, to_runner=None, to_fleet=fleet, user=request.user,
            note=payload.note or f"retired into fleet {fleet.name}",
            close_quiet_after_days=payload.close_quiet_after_days,
            **({} if payload.time_limit_minutes is None else
               {"time_limit_minutes": payload.time_limit_minutes or None}))
    except PermissionError as exc:
        raise HttpError(403, str(exc)) from exc
    except ValueError as exc:
        raise HttpError(422, str(exc)) from exc
    runner_leave.unpin(leave)
    out["leave"] = _leave_out(request, runner, runner_leave.report(leave))
    return out

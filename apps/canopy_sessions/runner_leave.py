"""A runner leaving: emptying a box without interrupting anyone, so machines can be
rotated routinely (`RunnerLeave`).

Marking a box leaving (`start`) names where its sessions go — one runner, or any
runner the person administers that can take each session (`_target`). From then:

* **It claims nothing new** (`harness.claim.claim_next_turn`): only turns of the
  sessions it keeps (below). A turn it already holds runs to its end, and a box
  placement never chooses it (`placement._placeable_runner`).
* **Each open session moves as soon as no turn drives it** (`drain_one`): idle ones
  at once, a busy one the moment its turn ends — `harness.turn_close.close_turn`
  calls `after_turn`, and the off-request clock (`tick`) is the backstop for a turn
  whose end the box reports late (`placement.busy_reason` also asks the engine).
  The move is an ordinary transfer (`transfer_requests.request` →
  `placement.transfer_session`): the source packs its work, the target restores and
  verifies it, the source closes its task only after that (`handoff.py`).
* **No turn stays pinned to it** (`unpin`, every pass): a chat turn follows its
  session's binding, any other turn goes back to its routing. A pin made before the
  leave, or by a send that read the binding before a move committed, is released.
* **A message sent meanwhile is not stranded.** The session's binding still names
  the leaving box, so the turn waits (claim stickiness; this box claims nothing
  new). The transfer re-points the binding, the claim holds the session's other
  turns until the transfer turn has started (`routing.transfer_held_q`), and a turn
  pinned to the leaving box is re-pinned to the target here — so it runs on the
  target, after the handoff, and nowhere else.
* **A dead session is closed, not moved**: whatever the orphan reaper
  (`ownership.reap`) or the turn-end settle (`housekeeping.settle`) would close
  now, by their own rules and kill switches, is closed by them. A session that is
  no longer open (`staleness.active`) is not the leave's to move, as for
  `transfer-all` — unless a message waits on it, which the box would never run.
* **A session that cannot move is refused, once, with the reason** (a target
  without its CLI or its sensitive-data requirement, a session its starter may not
  move). It stays on the box, which keeps serving it, and is not retried until the
  leave is started again. A leave to any runner with none online right now waits.

`report` is the box's state: what remains, what moved, closed or was refused and
why, what the box still owes (handoffs it has to pack or close — any transfer off
it, whenever it began — turns still executing or pinned to it), and the work a
move had to leave on the box (a sensitive conversation's is never packed). `done`
— nothing of any of those — is the signal the box can be terminated.

Idempotent, and safe when two drains overlap: a drain holds the leave's row
(`select_for_update(skip_locked=True)`); a second one finds it held and does nothing.
"""
from __future__ import annotations

import logging

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.harness import initiator as who
from apps.harness import runners as harness_runners
from apps.harness.models import Runner, RunnerAssignment, RunnerLeave, Turn
from apps.harness.routing import EXECUTING
from apps.harness.turn_close import close_turn

from . import access, housekeeping, ownership, placement, staleness, transfer_requests
from .models import Session, SessionHandoff

logger = logging.getLogger(__name__)

MOVED, CLOSED, REFUSED = RunnerLeave.MOVED, RunnerLeave.CLOSED, RunnerLeave.REFUSED
#: A remaining session's state in `report`: no outcome yet.
WAITING = "waiting"

#: What the transfer turn on the target is told, after the transfer preamble.
BRIEF = ("{source} is being retired, so this conversation was moved here without "
         "anyone asking. Check the state above, say briefly where things stand, and wait.")


# ---- marking a box leaving -----------------------------------------------------

def start(*, runner: Runner, to_runner: Runner | None, user, note: str = "") -> RunnerLeave:
    """Mark `runner` leaving for `to_runner` (None: any runner `user` administers that
    can take each session). Starting it again resets what it refused, so those
    sessions are tried once more; it keeps `started_at`. Raises ValueError for a target that can never take
    the box's sessions, PermissionError for one `user` does not administer."""
    if to_runner is not None:
        if to_runner.pk == runner.pk:
            raise ValueError("a runner cannot leave for itself")
        if to_runner.status == Runner.RETIRED or to_runner.kind == Runner.COMPUTER:
            raise ValueError(f"{to_runner.name} cannot take sessions")
        if placement.is_leaving(to_runner):
            raise ValueError(f"{to_runner.name} is leaving too")
        if not _may_move_onto(user, runner, to_runner):
            raise PermissionError(f"you don't administer {to_runner.name}: its sessions would "
                                  "wait for one of its administrators to approve each move")
    # `started_at` is when the box first started leaving: starting it again (the
    # retry) keeps it, and nothing the report counts depends on it.
    leave, _ = RunnerLeave.objects.update_or_create(runner=runner, defaults={
        "to_runner": to_runner, "to_any": to_runner is None, "started_by": user,
        "note": (note or "")[:300], "outcomes": {}, "last_drained_at": None,
    })
    logger.info("runner %s leaving for %s, started by %s", runner.name,
                to_runner.name if to_runner else "any runner", getattr(user, "pk", None))
    return leave


def cancel(runner: Runner) -> bool:
    """Stop the leave: the box claims work again. What already moved stays moved."""
    return RunnerLeave.objects.filter(runner=runner).delete()[0] > 0


def _may_move_onto(user, source: Runner, target: Runner) -> bool:
    """A move the leave can make without asking anyone (`transfer_requests.request`
    moves at once): the same owner on both boxes, or `user` administers the target."""
    same_owner = source.owner_id is not None and source.owner_id == target.owner_id
    return same_owner or harness_runners.can_administer_runner(user, target)


# ---- draining ------------------------------------------------------------------

def _open_sessions(runner: Runner):
    """The sessions the leave must empty: bound to `runner` and open
    (`staleness.active`, the one rule for open sessions) — or, open or not, with a
    message waiting: the box claims nothing new, so one left there would never run."""
    bound = Session.objects.filter(runner_binding__runner=runner, status=Session.ACTIVE)
    waiting = Turn.objects.filter(status=Turn.QUEUED, chat_session__isnull=False)
    return bound.filter(Q(pk__in=staleness.active(bound).values("pk"))
                        | Q(pk__in=waiting.values("chat_session_id")))


def drain(runner_id, *, session_ids=None) -> dict | None:
    """Move, close or refuse every open session on a leaving runner that no turn
    drives now. None when the runner is not leaving or another drain holds it."""
    with transaction.atomic():
        leave = (RunnerLeave.objects.select_for_update(skip_locked=True, of=("self",))
                 .select_related("runner", "to_runner", "started_by")
                 .filter(runner_id=runner_id).first())
        if leave is None:
            return None
        rows = _open_sessions(leave.runner).select_related("agent", "runner_binding__runner")
        if session_ids is not None:
            rows = rows.filter(pk__in=list(session_ids))
        outcomes = dict(leave.outcomes or {})
        for session in rows.order_by("created_at"):
            if (outcomes.get(str(session.pk)) or {}).get("outcome") == REFUSED:
                continue
            outcomes.pop(str(session.pk), None)  # a WAITING note is redone every pass
            try:
                with transaction.atomic():
                    result = drain_one(leave, session)
            except Exception:  # noqa: BLE001 — one session must not stop the rest
                logger.exception("leave of %s: could not drain session %s", leave.runner.name, session.pk)
                continue
            if result is not None:
                outcomes[str(session.pk)] = {**result, "at": timezone.now().isoformat()}
        leave.outcomes, leave.last_drained_at = outcomes, timezone.now()
        leave.save(update_fields=["outcomes", "last_drained_at"])
        unpin(leave)
    return report(leave)


def unpin(leave: RunnerLeave) -> int:
    """Release every queued turn pinned to the leaving box but the ones of sessions
    it keeps — on every pass, so a pin written while a session moved (a send that
    read the binding before the move committed) or before the leave began is never
    left where nothing claims it. A chat turn follows its session: pinned to the
    runner its binding names now, or, while it is still bound here, to nothing (claim
    stickiness holds it for the move). Any other turn goes back to its routing."""
    runner = leave.runner
    keep = leave.staying_session_ids()
    pinned = (Turn.objects.filter(status=Turn.QUEUED, pinned_runner=runner)
              .exclude(chat_session_id__in=keep).select_related("chat_session__runner_binding"))
    n = cancel_stale(runner, pinned)
    pinned = pinned.filter(status=Turn.QUEUED)
    for turn in pinned:
        binding = getattr(turn.chat_session, "runner_binding", None) if turn.chat_session_id else None
        to = (binding.runner_id if binding is not None and binding.runner_id
              and binding.runner_id != runner.pk else None)
        n += Turn.objects.filter(pk=turn.pk, status=Turn.QUEUED, pinned_runner=runner).update(
            pinned_runner_id=to)
    return n


def cancel_stale(runner: Runner, turns) -> int:
    """Of `turns` (queued, pinned to the leaving `runner`), cancel the ones that
    mean nothing anywhere else rather than release them:

    * a readiness drill of this box (`drills.cancel_for_leaving`): run on another
      box, it would report this one ready;
    * the turn of a transfer ONTO this box (`origin_ref.transfer_from`, its handoff's
      target is this box): the leave moves the session on, and that turn would
      follow it and tell the next box it is this one, restoring a snapshot meant for
      here. The handoff keeps the snapshot (`restore_late` puts it in on demand), and
      its source keeps its task open until then."""
    from apps.harness import drills  # noqa: PLC0415 — drills reaches harness services

    n = 0
    queued = turns.filter(status=Turn.QUEUED, pinned_runner=runner)
    for turn in drills.drill_turns().filter(pk__in=queued.values("pk")):
        drills.cancel_for_leaving(turn, runner)
        n += 1
    inbound = SessionHandoff.objects.filter(target_runner=runner, turn__isnull=False).values("turn_id")
    for turn in queued.filter(pk__in=inbound, origin_ref__has_key="transfer_from"):
        if close_turn(turn, Turn.CANCELLED,
                      f"cancelled: the session was moving onto {runner.name}, which is leaving; "
                      "it moves on from there with its own transfer",
                      from_states=[Turn.QUEUED]):
            n += 1
    return n


def drain_one(leave: RunnerLeave, session: Session) -> dict | None:
    """What the leave does with one session now: a {outcome, why, to} it is done
    with, or None while a turn still drives it (it is tried again when that ends)."""
    if placement.busy_reason(session):
        return None
    # Someone is waiting on it (a message queued while it was busy): it moves, and
    # their message runs on the target — closing it would cancel that message.
    waiting = Turn.objects.filter(chat_session=session, status=Turn.QUEUED).exists()
    if not waiting and (why := _close_if_dead(session)) is not None:
        return {"outcome": CLOSED, "why": why, "to": ""}
    user = leave.started_by
    if user is None or not access.may_move(user, session):
        return _refused(f"{getattr(user, 'email', '') or 'whoever started the leave'} may not "
                        "move this session: they cannot read it, or its content was deleted")
    target, why, later = _target(leave, session)
    if target is None:
        return {"outcome": WAITING, "why": why, "to": ""} if later else _refused(why)
    source = leave.runner
    # A transfer turn still waiting to bring it HERE must not follow it on.
    cancel_stale(source, Turn.objects.filter(chat_session=session))
    try:
        _req, moved = transfer_requests.request(
            session=session, runner_value=str(target.pk), brief=BRIEF.format(source=source.name),
            user=user, initiator=who.for_user(user, via="leave", assurance=""))
    except RuntimeError:
        return None  # a turn started in between: it moves when that one ends
    except (LookupError, ValueError, FileExistsError) as exc:
        return _refused(str(exc))
    if moved is None:
        return _refused(f"waiting on an administrator of {target.name} to approve the move")
    # A message pinned to the leaving box (`placement="wait"`) follows the session.
    Turn.objects.filter(chat_session=session, status=Turn.QUEUED,
                        pinned_runner=source).update(pinned_runner=target)
    h = session.handoffs.first()
    note = (h.capture_note if h is not None and h.capture_status != SessionHandoff.PENDING
            else "")
    return {"outcome": MOVED, "why": note, "to": target.name}


def _refused(why: str) -> dict:
    return {"outcome": REFUSED, "why": why[:500], "to": ""}


def _close_if_dead(session: Session) -> str | None:
    """Close `session` if the session housekeeping would close it now, through it
    (its rules, its kill switches, its events). Why, or None when it stays open."""
    if housekeeping.is_on(housekeeping.REAPER):
        for row in ownership.reap(session_ids=[session.pk]):
            if row.action == ownership.REAPED:
                return f"closed by the orphan reaper: {row.why}"
    if housekeeping.settle_enabled() and housekeeping.is_on(housekeeping.SETTLE):
        for row in housekeeping.settle(dry_run=False, session_ids=[session.pk]):
            if row.action == ownership.SETTLED:
                return f"closed by the turn-end settle: {row.why}"
    session.refresh_from_db(fields=["status"])
    return "already closed" if session.status == Session.ARCHIVED else None


def _target(leave: RunnerLeave, session: Session) -> tuple[Runner | None, str, bool]:
    """Where `session` goes, or (None, why not, whether to try again later): with
    no runner online to choose from right now, a leave to any runner waits."""
    if not leave.to_any:
        t = leave.to_runner
        if t is None or t.status == Runner.RETIRED:
            return None, "the runner it was leaving for is gone", False
        if placement._placeable_runner(session, str(t.pk)) is None:
            return None, str(placement._placement_refused(session, str(t.pk),
                                                          f"{t.name} cannot take this session")), False
        return t, "", False
    candidates = _candidates(leave, session)
    for r in candidates:
        if placement._placeable_runner(session, str(r.pk)) is not None:
            return r, "", False
    if not candidates:
        return None, ("no other runner its starter administers is online to take it right "
                      "now — it moves when one is"), True
    first = candidates[0]
    return None, ("no runner its starter administers can take it — "
                  f"{first.name}: {placement._placement_refused(session, str(first.pk), 'refused')}"), False


def _candidates(leave: RunnerLeave, session: Session) -> list[Runner]:
    """For a leave to any runner: the online runners its starter may move onto
    without asking, best first — another member of the same fleet, then the
    session's agent's runner order, then the same kind of box, then by name."""
    source = leave.runner
    rows = [r for r in (Runner.objects.exclude(status=Runner.RETIRED).exclude(kind=Runner.COMPUTER)
                        .exclude(pk=source.pk).filter(owner__isnull=False, leave__isnull=True)
                        .select_related("owner", "fleet"))
            if r.live_status == Runner.ONLINE and not r.directed_only()
            and (r.fleet_id is None or r.power == Runner.POWER_ON)]
    mine = harness_runners.administered_runner_ids(leave.started_by, rows)
    rows = [r for r in rows if r.pk in mine or (source.owner_id and r.owner_id == source.owner_id)]
    ranks: dict = {}
    if session.agent_id:
        for runner_id, rank in (RunnerAssignment.objects.filter(agent_id=session.agent_id, enabled=True)
                                .values_list("runner_id", "rank")):
            ranks[runner_id] = min(rank, ranks.get(runner_id, rank))

    def key(r: Runner):
        return (not (source.fleet_id and r.fleet_id == source.fleet_id),
                ranks.get(r.pk, 1 << 16), r.kind != source.kind, r.name)

    return sorted(rows, key=key)


# ---- the two hooks ---------------------------------------------------------------

def after_turn(turn_id) -> None:
    """A turn ended: if its box is leaving, move its session now. Never raises."""
    try:
        turn = (Turn.objects.filter(pk=turn_id)
                .only("claimed_by_id", "chat_session_id", "canopy_session_id").first())
        sid = turn and (turn.chat_session_id or turn.canopy_session_id)
        if not sid or not turn.claimed_by_id:
            return
        if not RunnerLeave.objects.filter(runner_id=turn.claimed_by_id).exists():
            return
        drain(turn.claimed_by_id, session_ids=[sid])
    except Exception:  # noqa: BLE001 — moving a session is never worth a failed close
        logger.exception("leave: draining after turn %s failed", turn_id)


def tick() -> int:
    """The off-request clock's job: drain every leaving runner (the backstop for a
    turn whose end arrived before its box stopped reporting it busy)."""
    n = 0
    for runner_id in RunnerLeave.objects.values_list("runner_id", flat=True):
        try:
            if drain(runner_id) is not None:
                n += 1
        except Exception:  # noqa: BLE001 — one box must not stop the rest
            logger.exception("leave: could not drain runner %s", runner_id)
    return n


# ---- the state ---------------------------------------------------------------------

def report(leave: RunnerLeave) -> dict:
    """The leaving box's state (`RunnerLeaveOut`)."""
    runner = leave.runner
    outcomes = leave.outcomes or {}
    on_box = {str(pk): s for pk, s in ((s.pk, s) for s in _open_sessions(runner)
                                       .select_related("runner_binding__runner"))}
    sessions = []
    for sid, s in on_box.items():
        o = outcomes.get(sid) or {}
        if o.get("outcome") == REFUSED:
            sessions.append({"session_id": sid, "state": REFUSED, "why": o.get("why") or "", "to": ""})
        else:
            sessions.append({"session_id": sid, "state": WAITING,
                             "why": (placement.busy_reason(s) or o.get("why")
                                     or "moves on the next drain"), "to": ""})
    for sid, o in outcomes.items():
        if o.get("outcome") in (MOVED, CLOSED) and sid not in on_box:
            sessions.append({"session_id": sid, "state": o["outcome"], "why": o.get("why") or "",
                             "to": o.get("to") or ""})
    count = {k: sum(1 for x in sessions if x["state"] == k) for k in (WAITING, MOVED, CLOSED, REFUSED)}
    executing = Turn.objects.filter(claimed_by=runner, status__in=list(EXECUTING)).count()
    owed, left = owes(runner)
    pinned = (Turn.objects.filter(status=Turn.QUEUED, pinned_runner=runner)
              .exclude(chat_session_id__in=leave.staying_session_ids()).count())
    done = not (count[WAITING] or count[REFUSED] or executing or owed or left or pinned)
    return {
        "runner": runner.name, "leaving": True,
        "to_runner": leave.to_runner.name if leave.to_runner_id else "",
        "to_any": leave.to_any,
        "started_by": getattr(leave.started_by, "email", "") or "",
        "started_at": leave.started_at, "note": leave.note,
        "last_drained_at": leave.last_drained_at,
        "remaining": count[WAITING], "moved": count[MOVED], "closed": count[CLOSED],
        "refused": count[REFUSED], "executing": executing, "handoffs_owed": owed,
        "work_left": left, "pinned_turns": pinned, "done": done,
        "summary": _summary(count, executing, owed, left, pinned),
        "sessions": sessions,
    }


def owes(runner) -> tuple[int, list[dict]]:
    """What `runner` still owes as a transfer's source, whenever that transfer began:
    (handoffs it has yet to pack or close, tasks that hold work no move carried).
    Either keeps the box from being done: terminating it would lose the only copy."""
    rows = SessionHandoff.objects.filter(source_runner=runner)
    owed = rows.filter(Q(settled_at__isnull=True) | Q(close_status=SessionHandoff.PENDING)).count()
    left = [{"session_id": str(h.session_id), "why": h.close_error}
            for h in rows.filter(close_status=SessionHandoff.KEPT)]
    return owed, left


def holds_work(runner) -> bool:
    """`runner` (a leaving one) still owes a handoff or holds work: the fleet scaler
    must not park it (`fleets._shrink`)."""
    owed, left = owes(runner)
    return bool(owed or left)


def _summary(count: dict, executing: int, owed: int, left: list, pinned: int) -> str:
    blockers = []
    if count[WAITING]:
        blockers.append(f"{count[WAITING]} session(s) still to move (each moves when its turn ends)")
    if executing:
        blockers.append(f"{executing} turn(s) still running here")
    if owed:
        blockers.append(f"{owed} handoff(s) this box still has to pack or close")
    if count[REFUSED]:
        blockers.append(f"{count[REFUSED]} session(s) cannot move and stay here (see each one's "
                        "reason; start the leave again to retry them)")
    if left:
        blockers.append(f"{len(left)} task(s) here hold work no move carried: terminating the "
                        "box loses it")
    if pinned:
        blockers.append(f"{pinned} queued turn(s) still pinned to this box (released on the "
                        "next drain)")
    note = ""
    tally = f"{count[MOVED]} moved, {count[CLOSED]} closed"
    if not blockers:
        return f"Nothing remains: {tally}. The box can be terminated.{note}"
    return f"Leaving — {tally}; " + "; ".join(blockers) + "." + note

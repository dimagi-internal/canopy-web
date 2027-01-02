"""A runner leaving: emptying a box without losing anyone's work, so machines can be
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
* **Running work gets a time limit** (`RunnerLeave.deadline`; 30 minutes unless the
  leave says otherwise, and it can say no limit). Up to it nothing is interrupted. Past
  it, what still drives a session is stopped (`_cut_off`, through
  `control.cut_off_session`), the box reports it stopped, and only then does the session
  move, so its files are packed after the agent has stopped writing. Its turn on the
  target carries on with the work (`carry_on.py`). A stop that does not take is asked
  for again every `STOP_RETRY`, and after `STOP_GIVE_UP` the session is refused with the
  reason: the box stays. Only a session that can move now is stopped, so no run is cut
  off for nothing; one that then cannot move carries on where it is (`_resume_here`). And
  only once the box has tried and could pack its files whole (`pack_checks.py`): work that
  would not survive the move is left to finish.
* **Waiting for a person is not work in progress.** A session whose run is blocked on a
  question (`carry_on.question_of`) is cut off and moved at once, whatever the limit,
  and asks the question again on the target.
* **Three things are never cut off.** A sensitive conversation: its files and its
  transcript are never packed, so stopping it would lose both; it moves when its run
  ends. A plain job, and a turn with no open session: nothing could carry on from where
  they stopped, so they run to their end and the box waits for them.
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
  (`reaper.reap`) or the turn-end settle (`housekeeping.settle`) would close
  now, by their own rules and kill switches, is closed by them. A session that is
  no longer open (`staleness.active`) is not the leave's to move, as for
  `transfer-all` — unless a message waits on it, which the box would never run.
* **A closed session is looked at too** (`closed_work.py`): one that may hold work nobody pushed has it
  saved, or keeps the box for a stated time, before the box is done.
* **Moving is not reading** (`_authority`): whoever administers the box moves every
  session on it, the ones they cannot read included, without seeing them; such a move
  stays in the session's organisation, runs on as the session's own person, and tells
  them. A sensitive conversation still moves only with someone who may read it.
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

import datetime as dt
import logging

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.harness import initiator as who
from apps.harness import runners as harness_runners
from apps.harness import sensitivity
from apps.harness import services as harness_services
from apps.harness.models import Runner, RunnerAssignment, RunnerLeave, Turn
from apps.harness.routing import EXECUTING
from apps.harness.turn_close import close_turn

from . import (
    access,
    blocked,
    carry_on,
    closed_work,
    control,
    handoff,
    housekeeping,
    lifecycle,
    ownership,
    pack_checks,
    person_wrote,
    placement,
    reaper,
    services,
    staleness,
    transcript_read,
    transfer_requests,
)
from .models import Session, SessionHandoff

logger = logging.getLogger(__name__)

MOVED, CLOSED, REFUSED = RunnerLeave.MOVED, RunnerLeave.CLOSED, RunnerLeave.REFUSED
FINISHED, STOPPED, ASKING = RunnerLeave.FINISHED, RunnerLeave.STOPPED, RunnerLeave.ASKING
#: A remaining session's state in `report`: no outcome yet.
WAITING = "waiting"

#: A stop that has not taken is asked for again after this long (`INTERRUPT_TTL`, how
#: long a recorded one stays on offer), and given up on after the second.
STOP_RETRY = control.INTERRUPT_TTL
STOP_GIVE_UP = dt.timedelta(minutes=10)
#: Who the stopped run's ledger says stopped it ("Stopped by …").
STOPPED_BY = "canopy, to move it to another machine"

#: `start(time_limit_minutes=…)`: the caller named no limit.
UNSET = object()

#: What the transfer turn of an idle session is told, after the transfer preamble. One
#: that was cut off gets `carry_on.brief` instead.
BRIEF = ("{source} is being retired, so this conversation was moved here without "
         "anyone asking. Check the state above and wait.")


# ---- marking a box leaving -----------------------------------------------------

def start(*, runner: Runner, to_runner: Runner | None, user, note: str = "",
          time_limit_minutes=UNSET, to_fleet=None, close_quiet_after_days: int | None = None) -> RunnerLeave:
    """Mark `runner` leaving for `to_runner` (None: any runner `user` administers that
    can take each session; with `to_fleet`, only that fleet's runners of `runner`'s
    tree, whichever is in service when each session moves). `time_limit_minutes`: how
    long running work gets before it is stopped; None for no limit, and the default is
    `RunnerLeave.DEFAULT_TIME_LIMIT_MINUTES`. `close_quiet_after_days`: a session
    nothing drives that has been quiet longer is closed instead of moved (`_close_if_quiet`).

    Starting it again resets what it refused, so those sessions are tried once more; it
    keeps `started_at`. **The limit is changed only by naming one**: a retry that names
    none keeps the deadline already running, so it can neither shorten nor extend what
    people were told; one that names a limit counts it from now.

    Raises ValueError for a target that can never take the box's sessions,
    PermissionError for one `user` does not administer."""
    if to_fleet is not None and to_runner is not None:
        raise ValueError("a leave goes to one runner or to a fleet, not both")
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
    now = timezone.now()
    with transaction.atomic():
        was = RunnerLeave.objects.select_for_update().filter(runner=runner).first()
        limit = {}
        if time_limit_minutes is not UNSET or was is None:
            minutes = (RunnerLeave.DEFAULT_TIME_LIMIT_MINUTES if time_limit_minutes is UNSET
                       else time_limit_minutes)
            limit = {"time_limit_minutes": minutes,
                     "deadline": None if minutes is None else now + dt.timedelta(minutes=minutes)}
        leave, _ = RunnerLeave.objects.update_or_create(runner=runner, defaults={
            "to_runner": to_runner, "to_any": to_runner is None, "started_by": user,
            "to_fleet": to_fleet, "close_quiet_after_days": close_quiet_after_days,
            "note": (note or "")[:300], "outcomes": {}, "last_drained_at": None,
            # A run stopped before the retry still carries on where it lands; what is
            # forgotten is how long the box was given to stop it.
            "checks": {},
            "stops": {sid: {**s, "asks": 0} for sid, s in ((was.stops if was else None) or {}).items()},
            **limit,
        })
    logger.info("runner %s leaving for %s, started by %s", runner.name,
                to_runner.name if to_runner else f"fleet {to_fleet.name}" if to_fleet else "any runner",
                getattr(user, "pk", None))
    return leave


def cancel(runner: Runner) -> bool:
    """Stop the leave: the box claims work again. What already moved stays moved, and a
    run it had stopped to move its session carries on here."""
    with transaction.atomic():
        leave = RunnerLeave.objects.select_for_update(of=("self",)).select_related("runner").filter(
            runner=runner).first()
        if leave is None:
            return False
        for session in Session.objects.filter(pk__in=list(leave.stops or {}), status=Session.ACTIVE,
                                              runner_binding__runner=runner):
            _resume_here(leave, session)
        leave.delete()
    return True


def _may_move_onto(user, source: Runner, target: Runner) -> bool:
    """A move the leave can make without asking anyone (`transfer_requests.request`
    moves at once): the same owner on both boxes, or `user` administers the target."""
    same_owner = source.owner_id is not None and source.owner_id == target.owner_id
    return same_owner or harness_runners.can_administer_runner(user, target)


# ---- draining ------------------------------------------------------------------

def open_sessions(runner: Runner):
    """The sessions the leave must empty: bound to `runner` and open
    (`staleness.active`, the one rule for open sessions) — or, open or not, with a
    message waiting: the box claims nothing new, so one left there would never run — or
    with a run this leave stopped: an unattended session reads as finished as soon as
    nothing runs in it, and its work is still to be carried on."""
    bound = Session.objects.filter(runner_binding__runner=runner, status=Session.ACTIVE)
    waiting = Turn.objects.filter(status=Turn.QUEUED, chat_session__isnull=False)
    stops = RunnerLeave.objects.filter(runner=runner).values_list("stops", flat=True).first()
    return bound.filter(Q(pk__in=staleness.active(bound).values("pk"))
                        | Q(pk__in=waiting.values("chat_session_id"))
                        | Q(pk__in=list(stops or {})))


def drain(runner_id, *, session_ids=None) -> dict | None:
    """Move, close or refuse every open session on a leaving runner that no turn
    drives now, and stop what still drives one past the deadline. None when the runner
    is not leaving or another drain holds it."""
    with transaction.atomic():
        leave = (RunnerLeave.objects.select_for_update(skip_locked=True, of=("self",))
                 .select_related("runner", "to_runner", "started_by")
                 .filter(runner_id=runner_id).first())
        if leave is None:
            return None
        rows = open_sessions(leave.runner).select_related("agent", "runner_binding__runner")
        if session_ids is not None:
            rows = rows.filter(pk__in=list(session_ids))
        outcomes = dict(leave.outcomes or {})
        leave.stops = dict(leave.stops or {})
        leave.to_cut_off = []  # sessions `_cut_off` decided on this pass
        for session in rows.order_by("created_at"):
            was = outcomes.get(str(session.pk)) or {}
            # Refused once, except one refused because its run would not stop: when
            # that run does end, the session still has to move and carry on.
            if was.get("outcome") == REFUSED and not (
                    was.get("unstopped") and not placement.busy_reason(session)):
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
        closed_work.look(leave)
        leave.outcomes, leave.last_drained_at = outcomes, timezone.now()
        leave.save(update_fields=["outcomes", "stops", "checks", "last_drained_at"])
        unpin(leave)
    # After the commit: a box can report the run stopped at once, and the drain that
    # starts then must find this row free and the stop recorded.
    for session in leave.to_cut_off:
        try:
            control.cut_off_session(session, by=STOPPED_BY)
        except Exception:  # noqa: BLE001 — asked again after STOP_RETRY
            logger.exception("leave of %s: could not stop session %s", leave.runner.name, session.pk)
    return report(leave)


# ---- a box that vanished ---------------------------------------------------------

#: `Session.metadata` key: this session was open on a box that vanished, so nothing drained
#: it — `{"runner": <id>, "at": <iso>}`. Read only while the session is still bound there.
LOST_BOX = "lost_box"

#: What the transfer turn of a session moved off a vanished box is told.
LOST_BRIEF = ("{source} stopped answering and its machine was deleted, so this conversation was moved "
              "here without anyone asking. Files that were only on that machine are gone. Check the "
              "state above and wait.")


def mark_lost(runner: Runner) -> int:
    """Note on each open session of a box that vanished that it is to be moved
    (`move_lost`). Called BEFORE the box is retired: a retired box's sessions no longer
    read as open (`staleness.active`), so afterwards nothing says which ones were."""
    n = 0
    for session in open_sessions(runner):
        services._merge_metadata(session, {LOST_BOX: {"runner": str(runner.pk),
                                                      "at": timezone.now().isoformat()}})
        n += 1
    return n


def lost_q(runner_ids) -> Q:
    """For a RunnerBinding queryset: still bound to one of these vanished boxes, open when
    it vanished, and not closed since."""
    ids = list(runner_ids)
    return Q(runner_id__in=ids, session__status=Session.ACTIVE,
             **{f"session__metadata__{LOST_BOX}__runner__in": [str(i) for i in ids]})


def move_lost(session: Session, source: Runner, target: Runner) -> bool:
    """Move an idle session off a box that vanished, as its owner emptying it would
    (`_authority`: moving is not reading). Raises as `transfer_requests.request` does."""
    kind, why = authority(source.owner, source, session)
    if not kind:
        raise ValueError(why)
    if kind == EMPTYING and not _in_its_tree(session, target):
        raise ValueError(f"{target.name} does not serve this session's organisation")
    as_whom = {"initiator": who.for_user(source.owner, via="fleet", assurance="")}
    if kind == EMPTYING:
        person = _owner(session)
        as_whom = {"run_as": person, "note": f"{source.name} vanished: moved for its owner, who cannot read it",
                   "initiator": (who.for_user(person, via="fleet", assurance="") if person is not None
                                 else who.system(via="fleet"))}
    with lifecycle.acting(reason=f"{source.name} vanished"):
        _req, moved = transfer_requests.request(session=session, runner_value=str(target.pk), user=source.owner,
                                                brief=LOST_BRIEF.format(source=source.name), quiet=True,
                                                **as_whom)
    return moved is not None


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
      its source keeps its task open until then. Not one that brings a run that
      was cut off: that work is still owed, so it waits here until the session has
      somewhere to go, and goes with it (`handoff._not_started`)."""
    from apps.harness import drills  # noqa: PLC0415 — drills reaches harness services

    n = 0
    queued = turns.filter(status=Turn.QUEUED, pinned_runner=runner)
    for turn in drills.drill_turns().filter(pk__in=queued.values("pk")):
        drills.cancel_for_leaving(turn, runner)
        n += 1
    inbound = SessionHandoff.objects.filter(target_runner=runner, turn__isnull=False,
                                             carries_on_from__isnull=True).values("turn_id")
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
    sid = str(session.pk)
    if placement.busy_reason(session):
        return _cut_off(leave, session)
    cut, question, problem = _how_it_ended(leave, session)
    if problem:
        return _refused(problem)
    ended = ASKING if question is not None else STOPPED if cut is not None else FINISHED
    # Someone is waiting on it (a message queued while it was busy): it moves, and
    # their message runs on the target — closing it would cancel that message. One cut
    # off is not finished, whatever the housekeeping would say of it.
    waiting = Turn.objects.filter(chat_session=session, status=Turn.QUEUED).exists()
    if ended == FINISHED and not waiting and (
            (why := _close_if_dead(session)) is not None or (why := _close_if_quiet(leave, session)) is not None):
        leave.stops.pop(sid, None)
        return {"outcome": CLOSED, "why": why, "to": "", "ended": FINISHED}
    target, why, later = _movable(leave, session)
    if target is None:
        if later:
            return {"outcome": WAITING, "why": why, "to": ""}
        _resume_here(leave, session)
        return _refused(why)
    user, source = leave.started_by, leave.runner
    # A transfer turn still waiting to bring it HERE must not follow it on.
    cancel_stale(source, Turn.objects.filter(chat_session=session))
    try:
        with lifecycle.acting(reason=f"emptying {source.name}"):
            _req, moved = transfer_requests.request(
                session=session, runner_value=str(target.pk), user=user,
                brief=(BRIEF.format(source=source.name) if ended == FINISHED else
                       carry_on.brief(source=source.name, turn=cut, question=question)),
                cut_off=ended != FINISHED, cut_off_turn=cut, quiet=ended == FINISHED, **as_whom(leave, session))
    except RuntimeError:
        return None  # a turn started in between: it moves when that one ends
    except (LookupError, ValueError, FileExistsError) as exc:
        _resume_here(leave, session)
        return _refused(str(exc))
    if moved is None:
        _resume_here(leave, session)
        return _refused(f"waiting on an administrator of {target.name} to approve the move")
    leave.stops.pop(sid, None)
    (leave.checks or {}).pop(sid, None)
    # A message pinned to the leaving box (`placement="wait"`) follows the session.
    Turn.objects.filter(chat_session=session, status=Turn.QUEUED,
                        pinned_runner=source).update(pinned_runner=target)
    h = session.handoffs.first()
    note = (h.capture_note if h is not None and h.capture_status != SessionHandoff.PENDING
            else "")
    # Quiet since an earlier move, its work still held by canopy-web: nothing of it was ever on this box, so
    # nothing was packed, copied or started. It only has a new box to start on (`handoff._retarget`).
    reassigned = h is not None and h.parked and h.source_runner_id != source.pk
    return {"outcome": MOVED, "why": note, "to": target.name, "ended": ended, "reassigned": reassigned}


def as_whom(leave: RunnerLeave, session: Session) -> dict:
    """In whose name `session` moves (`transfer_requests.request`'s arguments). Moved by someone who
    cannot read it, the turn on the target runs as its own person, and the move is recorded as
    theirs, emptying this box (`_authority`)."""
    if _authority(leave, session)[0] != EMPTYING:
        return {"initiator": who.for_user(leave.started_by, via="leave", assurance="")}
    owner = _owner(session)
    return {"run_as": owner, "note": f"emptying {leave.runner.name}: moved by its administrator, who cannot read it",
            "initiator": (who.for_user(owner, via="leave", assurance="") if owner is not None
                          else who.system(via="leave"))}


def _refused(why: str, **extra) -> dict:
    return {"outcome": REFUSED, "why": why[:500], "to": "", **extra}


#: `_authority`: the leave's starter may move it as anyone who may (`access.may_move`).
AS_READER = "reader"
#: `_authority`: they may not read it, but they are emptying a box they administer.
EMPTYING = "emptying"


def _authority(leave: RunnerLeave, session: Session) -> tuple[str, str]:
    """Why the leave's starter may move `session`: (`AS_READER` or `EMPTYING`, "") —
    or ("", why not).

    **Moving is not reading.** Whoever administers the box may empty it of every
    session on it, the ones they cannot read included: otherwise no administrator
    could ever empty their own box, and its sessions would die with the machine.
    Such a move shows them nothing of the session (the report counts it without a
    name, its transfer request keeps no brief), lands only on a runner that serves the
    session's own workspace (`_in_its_tree`), runs its next turn as the session's own
    person (`_owner`), never as the mover, and tells that person (`attention_moved`).
    A sensitive conversation and one whose content was deleted still move only with
    someone who may read them."""
    if leave.started_by is None:
        return "", "nobody who started the leave is left to move it"
    return authority(leave.started_by, leave.runner, session)


def authority(user, runner: Runner, session: Session) -> tuple[str, str]:
    """`_authority` for `user` moving `session` off `runner`, without a leave: the rule a
    laptop's usage-cap move (`cap_pause.py`) applies with the laptop's owner."""
    who = getattr(user, "email", "") or "whoever started the leave"
    if access.may_move(user, session):
        return AS_READER, ""
    if access.is_content_deleted(session):
        return "", f"{who} may not move this session: its content was deleted"
    if sensitivity.is_sensitive(session):
        return "", (f"{who} may not move this session: it is a sensitive conversation, which moves "
                    "only with someone who may read it")
    if not harness_runners.can_administer_runner(user, runner):
        return "", (f"{who} may not move this session: they cannot read it and do not "
                    f"administer {runner.name}")
    return EMPTYING, ""


def may_retry_restore(user, h: SessionHandoff) -> str:
    """Why `user`, who may not write in `h`'s session, may still put its snapshot in
    again (`handoff.restore_late`) — "" when they may not.

    A late restore is the rest of a move, so it follows the move's rule (**moving is
    not reading**, `_authority`): the administrator of a box being emptied may retry
    the restore of a handoff the leave made off that box. Only such a handoff: a
    non-reader's retry of any other transfer is refused, as is a sensitive
    conversation's or one whose content was deleted."""
    source = h.source_runner
    if user is None or source is None:
        return ""
    leave = RunnerLeave.objects.filter(runner=source).first()
    if leave is None or (leave.outcomes or {}).get(str(h.session_id), {}).get("outcome") != MOVED:
        return ""
    session = h.session
    if access.is_content_deleted(session) or sensitivity.is_sensitive(session):
        return ""
    if not harness_runners.can_administer_runner(user, source):
        return ""
    return f"emptying {source.name}: restore retried by its administrator, who cannot read it"


def _owner(session: Session):
    """The person a session moved by someone who cannot read it runs as on the
    target, and who is told it moved: whoever started it (None: nobody)."""
    return session.created_by if session.created_by_id else None


def _in_its_tree(session: Session, runner: Runner) -> bool:
    """Does `runner` serve `session`'s workspace (`runner_tenant_slugs`)? A move its
    mover cannot read stays inside the session's own organisation."""
    from apps.harness.routing import runner_tenant_slugs  # noqa: PLC0415 — routing reaches sessions

    return session.workspace_id in runner_tenant_slugs(runner)


def _movable(leave: RunnerLeave, session: Session) -> tuple[Runner | None, str, bool]:
    """Where `session` may go under this leave, or (None, why not, try again later)."""
    authority, why = _authority(leave, session)
    if not authority:
        return None, why, False
    return _target(leave, session, tree_only=authority == EMPTYING)


# ---- past the deadline -----------------------------------------------------------

def _driving(session: Session):
    """The run that drives `session`, newest first: the one executing, or — on a laptop,
    where a run goes terminal as soon as its prompt is typed — the last that did."""
    turns = staleness.driving_turns_of(session).filter(rides_turn__isnull=True, claimed_at__isnull=False)
    return (turns.filter(status__in=list(EXECUTING)).order_by("-created_at").first()
            or turns.order_by("-created_at").first())


def _blocked_on(session: Session) -> str | None:
    """The question a busy session is waiting for a person to answer, when that is all
    it is doing: a subagent still working is work in progress."""
    binding = getattr(session, "runner_binding", None)
    if binding is None or any(a.get("state") == "running" for a in binding.subagents or []
                              if isinstance(a, dict)):
        return None
    return carry_on.question_of(binding)


def _cut_off(leave: RunnerLeave, session: Session) -> dict | None:
    """A turn still drives `session`. None to leave it running: the limit has not run
    out, or it must not be stopped. Otherwise record the stop for `drain` to send
    (`leave.to_cut_off`) and say where it stands."""
    sid, now = str(session.pk), timezone.now()
    stop = leave.stops.get(sid)
    if not stop or not stop.get("asks"):
        question = _blocked_on(session) if not stop else stop.get("question")
        past = leave.deadline is not None and now >= leave.deadline
        if not stop and not past and question is None:
            return None
        if sensitivity.is_sensitive(session):
            return {"outcome": WAITING, "to": "", "why": (
                "a sensitive conversation is never stopped to be moved, because its files are "
                "not carried: it moves when its run ends")}
        target, why, later = _movable(leave, session)
        if target is None:
            return {"outcome": WAITING, "why": why, "to": ""} if later else _refused(why)
        if target.live_status != Runner.ONLINE:
            return {"outcome": WAITING, "to": "", "why": (
                f"its run is not stopped yet: {target.name} is {target.live_status}, so nothing "
                "would carry on with it")}
        if not stop:
            if held := pack_checks.hold(leave, session):
                return {"outcome": WAITING, "to": "", "why": held}
            turn = _driving(session)
            stop = {"turn": str(turn.pk) if turn is not None else "", "asks": 0,
                    **({"question": question} if question is not None else {})}
        stop = {**stop, "first_at": now.isoformat()}
    elif now - dt.datetime.fromisoformat(stop["first_at"]) >= STOP_GIVE_UP:
        return _refused(f"{leave.runner.name} was asked {stop['asks']} times to stop its run and "
                        "has not: the box stays until that run ends or is stopped by hand",
                        unstopped=True)
    elif now - dt.datetime.fromisoformat(stop["asked_at"]) < STOP_RETRY:
        return _stopping(stop)
    stop = {**stop, "asks": stop["asks"] + 1, "asked_at": now.isoformat()}
    leave.stops[sid] = stop
    leave.to_cut_off.append(session)
    return _stopping(stop)


def _stopping(stop: dict) -> dict:
    why = ("it was waiting for a person's answer: being stopped, to move and ask again"
           if "question" in stop else "past the time limit: its run is being stopped, to move and carry on")
    return {"outcome": WAITING, "to": "",
            "why": why + (f" (asked {stop['asks']} times)" if stop["asks"] > 1 else "")}


def _how_it_ended(leave: RunnerLeave, session: Session) -> tuple[Turn | None, str | None, str]:
    """How the work of a session nothing drives any more ended: (the run that was cut
    off, the question it was asking, why it must not move). The first two are None when
    the work finished by itself, whether or not a stop was on its way, or when a person
    stopped it: what they ended is not started again."""
    stop = (leave.stops or {}).get(str(session.pk))
    if not stop:
        # A dialog a laptop's terminal shows outlives the run that raised it.
        question = carry_on.question_of(getattr(session, "runner_binding", None))
        if question is None or sensitivity.is_sensitive(session):
            return None, None, ""
        return _driving(session), question, ""
    turn = Turn.objects.filter(pk=stop["turn"]).first() if stop.get("turn") else None
    if turn is None:
        return None, None, ""
    asked = [e.payload or {} for e in turn.events.filter(kind="cancel_requested")]
    if any(p.get("for") != harness_services.FOR_MOVE for p in asked):
        return None, None, ""
    if asked and turn.status == Turn.DONE:
        return None, None, ""
    if stop.get("asks") and leave.runner.is_reachable and turn.events.filter(
            kind="status", payload__reason="lease_expired").exists():
        return None, None, (f"{leave.runner.name} never reported that its run stopped, so it may still "
                            "be writing files: check it, then start the leave again to move it")
    return turn, stop.get("question"), ""


def _resume_here(leave: RunnerLeave, session: Session) -> None:
    """A session whose run the leave stopped is staying after all: carry on with the
    work on this box. Nothing when its work was not cut off, or a person has stopped it since."""
    stop = leave.stops.pop(str(session.pk), None)
    turn = Turn.objects.filter(pk=stop["turn"]).first() if stop and stop.get("turn") else None
    asked = list(turn.events.filter(kind="cancel_requested").order_by("seq")) if turn is not None else []
    if (not asked or turn.status == Turn.DONE
            or any((e.payload or {}).get("for") != harness_services.FOR_MOVE for e in asked)):
        return
    carry_on.where_it_is(session, source=leave.runner.name, turn=turn, question=stop.get("question"),
                         key=f"{turn.pk.hex}:{stop.get('first_at', '')}",
                         wrote=(person_wrote.wrote_since(session, asked[0].ts, by_mail=True, standing=True)
                                or person_wrote.typed_since(session, asked[0].ts)))


def _close_if_dead(session: Session) -> str | None:
    """Close `session` if the session housekeeping would close it now, through it
    (its rules, its kill switches, its events). Why, or None when it stays open."""
    if housekeeping.is_on(housekeeping.REAPER):
        for row in reaper.reap(session_ids=[session.pk]):
            if row.action == ownership.REAPED:
                return f"closed by the orphan reaper: {row.why}"
    if housekeeping.settle_enabled() and housekeeping.is_on(housekeeping.SETTLE):
        for row in housekeeping.settle(dry_run=False, session_ids=[session.pk]):
            if row.action == ownership.SETTLED:
                return f"closed by the turn-end settle: {row.why}"
    session.refresh_from_db(fields=["status"])
    return "already closed" if session.status == Session.ARCHIVED else None


def quiet_since(leave: RunnerLeave):
    """The activity floor below which a session is closed rather than moved, or None."""
    if leave.close_quiet_after_days is None:
        return None
    return timezone.now() - dt.timedelta(days=leave.close_quiet_after_days)


def _close_if_quiet(leave: RunnerLeave, session: Session) -> str | None:
    """Close `session` when it has been quiet longer than the leave's
    `close_quiet_after_days`, through the reaper's own close (`control.archive_session`:
    its open turns cancelled, the session archived, its history kept). Why, or None."""
    floor = quiet_since(leave)
    if floor is None or blocked.is_unanswered(session):
        return None
    last = (transcript_read.with_activity(Session.objects.filter(pk=session.pk))
            .values_list("_activity", flat=True).first())
    if last is None or last >= floor:
        return None
    control.archive_session(session, by=ownership.REAPER, user=leave.started_by)
    ownership.note_closed(session, leave.started_by)
    return f"closed, not moved: quiet since {last:%Y-%m-%d} (over {leave.close_quiet_after_days} days)"


def _target(leave: RunnerLeave, session: Session, *, tree_only: bool = False
            ) -> tuple[Runner | None, str, bool]:
    """Where `session` goes, or (None, why not, whether to try again later): with
    no runner online to choose from right now, a leave to any runner waits.
    `tree_only`: only a runner that serves the session's workspace (`_in_its_tree`)."""
    if not leave.to_any:
        t = leave.to_runner
        if t is None or t.status == Runner.RETIRED:
            return None, "the runner it was leaving for is gone", False
        if placement._placeable_runner(session, str(t.pk)) is None:
            return None, str(placement._placement_refused(session, str(t.pk),
                                                          f"{t.name} cannot take this session")), False
        if tree_only and not _in_its_tree(session, t):
            return None, (f"{t.name} does not serve this session's organisation, and the "
                          "leave's starter cannot read it"), False
        return t, "", False
    candidates = _candidates(leave, session)
    if not candidates and leave.to_fleet_id:
        return None, (f"no runner of fleet {leave.to_fleet.name} for this tree is online to take "
                      "it right now — it moves when one is"), True
    return pick(session, candidates, tree_only=tree_only, who="its starter")


def pick(session: Session, candidates: list[Runner], *, tree_only: bool = False,
         who: str) -> tuple[Runner | None, str, bool]:
    """The first of `candidates` that can take `session` (its CLI, its sensitive-data
    floor: `placement._placeable_runner`), or (None, why not, whether to try again
    later). `who` names whose runners they are ("its starter", "its owner")."""
    for r in candidates:
        if placement._placeable_runner(session, str(r.pk)) is not None and (
                not tree_only or _in_its_tree(session, r)):
            return r, "", False
    if not candidates:
        return None, (f"no other runner {who} administers is online to take it right "
                      "now — it moves when one is"), True
    first = candidates[0]
    return None, (f"no runner {who} administers can take it — "
                  f"{first.name}: {placement._placement_refused(session, str(first.pk), 'refused')}"), False


def _candidates(leave: RunnerLeave, session: Session) -> list[Runner]:
    """For a leave to any runner: the online runners its starter may move onto
    without asking, best first — another member of the same fleet, then the
    session's agent's runner order, then the same kind of box, then by name."""
    return candidates(leave.runner, leave.started_by, session, to_fleet=leave.to_fleet)


def candidates(source: Runner, user, session: Session, *, to_fleet=None,
               same_kind_first: bool = True) -> list[Runner]:
    """`_candidates` without a leave: the online runners `user` may move `session` onto
    off `source` without asking anyone. `same_kind_first=False` drops the preference for
    a box like `source` (a capped laptop's sessions should not prefer another laptop)."""
    rows = [r for r in (Runner.objects.exclude(status=Runner.RETIRED).exclude(kind=Runner.COMPUTER)
                        .exclude(pk=source.pk).filter(owner__isnull=False, leave__isnull=True)
                        .select_related("owner", "fleet"))
            if r.live_status == Runner.ONLINE and not r.directed_only()
            and (r.fleet_id is None or r.power == Runner.POWER_ON)]
    if to_fleet is not None:
        from apps.harness import fleet_retire  # noqa: PLC0415 — fleet_retire reaches fleets

        try:
            holder = fleet_retire.holder_for(to_fleet, source)
        except fleet_retire.RetireRefusedError:
            return []  # the fleet no longer serves the tree: nothing to move onto
        rows = [r for r in rows if fleet_retire.serves_tree_of(r, holder)]
    mine = harness_runners.administered_runner_ids(user, rows)
    rows = [r for r in rows if r.pk in mine or (source.owner_id and r.owner_id == source.owner_id)]
    ranks: dict = {}
    if session.agent_id:
        for runner_id, rank in (RunnerAssignment.objects.filter(agent_id=session.agent_id, enabled=True)
                                .values_list("runner_id", "rank")):
            ranks[runner_id] = min(rank, ranks.get(runner_id, rank))

    def key(r: Runner):
        return (not (source.fleet_id and r.fleet_id == source.fleet_id),
                ranks.get(r.pk, 1 << 16), same_kind_first and r.kind != source.kind, r.name)

    return sorted(rows, key=key)


# ---- the two hooks ---------------------------------------------------------------

def after_turn(turn_id) -> None:
    """A turn ended: if its box is leaving, move its session now. Never raises."""
    try:
        turn = (Turn.objects.filter(pk=turn_id)
                .only("claimed_by_id", "chat_session_id", "canopy_session_id").first())
        # Both: a mail turn names its thread's anchor session and worked in another.
        sids = {turn.chat_session_id, turn.canopy_session_id} - {None} if turn else None
        if not sids or not turn.claimed_by_id:
            return
        if not RunnerLeave.objects.filter(runner_id=turn.claimed_by_id).exists():
            return
        drain(turn.claimed_by_id, session_ids=sids)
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
    on_box = {str(pk): s for pk, s in ((s.pk, s) for s in open_sessions(runner)
                                       .select_related("runner_binding__runner"))}
    sessions = []
    for sid, s in on_box.items():
        o = outcomes.get(sid) or {}
        if o.get("outcome") == REFUSED:
            sessions.append({"session_id": sid, "state": REFUSED, "why": o.get("why") or "", "to": ""})
        else:
            sessions.append({"session_id": sid, "state": WAITING,
                             "why": o.get("why") or ("its run is still going: it moves when that ends"
                                                     if placement.busy_reason(s) else "it moves next"), "to": ""})
    for sid, o in outcomes.items():
        if o.get("outcome") in (MOVED, CLOSED) and sid not in on_box:
            sessions.append({"session_id": sid, "state": o["outcome"], "why": o.get("why") or "",
                             "to": o.get("to") or "", "ended": o.get("ended") or FINISHED,
                             "reassigned": bool(o.get("reassigned"))})
    ended = {k: sum(1 for x in sessions if x.get("ended") == k) for k in (FINISHED, STOPPED, ASKING)}
    count = {k: sum(1 for x in sessions if x["state"] == k) for k in (WAITING, MOVED, CLOSED, REFUSED)}
    executing = Turn.objects.filter(claimed_by=runner, status__in=list(EXECUTING)).count()
    owed, left = owes(runner)
    pinned = (Turn.objects.filter(status=Turn.QUEUED, pinned_runner=runner)
              .exclude(chat_session_id__in=leave.staying_session_ids()).count())
    unseen, held = len(closed_work.to_look_at(leave)), closed_work.held_left(leave)
    done = not (count[WAITING] or count[REFUSED] or executing or owed or left or pinned or unseen or held)
    return {
        "runner": runner.name, "leaving": True,
        "to_runner": leave.to_runner.name if leave.to_runner_id else "",
        "to_any": leave.to_any,
        "to_fleet": leave.to_fleet.name if leave.to_fleet_id else "",
        "close_quiet_after_days": leave.close_quiet_after_days,
        "started_by": getattr(leave.started_by, "email", "") or "",
        "started_at": leave.started_at, "note": leave.note,
        "last_drained_at": leave.last_drained_at,
        "time_limit_minutes": leave.time_limit_minutes, "deadline": leave.deadline,
        "finished": ended[FINISHED], "stopped": ended[STOPPED], "asking": ended[ASKING],
        "remaining": count[WAITING], "moved": count[MOVED], "closed": count[CLOSED],
        "refused": count[REFUSED], "executing": executing, "handoffs_owed": owed,
        "work_left": left, "pinned_turns": pinned, "closed_to_check": unseen, "held_left": held, "done": done,
        "summary": _summary(leave, count, ended, executing, owed, left, pinned, unseen, held),
        "sessions": sessions,
    }


def owes(runner) -> tuple[int, list[dict]]:
    """What `runner` still owes as a transfer's source, whenever that transfer began:
    (handoffs it has yet to pack or close, tasks that hold work no move carried).
    Either keeps the box from being done: terminating it would lose the only copy. Work that
    canopy-web holds whole (`handoff.held_here_q`) is not the only copy, so it keeps none. Nor
    does a closed session's past its time (`closed_work.HOLD_FOR`)."""
    # A task the same session came back into is its live conversation, not work left
    # behind: nothing is owed for it (`handoff.settle_superseded`).
    rows = (SessionHandoff.objects.filter(source_runner=runner).exclude(handoff.bound_task_q(same_session=True))
            .exclude(closed_work.expired_q()))
    owed = rows.filter(Q(settled_at__isnull=True) | Q(close_status=SessionHandoff.PENDING)).count()
    # The handoff's id (no content) is what its retry takes (`may_retry_restore`).
    left = [{"session_id": str(h.session_id), "handoff_id": str(h.pk), "why": h.close_error,
             "fetching": handoff.fetching_late_clones(h), **handoff.sizes(h)}
            for h in (rows.filter(close_status=SessionHandoff.KEPT)
                      .exclude(pk__in=SessionHandoff.objects.filter(handoff.held_here_q()).values("pk")))]
    return owed, left


def _summary(leave: RunnerLeave, count: dict, ended: dict, executing: int, owed: int, left: list,
             pinned: int, unseen: int = 0, held: list | None = None) -> str:
    blockers = []
    if count[WAITING]:
        when = ("each moves when its turn ends" if leave.deadline is None else
                "past the time limit: what still runs is being stopped"
                if timezone.now() >= leave.deadline else
                f"each moves when its turn ends, or is stopped at {leave.deadline:%Y-%m-%d %H:%M} UTC")
        blockers.append(f"{count[WAITING]} session(s) still to move ({when})")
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
    if unseen:
        blockers.append(f"{unseen} closed session(s) here still to check for work that was never pushed")
    if held:
        blockers.append(f"{len(held)} item(s) in agents' held folders that no session here put there "
                        f"(the box is kept for them until {leave.started_at + closed_work.HOLD_FOR:%Y-%m-%d %H:%M} UTC)")
    if pinned:
        blockers.append(f"{pinned} queued turn(s) still pinned to this box (released on the "
                        "next drain)")
    tally = f"{count[MOVED]} moved, {count[CLOSED]} closed"
    if ended[STOPPED] or ended[ASKING]:
        tally += (f" ({ended[FINISHED]} finished by themselves, {ended[STOPPED]} stopped, "
                  f"{ended[ASKING]} waiting for an answer)")
    if not blockers:
        return f"Nothing remains: {tally}. The box can be terminated."
    return f"Leaving — {tally}; " + "; ".join(blockers) + "."

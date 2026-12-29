"""Transfer requests: a move of a session onto another runner, decided by that runner's
administrator, then carried out by `placement.transfer_session`.

`transfer_session` already does the hard part (re-point the binding, open a new
transcript epoch, hand the cold session a brief). What it never asks is whose
box the session lands on. That matters when a colleague runs an agent on their
own laptop: a transfer spends their machine and Claude subscription. So a move onto a box the
requester does not administer becomes a REQUEST, and the box's administrator
(`can_administer_runner`: its owner, or someone they granted) approves it. A move
between two boxes of the SAME owner never asks.

There is ONE way in: `POST /{id}/transfer` calls `request()`, which either moves
now or opens the request. One operation, one name.

A move that needs nobody's yes still cannot happen while a turn runs, and an agent
asked in chat to move that very chat always asks from inside one. Its ask is kept
(`AFTER_TURN`) and made when the turn ends (`after_turn`, called by the harness's
close of the turn; `tick` is the backstop), with every right checked again then. Stop
drops it (`stopped`), and the person whose chat it is may cancel it. A move that was not
made says so in the chat, with the reason, until a person writes again (`shown_in_chat`).

Notifications ride `transfer_request_changed` (fired after commit), so this framework
module never imports Slack or push; their receivers post to the session's Slack
thread and ping the approvers.
"""
from __future__ import annotations

import datetime as dt
import logging
import uuid

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.dispatch import Signal, receiver
from django.utils import timezone

from apps.harness import initiator as who
from apps.harness import runners
from apps.harness.models import Runner, RunnerAdmin, Turn

from . import access, control, person_wrote, placement
from .models import Session, TransferRequest

logger = logging.getLogger(__name__)

#: Fired after commit with `request=<TransferRequest>` whenever one is created or
#: decided. Receivers must never raise into the caller.
transfer_request_changed = Signal()

#: A request nobody answered in this long is dead: the session has moved on, and
#: approving it a day later would yank a conversation out from under whoever is in it.
TTL = dt.timedelta(hours=24)


def resolve_runner(value: str) -> Runner | None:
    """A runner by id or, for a person typing into an MCP client, by name."""
    value = (value or "").strip()
    qs = Runner.objects.exclude(status=Runner.RETIRED).exclude(kind=Runner.COMPUTER)
    try:
        return qs.filter(pk=uuid.UUID(value)).first()
    except ValueError:
        return qs.filter(name=value).first()


def approvers(runner: Runner) -> list:
    """Everyone who may say yes for this box: its owner and its admin grantees."""
    users = [runner.owner] if runner.owner_id else []
    users += [a.user for a in RunnerAdmin.objects.filter(runner=runner).select_related("user")]
    return list({u.pk: u for u in users}.values())


def _fire(req: TransferRequest) -> None:
    transaction.on_commit(lambda: transfer_request_changed.send(sender=TransferRequest, request=req))


def _expire_if_stale(req: TransferRequest) -> bool:
    if req.status in TransferRequest.OPEN and timezone.now() - req.created_at > TTL:
        note = "expired unanswered" if req.status == TransferRequest.PENDING else "its turn did not end in a day"
        kept = req.status == TransferRequest.AFTER_TURN
        req.status, req.decided_at, req.note = TransferRequest.EXPIRED, timezone.now(), note
        req.save(update_fields=["status", "decided_at", "note"])
        if kept:
            _fire(req)   # nobody was asked, so nobody else would say it
        return True
    return False


def _same_owner(binding, target: Runner) -> bool:
    return (binding.runner_id is not None and binding.runner.owner_id is not None
            and binding.runner.owner_id == target.owner_id)


def _transfer(req: TransferRequest, user, initiator):
    """Carry it out. RuntimeError (a turn is executing) propagates — the caller
    keeps the request pending and says to stop the session first."""
    return placement.transfer_session(
        session=req.session, placement=str(req.to_runner_id), brief=req.brief, user=user,
        initiator=initiator, cli=req.cli,
    )


#: `request(run_as=…)` left out: the turn runs as the requester.
REQUESTER = object()


def request(*, session: Session, runner_value: str, brief: str, user, initiator=None,
            cli: str = "", cut_off: bool = False, cut_off_turn=None, run_as=REQUESTER,
            note: str = "", quiet: bool = False, closed: bool = False, wait: bool = False):
    """Ask to move `session` onto `runner_value`. Returns (request, transfer|None).

    A requester who administers the target is not asking anyone: the move runs now
    and the row is written APPROVED. Everyone else gets a PENDING row and the
    target's administrators are told. Raises ValueError for a target the session
    could never run on (the same `_placeable_runner` gate a transfer applies, so a
    request can't wait a day for an approval that would then fail), LookupError for
    a session with nothing on a box, RuntimeError while a turn executes on the
    immediate path, and FileExistsError when a request is already open. `cli`
    continues it on another agent CLI (`placement.transfer_session`). `cut_off` and
    `cut_off_turn` are that function's, for a move made at once only (the leave's).

    `run_as` (the leave's, for a session `user` may not read): the person the turn on
    the target runs as, or None for nobody; `user` stays the one who moved it. The
    row then keeps no brief and is marked `mover_cannot_read`. `note` replaces the
    row's default note. `quiet` (a machine being emptied): `placement.transfer_session`'s.
    `closed`: likewise, for a session that is closed and stays so.

    `wait`: a move that would be made at once but for a running turn is kept as an
    `AFTER_TURN` row instead of raising RuntimeError, replacing one kept before.
    """
    cli = cli if cli and cli != session.cli else ""
    if (refused := placement.cli_switch_refusal(session, cli)) is not None:
        raise ValueError(refused)
    target = resolve_runner(runner_value)
    if target is None or placement._placeable_runner(session, str(target.id), cli=cli) is None:
        raise placement._placement_refused(
            session, str(target.id) if target else runner_value, "unknown runner for transfer",
            cli=cli)
    if session.status != Session.ACTIVE and not closed:
        raise ValueError("cannot transfer an archived session")
    binding = getattr(session, "runner_binding", None)
    if binding is None:
        raise LookupError("session has no runner binding to move")
    if binding.runner_id == target.id:
        raise ValueError(f"session is already on '{target.name}'")
    for stale in TransferRequest.objects.filter(session=session, status__in=TransferRequest.OPEN):
        _expire_if_stale(stale)

    # No one to ask when the requester already administers the target, or when the
    # move stays inside one owner's boxes (two macOS accounts of the same person —
    # ada's user-switch): the machine and subscription spent are the same owner's.
    same_owner = _same_owner(binding, target)
    unread = run_as is not REQUESTER
    if unread and not (same_owner or runners.can_administer_runner(user, target)):
        raise ValueError(f"{target.name} is not a runner the mover administers")
    if same_owner or runners.can_administer_runner(user, target):
        from_runner = binding.runner
        if wait and placement.busy_reason(session):
            return _keep(session, target, from_runner, brief=brief, user=user, cli=cli), None
        binding_after, turn = placement.transfer_session(
            session=session, placement=str(target.id), brief=brief,
            user=run_as if unread else user, mover=user if unread else None,
            initiator=initiator, cli=cli, cut_off=cut_off, cut_off_turn=cut_off_turn,
            quiet=quiet, closed=closed)
        req = TransferRequest.objects.create(
            session=session, to_runner=target, from_runner=from_runner, requested_by=user,
            brief="" if unread else brief, cli=cli, status=TransferRequest.APPROVED,
            decided_by=user, decided_at=timezone.now(), turn_id=turn.id if turn else None,
            mover_cannot_read=unread,
            note=(note or ("same owner on both runners — no approval needed" if same_owner
                           else "requester administers the target — no approval needed"))[:300],
        )
        _drop_kept(session, "moved before its turn ended")
        _fire(req)
        return req, (binding_after, turn)

    try:
        with transaction.atomic():
            req = TransferRequest.objects.create(
                session=session, to_runner=target, from_runner=binding.runner,
                requested_by=user, brief=brief, cli=cli,
            )
    except IntegrityError:
        raise FileExistsError("this session already has a transfer request waiting — "
                              "cancel it or wait for an answer")
    _fire(req)
    return req, None


def _drop_kept(session: Session, note: str) -> None:
    TransferRequest.objects.filter(session=session, status=TransferRequest.AFTER_TURN).update(
        status=TransferRequest.CANCELLED, decided_at=timezone.now(), note=note)


def _keep(session: Session, target: Runner, from_runner, *, brief: str, user, cli: str) -> TransferRequest:
    """Keep a move for when the running turn ends. The last one asked for is the one made."""
    try:
        with transaction.atomic():
            _drop_kept(session, "another move was asked for")
            req = TransferRequest.objects.create(
                session=session, to_runner=target, from_runner=from_runner, requested_by=user, brief=brief, cli=cli,
                status=TransferRequest.AFTER_TURN)
            ring(session.pk)
            # The turn may have ended since `busy_reason` looked.
            transaction.on_commit(lambda: carry_out_kept(req.pk))
    except IntegrityError:
        raise FileExistsError("this session already has a transfer request waiting — "
                              "cancel it or wait for an answer") from None
    return req


def carry_out_kept(request_id) -> bool:
    """Make one kept move if nothing runs in its session now. Whether it moved.

    Whoever asked must still be allowed to: their right to move the session and the
    target's administration are read again here. One that can no longer be made is
    cancelled, saying why."""
    with transaction.atomic():
        req = (TransferRequest.objects.select_for_update(skip_locked=True, of=("self",))
               .select_related("session", "to_runner", "requested_by")
               .filter(pk=request_id, status=TransferRequest.AFTER_TURN).first())
        if req is None:
            return False
        if _expire_if_stale(req):
            return False
        session, user, turn = req.session, req.requested_by, None
        binding = getattr(session, "runner_binding", None)
        why = ""
        if user is None or not user.is_active or not access.may_move(user, session):
            why = "whoever asked may no longer move this session"
        elif binding is None:
            why = "the session is on no machine any more"
        elif not (_same_owner(binding, req.to_runner) or runners.can_administer_runner(user, req.to_runner)):
            why = f"{req.to_runner.name} now needs its administrator's yes: ask for the move again"
        else:
            try:
                with transaction.atomic():
                    _binding, turn = _transfer(req, user, who.for_user(user, via="transfer", assurance=""))
            except RuntimeError:  # still at work: the next turn end or tick
                return False
            except (ValueError, LookupError) as exc:
                why = str(exc) if not isinstance(exc, KeyError | IndexError) else ""
                why = why or "something went wrong while moving it: ask for the move again"
            except Exception:  # noqa: BLE001 — said in the chat, or the person waits for a move that never comes
                logger.exception("transfer: the kept move %s failed", req.pk)
                why = "something went wrong while moving it: ask for the move again"
        req.status = TransferRequest.CANCELLED if why else TransferRequest.APPROVED
        req.note = (why or "asked for during a turn, made when it ended")[:300]
        req.decided_by, req.decided_at = (None if why else user), timezone.now()
        req.turn_id = turn.id if turn else None
        req.save(update_fields=["status", "note", "decided_by", "decided_at", "turn_id"])
        _fire(req)
        return not why


def after_turn(turn_id) -> None:
    """A turn ended: make the move kept for its session. Never raises."""
    try:
        turn = Turn.objects.filter(pk=turn_id).only("chat_session_id", "canopy_session_id").first()
        sids = {turn.chat_session_id, turn.canopy_session_id} - {None} if turn else set()
        _carry_out_all(TransferRequest.objects.filter(session__in=sids))
    except Exception:  # noqa: BLE001 — a move is never worth a failed close
        logger.exception("transfer: the move kept for turn %s failed", turn_id)


def tick() -> int:
    """The off-request clock's job: every kept move whose session has gone quiet (its box
    may report the session at work a little past the turn's end). How many moved."""
    return _carry_out_all(TransferRequest.objects.all())


def _carry_out_all(rows) -> int:
    n = 0
    for pk in list(rows.filter(status=TransferRequest.AFTER_TURN).values_list("pk", flat=True)):
        try:
            n += carry_out_kept(pk)
        except Exception:  # noqa: BLE001 — one session must not stop the rest
            logger.exception("transfer: could not make the kept move %s", pk)
    return n


def visible_to(user):
    """Requests this person can see: ones they asked for, and ones waiting on a
    box they administer."""
    administered = Q(to_runner__owner=user) | Q(to_runner__admins__user=user)
    return (TransferRequest.objects.filter(Q(requested_by=user) | administered)
            .select_related("session", "session__agent", "to_runner", "from_runner",
                            "requested_by", "decided_by")
            .distinct())


def approve(*, req: TransferRequest, user, initiator=None):
    """Approve and carry out. Admin is re-checked HERE, at decision time — a grant
    revoked since the request was made must not still be honoured."""
    if not runners.can_administer_runner(user, req.to_runner):
        raise PermissionError(f"you don't administer runner '{req.to_runner.name}'")
    if _expire_if_stale(req):
        raise ValueError("this request expired unanswered — ask again")
    if req.status != TransferRequest.PENDING:
        raise ValueError(f"this request is already {req.status}")
    binding, turn = _transfer(req, user, initiator)
    req.status, req.decided_by, req.decided_at, req.turn_id = (
        TransferRequest.APPROVED, user, timezone.now(), turn.id if turn else None)
    req.save(update_fields=["status", "decided_by", "decided_at", "turn_id"])
    _fire(req)
    return binding, turn


def decline(*, req: TransferRequest, user, note: str = ""):
    if not runners.can_administer_runner(user, req.to_runner):
        raise PermissionError(f"you don't administer runner '{req.to_runner.name}'")
    return _close(req, user, TransferRequest.DECLINED, note)


def may_cancel(user, req: TransferRequest) -> bool:
    """Whoever asked; and, for a move kept until a turn ends, the person whose chat it is (an agent asks for those,
    on its own login) while they may still write in it."""
    if not getattr(user, "is_authenticated", False):
        return False
    return req.requested_by_id == user.pk or (
        req.status == TransferRequest.AFTER_TURN and access.owns_words(user, req.session)
        and access.can_write(user, req.session))


def cancel(*, req: TransferRequest, user):
    if not may_cancel(user, req):
        raise PermissionError("only the person who asked can cancel a transfer request")
    return _close(req, user, TransferRequest.CANCELLED, f"cancelled by {control.person_name(user)}")


def stopped(session: Session, *, user=None, by: str = "") -> int:
    """Somebody pressed Stop: a move kept for the end of this turn is not made. How many were dropped."""
    n = 0
    with transaction.atomic():
        for req in (TransferRequest.objects.select_for_update(of=("self",)).select_related("session", "to_runner")
                    .filter(session=session, status=TransferRequest.AFTER_TURN)):
            req.status, req.decided_at = TransferRequest.CANCELLED, timezone.now()
            req.decided_by = user if getattr(user, "pk", None) else None
            req.note = f"stopped by {by}"[:300] if by else "the conversation was stopped"
            req.save(update_fields=["status", "decided_by", "decided_at", "note"])
            _fire(req)
            n += 1
    return n


_NOT_MADE = (TransferRequest.DECLINED, TransferRequest.CANCELLED, TransferRequest.EXPIRED)


def _newest(session_id) -> TransferRequest | None:
    return (TransferRequest.objects.filter(session_id=session_id).select_related("session", "to_runner")
            .order_by("-created_at").first())


def newest_was_not_made(session_id) -> bool:
    status = (TransferRequest.objects.filter(session_id=session_id).order_by("-created_at")
              .values_list("status", flat=True).first())
    return status in _NOT_MADE


def shown_in_chat(session: Session, user) -> dict | None:
    """What the chat says about moving: that a move waits for this answer to end (and whether `user` may cancel it),
    or that the last one asked for was not made, and why, until a person writes again. None otherwise."""
    req = _newest(session.pk)
    if req is None:
        return None
    to = req.to_runner.name
    if req.status == TransferRequest.AFTER_TURN:
        return {"state": "waiting", "text": f"This conversation moves to {to} when this answer is finished.",
                "request_id": req.pk, "can_cancel": may_cancel(user, req)}
    if req.status not in _NOT_MADE or person_wrote.wrote_since(session, req.decided_at):
        return None
    note = req.note
    if req.status == TransferRequest.DECLINED and req.requested_by_id != user.pk:
        note = "its administrator declined"   # what they wrote is for whoever asked
    why = f": {note.rstrip('.')}" if note else ""
    return {"state": "not_moved", "text": f"This conversation was not moved to {to}{why}.",
            "request_id": req.pk, "can_cancel": False}


def ring(session_id) -> None:
    """Tell open chats to read `shown_in_chat` again."""
    from apps.realtime.groups import publish, session_group  # noqa: PLC0415 — only this doorbell needs it

    transaction.on_commit(lambda: publish(session_group(session_id), {"type": "session.move"}))


@receiver(transfer_request_changed, dispatch_uid="canopy_sessions_move_in_chat")
def _ring_chat(sender, request, **kwargs) -> None:
    ring(request.session_id)


def _close(req: TransferRequest, user, status: str, note: str):
    if _expire_if_stale(req):
        raise ValueError("this request already expired")
    with transaction.atomic():
        # A kept move may be under way on the clock: what it became counts, not what was read.
        now = TransferRequest.objects.select_for_update().values_list("status", flat=True).get(pk=req.pk)
        if now not in TransferRequest.OPEN:
            raise ValueError(f"this request is already {now}")
        req.status, req.decided_by, req.decided_at, req.note = status, user, timezone.now(), note[:300]
        req.save(update_fields=["status", "decided_by", "decided_at", "note"])
        _fire(req)
    return req

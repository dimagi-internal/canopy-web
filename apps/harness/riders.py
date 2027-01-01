"""A rider (`Turn.rides_turn`) its box never reported delivered.

A follow-up is claimed into the running turn first and put in after, so the turn can end, or its box die, in
between. The message then goes back in the queue as itself, unless a person stopped it with the turn. The box may
have put it in all the same and only its report be missing; that report can still arrive, and takes the message
out of the queue again before it is answered twice (`delivered_late`).

A message an agent marked as needed before the turn ends (`rider_standing.marked`) goes back in the queue also when its
agent was given it and that turn then died: nobody can tell whether it was acted on, and lost is worse than said twice.
"""
from __future__ import annotations

import datetime as dt

from django.db import transaction
from django.utils import timezone

from .ledger import append_events
from .models import Turn, TurnEvent
from .requeue import back_in_queue
from .routing import EXECUTING
from .turn_agent_tokens import revoke_for_turn

#: `cancel_requested`'s `for`: canopy stopped the turn to move its session (`services.cancel_turn`).
FOR_MOVE = "move"
#: `origin_ref` key of a message queued again as undelivered: the claim that was to deliver it. Server-written.
UNREPORTED = "unreported_rider"


def undelivered(rider: Turn) -> bool:
    """Both runners report a rider started before or as the agent gets it, so one still CLAIMED was never put in."""
    return rider.status == Turn.CLAIMED and not rider.session_key


def to_say_again(rider: Turn) -> bool:
    """Whether `rider` is queued again when the turn it rode is over without having ended well."""
    from .rider_standing import marked  # noqa: PLC0415 — cycle: rider_standing -> turn_asker -> routing -> this

    return undelivered(rider) or marked(rider)


def stopped(rider: Turn, holder: Turn, status: str = "") -> bool:
    """Whether a person's stop of `holder`, ending as `status`, was for `rider` too. Not canopy's own cut-off to
    move the session, whose work carries on, nor a stop from before the message was sent. A turn its box ended
    cancelled with no request on record was stopped at the box."""
    asked = list(TurnEvent.objects.filter(turn_id__in=[rider.pk, holder.pk], kind="cancel_requested")
                 .values_list("payload", "ts"))
    if not asked:
        return (status or holder.status) == Turn.CANCELLED
    return any((payload or {}).get("for") != FOR_MOVE and ts >= rider.created_at for payload, ts in asked)


def queue_again(rider: Turn, holder: Turn, **where) -> bool:
    """Put `rider` back in the queue (`to_say_again`). False when it moved on meanwhile (or missed `where`)."""
    missed = undelivered(rider)
    claim = {"runner": str(rider.claimed_by_id), "claimed_at": rider.claimed_at.isoformat(),
             "rode": str(holder.pk)} if missed and rider.claimed_at and rider.claimed_by_id else None
    ref = {**(rider.origin_ref or {}), **({UNREPORTED: claim} if claim else {})}
    with transaction.atomic():   # nobody claims it before its logins are revoked
        queued = Turn.objects.filter(
            pk=rider.pk, status=rider.status, session_key=rider.session_key, rides_turn=holder,
            claimed_at=rider.claimed_at, **where,
        ).update(**back_in_queue(rides_turn=None, origin_ref=ref, session_key=""))
        if queued:
            revoke_for_turn(rider.pk)
    if queued:
        rider.refresh_from_db()
        append_events(rider, [{"kind": "status", "payload": {
            "status": Turn.QUEUED, "detail": ("the running turn ended before this reached it" if missed else
                                              "the running turn died after this reached it, so it is said again")}}])
    return bool(queued)


def queue_undelivered(holder: Turn, status: str = "") -> None:
    """`holder` is over (as `status`, default its own): queue again what never reached it, or reached it for nothing
    (`to_say_again`), and nobody stopped."""
    done = (status or holder.status) == Turn.DONE
    for rider in Turn.objects.filter(rides_turn=holder, status__in=EXECUTING).select_related("initiator_user"):
        if (undelivered(rider) if done else to_say_again(rider)) and not stopped(rider, holder, status):
            queue_again(rider, holder)


def late_claim(turn: Turn, claimed_at: dt.datetime) -> dict | None:
    """The claim `turn` was queued again from as undelivered, when that is the one made at `claimed_at`."""
    claim = (turn.origin_ref or {}).get(UNREPORTED) or {}
    return claim if claim.get("claimed_at") == claimed_at.astimezone(dt.UTC).isoformat() else None


def delivered_late(turn: Turn, claimed_at: dt.datetime) -> bool:
    """The box that claimed `turn` as a rider at `claimed_at` says, after it was queued again, that the agent had
    it. It is that rider again, and ends with the turn it rode. False (and nothing written) once it was claimed
    again, or when the turn it rode has been queued again itself: that run's work, this message's too, is redone."""
    claim, claimed_at = late_claim(turn, claimed_at), claimed_at.astimezone(dt.UTC)
    if claim is None:
        return False
    with transaction.atomic():
        # The holder first, as the claim locks them: it cannot end unseen between here and the commit.
        holder = Turn.objects.select_for_update(of=("self",)).filter(pk=claim["rode"]).first()
        if (holder is None or holder.claimed_at is None or holder.claimed_at > claimed_at
                or str(holder.claimed_by_id) != claim["runner"]):
            return False
        ref = {k: v for k, v in (turn.origin_ref or {}).items() if k != UNREPORTED}
        now = timezone.now()
        if not Turn.objects.filter(pk=turn.pk, status=Turn.QUEUED).update(
                status=Turn.RUNNING, claimed_by_id=holder.claimed_by_id, claimed_at=claimed_at, started_at=now,
                lease_expires_at=holder.lease_expires_at, cli=holder.cli, rides_turn=holder, origin_ref=ref):
            return False
    turn.refresh_from_db()
    append_events(turn, [{"kind": "status", "payload": {
        "status": Turn.RUNNING, "detail": "its runner reported late that the agent had it"}}])
    if holder.status not in EXECUTING:
        from .turn_close import close_riders  # noqa: PLC0415 — cycle: turn_close -> this

        close_riders(holder)
        turn.refresh_from_db()
    return True

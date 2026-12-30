"""What a person's own message ends: a turn canopy queued to carry on from the usage limit, and the line saying a
move was not made.

After a usage limit cuts a run, canopy queues one turn that carries on with it (`carry_on.AFTER_CAP`). It may wait
hours for the reset. Whoever writes in the meantime ("never mind", or something else) has said what happens next: the
agent answers them with the whole conversation in hand, and nothing starts the old work behind their back.
"""
from __future__ import annotations

import datetime as dt
import logging

from django.db import transaction
from django.db.models import Q
from django.dispatch import receiver
from django.utils import timezone

from apps.admission.evaluate import REJECTED_PREFIX
from apps.agents.refusals import REFUSED_NOTE_PREFIX
from apps.harness import initiator as who
from apps.harness.models import Turn
from apps.harness.services import CONTINUES
from apps.harness.signals import session_turn_enqueued

from . import staleness
from .models import Session, SessionHandoff

logger = logging.getLogger(__name__)

#: `origin_ref` keys of a turn that canopy itself started, whoever it runs as.
_CANOPYS = ("transfer_from", CONTINUES, "trigger_id", "schedule_id")


def written_at(message) -> dt.datetime:
    """When a transcript line was written: the time its record carries (`canopy_transcript.record_flags`), else when it
    reached canopy, which can be days later. Never later than that."""
    content = message.content if isinstance(message.content, dict) else {}
    record = content.get("record")
    try:
        at = dt.datetime.fromisoformat(record["at"])
    except (TypeError, KeyError, ValueError):
        return message.created_at
    return min(at if at.tzinfo else at.replace(tzinfo=dt.UTC), message.created_at)


def _somebody_wrote_q() -> Q:
    """A turn by which a person (or a contact) wrote. Not one refused as it came in (they may not have the agent work
    for them): it says nothing about the work of those who may."""
    refused = Q(result_note__startswith=REFUSED_NOTE_PREFIX) | Q(result_note__startswith=REJECTED_PREFIX)
    return (staleness.person_turn_q() | Q(initiator_kind=who.CONTACT)) & ~(
        refused & Q(status=Turn.CANCELLED, claimed_at__isnull=True))


def messages_since(session: Session, since: dt.datetime, *, by_mail: bool = False):
    """The turns by which a person (or a contact) wrote in `session` after `since`. `by_mail`: also those of a person
    in the mail thread it works for. A contact's there is not about it: theirs has a session of its own."""
    rows = staleness.driving_turns_of(session)
    if by_mail:
        threads = Turn.objects.filter(canopy_session=session, chat_session__isnull=False).values("chat_session_id")
        rows = rows | Turn.objects.filter(chat_session_id__in=threads, initiator_kind=who.USER)
    rows = rows.filter(_somebody_wrote_q(), created_at__gt=since, rides_turn__isnull=True)
    return [t for t in rows if not any((t.origin_ref or {}).get(k) for k in _CANOPYS)]


def withdraw_carry_on(session: Session, *, before: dt.datetime, by: str = "") -> int:
    """Withdraw what was queued before `before` to carry on after a usage limit. How many were."""
    from . import carry_on, handoff  # noqa: PLC0415 — both reach send, whose importers reach this module

    from apps.harness.turn_close import close_turn  # noqa: PLC0415 — cycle: turn_close -> services

    n = 0
    for turn in Turn.objects.filter(chat_session=session, status=Turn.QUEUED, created_at__lt=before,
                                    **{f"origin_ref__{carry_on.AFTER_CAP}": True}):
        # A moved session's turn also brings its files over: it still runs, and only reports.
        n += bool(handoff.report_instead(turn) or close_turn(
            turn, Turn.CANCELLED, "withdrawn: a person has written since", from_states=[Turn.QUEUED],
            event={"by": by} if by else {}))
    return n


def typed_since(session: Session, since: dt.datetime) -> bool:
    """Did a person type in the terminal after `since`, by a line that says when it was written?"""
    return any(_says_when(m) and written_at(m) > since for m in session.messages.filter(
        typed=True, source_turn_id__isnull=True, created_at__gt=since))


def stop_carry_on(session: Session) -> int:
    """Somebody pressed Stop while the session was still on its way to another machine, so no turn waits yet: it
    arrives, and does not carry on. How many moves."""
    from . import carry_on  # noqa: PLC0415 — as above

    moving = SessionHandoff.objects.filter(session=session, settled_at__isnull=True, carry_on=True)
    n = moving.filter(initiator__via="cap_pause").update(carry_on=False, brief=carry_on.WITHDRAWN_BRIEF)
    with transaction.atomic():
        for h in moving.select_for_update(of=("self",)).select_related("target_runner"):
            carry_on.withdraw(h)
            h.save(update_fields=["carry_on", "quiet", "brief"])
            n += 1
    return n


def _says_when(message) -> bool:
    record = message.content.get("record") if isinstance(message.content, dict) else None
    return isinstance(record, dict) and bool(record.get("at"))


def typed_in_the_terminal(session: Session, turn_indices) -> None:
    """Lines a person typed straight into the terminal have arrived. Never raises."""
    try:
        with transaction.atomic():
            lines = list(session.messages.filter(turn_index__in=list(turn_indices), typed=True,
                                                 source_turn_id__isnull=True))
            # A line whose own time is not known may be an old one that was uploaded late.
            known = [written_at(m) for m in lines if _says_when(m)]
            if known:
                withdraw_carry_on(session, before=max(known))
    except Exception:  # noqa: BLE001 — a transcript row is never refused over this
        logger.exception("could not withdraw what waited in session %s", session.pk)


@receiver(session_turn_enqueued, dispatch_uid="canopy_sessions_person_wrote")
def _on_enqueued(sender, turn, session_id, **kwargs) -> None:
    from . import carry_on, control, transfer_requests  # noqa: PLC0415 — as above

    if turn.initiator_kind not in (who.USER, who.CONTACT) or any((turn.origin_ref or {}).get(k) for k in _CANOPYS):
        return
    try:
        with transaction.atomic():
            # Mail is written in its thread's own session, and the work is in another.
            works_in = {session_id}
            if turn.initiator_kind == who.USER:
                works_in.update(Turn.objects.filter(chat_session_id=session_id, canopy_session__isnull=False)
                                .values_list("canopy_session_id", flat=True))
            waiting = set(Turn.objects.filter(
                chat_session_id__in=works_in, status=Turn.QUEUED, **{f"origin_ref__{carry_on.AFTER_CAP}": True}
            ).values_list("chat_session_id", flat=True))
            noted = transfer_requests.newest_was_not_made(session_id)
            if not (waiting or noted):
                return
            if not Turn.objects.filter(_somebody_wrote_q(), pk=turn.pk, rides_turn__isnull=True).exists():
                return
            for session in Session.objects.filter(pk__in=waiting).select_related("runner_binding"):
                withdraw_carry_on(session, before=turn.created_at, by=control.person_name(turn.initiator_user))
            if noted:
                transfer_requests.ring(session_id)
    except Exception:  # noqa: BLE001 — a message must never fail to send over this
        logger.exception("could not withdraw what waited in session %s", session_id)


def wrote_since(session: Session, since: dt.datetime | None, *, by_mail: bool = False) -> bool:
    return bool(messages_since(session, since or timezone.now(), by_mail=by_mail))

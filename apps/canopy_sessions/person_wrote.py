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

from apps.harness import initiator as who
from apps.harness.models import Turn
from apps.harness.services import CONTINUES
from apps.harness.signals import session_turn_enqueued

from . import staleness
from .models import Session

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


def messages_since(session: Session, since: dt.datetime):
    """The turns by which a person (or a contact) wrote in `session` after `since`."""
    rows = staleness.driving_turns_of(session).filter(
        staleness.person_turn_q() | Q(initiator_kind=who.CONTACT), created_at__gt=since, rides_turn__isnull=True)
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


def typed_in_the_terminal(session: Session, turn_indices) -> None:
    """Lines a person typed straight into the terminal have arrived. Never raises."""
    try:
        with transaction.atomic():
            lines = list(session.messages.filter(turn_index__in=list(turn_indices), typed=True,
                                                 source_turn_id__isnull=True))
            # A line whose own time is not known may be an old one that was uploaded late.
            known = [written_at(m) for m in lines if isinstance(m.content, dict)
                     and isinstance(m.content.get("record"), dict) and m.content["record"].get("at")]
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
            waiting = Turn.objects.filter(chat_session_id=session_id, status=Turn.QUEUED,
                                          **{f"origin_ref__{carry_on.AFTER_CAP}": True}).exists()
            noted = transfer_requests.newest_was_not_made(session_id)
            if not (waiting or noted):
                return
            session = Session.objects.select_related("runner_binding").get(pk=session_id)
            if not any(t.pk == turn.pk for t in messages_since(session, turn.created_at - dt.timedelta(seconds=1))):
                return
            if waiting:
                withdraw_carry_on(session, before=turn.created_at, by=control.person_name(turn.initiator_user))
            if noted:
                transfer_requests.ring(session_id)
    except Exception:  # noqa: BLE001 — a message must never fail to send over this
        logger.exception("could not withdraw what waited in session %s", session_id)


def wrote_since(session: Session, since: dt.datetime | None) -> bool:
    return bool(messages_since(session, since or timezone.now()))

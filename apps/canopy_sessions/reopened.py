"""A managed child that was closed, and that somebody other than its parent then wrote in.

A close ends the parent's part in it, whoever closed it: the managing agent, a person, or canopy once it had reported
finished. A message written in it later reopens it (`send.send_message`), and the work that starts is the writer's.
The parent conversation finished with it long ago, so it hears nothing of that work: no report, relayed close-out,
question, answer, approval, idle or failed turn (`child_signals`, `child_failed`, `lineage_api.report_back`), and the
child is no longer counted among the ones it manages. Nor does the orphan reaper judge it: whoever wrote drives it,
and it ends as a conversation of theirs would (`housekeeping.quiet_candidates_q`).

It is the parent's again as soon as the parent takes it up: a message or new work sent from that conversation, or the
person it was handed to handing it back.

Read from what is already kept (the ownership log, and the turns since), never stored. The child stays `managed`, so
nobody gains or loses access by it.
"""
from __future__ import annotations

from django.db.models import Exists, OuterRef, Q

from apps.harness.models import Turn
from apps.harness.session_ownership import MANAGED

from . import staleness
from .models import Session, SessionOwnershipEvent

_CLOSES = (SessionOwnershipEvent.CLOSED, SessionOwnershipEvent.REAPED)


def _from_parent_q() -> Q:
    """A turn under a `SessionOwnershipEvent`: it was sent from the conversation that manages the event's session. The
    managing agent's own login writing from no conversation canopy knows of counts too: there is nobody else to tell."""
    parent = OuterRef("session__parent_session")
    return (Q(parent_session=parent) | Q(parent_turn__chat_session=parent) | Q(parent_turn__canopy_session=parent)
            | Q(parent_session__isnull=True, parent_turn__isnull=True,
                initiator_user=OuterRef("session__owner_agent__user")))


def by_others_q() -> Q:
    """For a Session queryset: a managed child somebody else wrote in after its last close, and its parent has not."""
    log = SessionOwnershipEvent.objects
    since = Turn.objects.filter(
        staleness.driving_q(OuterRef("session"), OuterRef("session__agent"),
                            OuterRef("session__runner_binding__session_key")), created_at__gt=OuterRef("at"))
    later = log.filter(session=OuterRef("session"), kind__in=[*_CLOSES, SessionOwnershipEvent.HAND_BACK],
                       at__gt=OuterRef("at"))
    last_close = log.filter(session=OuterRef("pk"), kind__in=_CLOSES).filter(~Exists(later))
    return Q(ownership=MANAGED, parent_session__isnull=False) & Q(Exists(
        last_close.filter(Exists(since)).filter(~Exists(since.filter(_from_parent_q())))))


def by_others(session) -> bool:
    """`by_others_q` for one session in hand."""
    return bool(isinstance(session, Session) and session.ownership == MANAGED and session.parent_session_id
                and Session.objects.filter(by_others_q(), pk=session.pk).exists())

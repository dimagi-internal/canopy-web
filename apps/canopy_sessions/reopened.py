"""A managed child that was closed, and that somebody other than its parent then wrote in.

A close ends the parent's part in it, whoever closed it: the managing agent, a person, or canopy once it had reported
finished. A message written in it later reopens it (`send.send_message`), and the work that starts is the writer's.
The parent conversation finished with it long ago, so it hears nothing of that work: no report, relayed close-out,
question, answer, approval, idle or failed turn (`child_signals`, `child_failed`, `lineage_api.report_back`), and the
child is no longer counted among the ones it manages. Nor does the orphan reaper judge it: whoever wrote drives it
(a question there is pushed to them, `writer`), and it ends as a conversation of theirs would
(`housekeeping.quiet_candidates_q`).

It is the parent's again as soon as the parent takes it up: a message or new work sent from that conversation, or the
person it was handed to handing it back.

A turn canopy starts there itself is not the parent's either, so one that reopens a closed child is as quiet. But with
no person's since the close (only canopy's, or another agent's) nobody drives it: that one stays the reaper's to judge
(`taken_up_q`).

Read from what is already kept (the ownership log, and the turns since), never stored. The child stays `managed`, so
nobody gains or loses access by it.
"""
from __future__ import annotations

from django.db.models import Exists, OuterRef, Q, Subquery

from apps.harness import act_as
from apps.harness import initiator as who
from apps.harness.models import Turn
from apps.harness.session_ownership import MANAGED

from . import blocked, staleness
from .models import Session, SessionOwnershipEvent

_CLOSES = (SessionOwnershipEvent.CLOSED, SessionOwnershipEvent.REAPED)


def _from_parent_q() -> Q:
    """A turn under a `SessionOwnershipEvent`: it was sent from the conversation that manages the event's session. The
    managing agent's own login writing from no conversation canopy knows of counts too: there is nobody else to tell."""
    parent = OuterRef("session__parent_session")
    return (Q(parent_session=parent) | Q(parent_turn__chat_session=parent) | Q(parent_turn__canopy_session=parent)
            | (Q(parent_session__isnull=True, parent_turn__isnull=True, initiator_kind=who.USER,
                 initiator_user=OuterRef("session__owner_agent__user")) & ~Q(origin_ref__has_key=who.WRITTEN_BY)))


def _last_close(session):
    """The event of the last close of `session` (an `OuterRef` or a row), none when it was handed back since."""
    log = SessionOwnershipEvent.objects
    later = log.filter(session=OuterRef("session"), kind__in=[*_CLOSES, SessionOwnershipEvent.HAND_BACK],
                       at__gt=OuterRef("at"))
    return log.filter(session=session, kind__in=_CLOSES).filter(~Exists(later))


def _someones_q() -> Q:
    """For a Turn queryset: a person or a contact sent it, not an agent nor canopy by itself. Canopy's message that a
    person approved something is that person's."""
    sent = (Q(initiator_kind__in=[who.USER, who.CONTACT]) & Q(initiator_user__agent_identity__isnull=True)
            & ~Q(origin_ref__has_key=who.WRITTEN_BY))
    return (sent | Q(origin_ref__has_key=act_as.NEWS_OF)) & ~blocked.moves_q()


def _since_close():
    """Under a `SessionOwnershipEvent`: the turns in its session after it."""
    return Turn.objects.filter(
        staleness.driving_q(OuterRef("session"), OuterRef("session__agent"),
                            OuterRef("session__runner_binding__session_key")), created_at__gt=OuterRef("at"))


def _reopened_q(turns) -> Q:
    """A managed child with one of `turns` after its last close, and none from its parent."""
    return Q(ownership=MANAGED, parent_session__isnull=False) & Q(Exists(
        _last_close(OuterRef("pk")).filter(Exists(turns)).filter(~Exists(_since_close().filter(_from_parent_q())))))


def by_others_q() -> Q:
    """For a Session queryset: a managed child that got work after its last close, none of it from its parent."""
    return _reopened_q(_since_close())


def taken_up_q() -> Q:
    """`by_others_q`, and a person drives it: not only canopy or other agents wrote there."""
    return _reopened_q(_since_close().filter(_someones_q()))


def _is(session, rule) -> bool:
    return bool(isinstance(session, Session) and session.ownership == MANAGED and session.parent_session_id
                and Session.objects.filter(rule(), pk=session.pk).exists())


def by_others(session) -> bool:
    """`by_others_q` for one session in hand."""
    return _is(session, by_others_q)


def taken_up(session) -> bool:
    """`taken_up_q` for one session in hand."""
    return _is(session, taken_up_q)


def writer(session):
    """The person who last wrote in a child `by_others`, or None. Says nothing of what they may do there."""
    if not by_others(session):
        return None
    at = _last_close(session.pk).values("at")[:1]
    turn = (staleness.driving_turns_of(session).filter(staleness.person_turn_q(), initiator_user__is_active=True,
                                                         created_at__gt=Subquery(at))
            .select_related("initiator_user").order_by("-created_at").first())
    return turn.initiator_user if turn is not None else None


def close_stands(session) -> bool:
    """Whether the last close of `session` is logged and nothing was started there since."""
    return _last_close(session.pk).filter(~Exists(_since_close())).exists()


def closed_since(session, at) -> bool:
    """Whether `session` was closed after `at`: what a turn from before then came to is over with."""
    return _last_close(session).filter(at__gt=at).exists()


def closed_before(session, at) -> bool:
    """Whether `session` was ever closed before `at`: what it did then may be work its parent has no part in."""
    return SessionOwnershipEvent.objects.filter(session=session, kind__in=_CLOSES, at__lt=at).exists()

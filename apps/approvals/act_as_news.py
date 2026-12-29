"""An approved act-as-you request starts the asking conversation's next turn, so the person need not go
back and write "approved".

Only an approval does, once, and only when nothing is running there and nobody has collected the token:
a turn still at work polls and hears it itself. One that ends without collecting is followed up by the
approvals clock (`tell_due`, each minute). It is not sent when that turn was stopped or failed after
the approval, when the person has written since, or when the conversation is closed or someone else's now
(`act_as.token_ready`). Several requests approved in one conversation are said in one message, and a permission
that is over before the turn starts leaves nothing to run (`act_as.news_is_over`, at the claim).

The turn is the asking turn again (`carry_on.as_run`): the same person and profile, the lower of the roles the
conversation has run in, and never less reviewed than the asking turn or the person's newest (`turn_mode.HELD_TO`, decided at the claim), so
it can do nothing the conversation could not. canopy wrote it, and it says so (`initiator.BY_CANOPY`): it is never
the person's own words, so it attends no unreviewed write (`act_as.attended_by`) and carries no yes of
theirs to another agent (`dispatch_approval.check`).
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import logging

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.canopy_sessions import access, carry_on, child_signals, send_paths, staleness
from apps.canopy_sessions.models import Session
from apps.harness import act_as, turn_asker, turn_mode
from apps.harness import initiator as who
from apps.harness.models import ActAsGrant, Turn
from apps.workspaces import role_cap

logger = logging.getLogger(__name__)

VIA = "act_as_approved"
_SELECT = ("person", "agent", "turn__initiator_user", "turn__initiator_contact", "login_session__agent",
           "login_session__runner_binding")


def tell_safely(grant_id) -> None:
    """Never raises: the permission is already approved."""
    try:
        with transaction.atomic():
            _tell(grant_id)
    except send_paths.NotInIt:
        pass  # as in a sensitive conversation, which takes nothing from canopy: the agent hears it in its next turn
    except Exception:  # noqa: BLE001 — telling the asker is never worth a failed approval
        logger.exception("approvals: could not start the turn after act-as request %s was approved", grant_id)


def tell_due() -> None:
    """The clock: approvals nobody has collected, whose conversation has fallen quiet since."""
    for pk in list(ActAsGrant.objects.filter(
            status=ActAsGrant.APPROVED, token_hash__isnull=True, expires_at__gt=timezone.now(),
            login_session__isnull=False).values_list("pk", flat=True)[:200]):
        tell_safely(pk)


def _tell(grant_id):
    """Send the one message; the turn it starts, or None when there is nothing to say (module note)."""
    grant = ActAsGrant.objects.select_related(*_SELECT).filter(pk=grant_id).first()
    session = grant.login_session if grant is not None else None
    if session is None or session.status == Session.ARCHIVED:
        return None
    # Every approval waiting here is locked, in one order, so commits and the clock send one message between them.
    waiting = [g for g in ActAsGrant.objects.select_for_update(of=("self",)).select_related(*_SELECT).filter(
                   login_session=session, status=ActAsGrant.APPROVED, token_hash__isnull=True).order_by("pk")
               if act_as.token_ready(g) and _alike(g, grant) and not _heard_or_stopped(g)]
    if grant not in waiting or child_signals.is_busy(session) or not access.can_write(grant.person, session):
        return None
    was, asker = carry_on.as_run(grant.turn)
    ref = {k: was[k] for k in ("on_behalf_of",) if k in was}
    ref[act_as.NEWS_OF] = [str(g.pk) for g in waiting]
    if cap := _role(waiting):
        ref["acts_as"] = cap
    # What a reviewed turn asked for goes on under review, whatever the rules say by the time it is claimed; so does
    # anything here once the person's own newest turn is reviewed.
    if reviewed := _reviewed(waiting):
        ref[turn_mode.HELD_TO] = str(reviewed.pk)
    _message, turn = send_paths.send_from(
        "canopy", session=session, user=grant.person, runner_requirements=(), chat_surface=False,
        initiator=dataclasses.replace(asker["initiator"], via=VIA, written_by=who.BY_CANOPY),
        capability=asker["capability"], origin_ref=ref, client_id=f"{VIA}-{grant.pk}", text=_text(waiting))
    return turn


def _alike(one: ActAsGrant, other: ActAsGrant) -> bool:
    """Asked by the same agent, of the same person, in turns that ran for the same asker with the same profile: one
    turn can go on with both."""
    return ((one.agent_id, one.person_id, one.turn.initiator_kind, one.turn.initiator_user_id, one.turn.capability)
            == (other.agent_id, other.person_id, other.turn.initiator_kind, other.turn.initiator_user_id,
                other.turn.capability))


def _reviewed(grants: list[ActAsGrant]) -> Turn | None:
    """A turn whose review the follow-up may not run without: an asking turn's, or the newest here (which runs, which
    runs for the person, and which they wrote themselves: a report or a move may have come after that one)."""
    if asked := next((g.turn for g in grants if act_as.asked_under_review(g)), None):
        return asked
    theirs = _theirs(grants[0]).iterator(chunk_size=20)
    wrote = next((t for t in theirs if act_as.person_wrote(t, grants[0].person)), None)
    return next((t for t in (wrote, *_newest(grants[0])) if t is not None and t.turn_mode != turn_mode.AUTO), None)


def _theirs(grant: ActAsGrant):
    """The turns in this conversation that run for its person, newest first."""
    return staleness.driving_turns_of(grant.login_session).filter(
        initiator_user_id=grant.person_id).order_by("-created_at")


def _newest(grant: ActAsGrant) -> list[Turn]:
    """The newest turn here, and the newest that runs for the grant's person. A turn may name the conversation
    without being filed on it (`turn_asker.newest_turn`)."""
    found = (turn_asker.newest_turn(grant.login_session_id), _theirs(grant).first())
    return [t for t in found if t is not None]


def _role(grants: list[ActAsGrant]) -> str:
    """The lowest of the roles the asking turns and the person's newest turn here ran in."""
    out = ""
    for turn in (*_newest(grants[0]), *(g.turn for g in grants)):
        out = role_cap.stronger(out, role_cap.cap_from((turn.origin_ref or {}).get("acts_as")))
    return out


def _heard_or_stopped(grant: ActAsGrant) -> bool:
    """Since the approval, a message here has named it, the person (or whoever asked for the asking turn) has written
    here, or the turn that was running was stopped or failed."""
    turns = staleness.driving_turns_of(grant.login_session)
    since = turns.filter(created_at__gt=grant.approved_at)
    if any(str(grant.pk) in (ref.get(act_as.NEWS_OF) or ()) for ref in since.filter(
            origin_ref__has_key=who.WRITTEN_BY).values_list("origin_ref", flat=True)):
        return True
    # Not a report or a message of canopy's: that starts a turn too, and says nothing of this approval.
    asked = Q(initiator_kind=grant.turn.initiator_kind, initiator_user_id=grant.turn.initiator_user_id)
    if since.filter(asked | Q(initiator_kind=who.USER, initiator_user_id=grant.person_id)).exclude(
            origin_ref__has_key=who.WRITTEN_BY).exists():
        return True
    # A message about another approval that was called off before it ran stopped nothing.
    last = turns.exclude(origin_ref__has_key=act_as.NEWS_OF, status=Turn.CANCELLED,
                         claimed_at__isnull=True).order_by("-created_at").first()
    return bool(last is not None and last.status != Turn.DONE and last.finished_at is not None
                and last.finished_at >= grant.approved_at)


def _terms(grant: ActAsGrant) -> str:
    may = (f"only this: {act_as.describe_bound(grant.bound_actions)}" if grant.bound_actions
           else "read and write" if grant.scope == ActAsGrant.WRITE else "read only")
    return f"({may}), until {grant.expires_at.astimezone(dt.UTC):%H:%M} UTC"


def _text(grants: list[ActAsGrant]) -> str:
    person = grants[0].person.email
    if len(grants) == 1:
        return (
            f"Automatic message from canopy: {person} approved the act-as-you permission you asked for here "
            f"{_terms(grants[0])}. Collect its token once, with "
            f"`canopy act-as status` or `POST {_collect(grants[0])}`, and go on with what "
            "was waiting for it.")
    return (f"Automatic message from canopy: {person} approved {len(grants)} act-as-you permissions you asked for here. "
            "Collect each one's token once, and go on with what was waiting for it:\n\n"
            + "\n".join(f"- {_terms(g)}: `POST {_collect(g)}`" for g in grants))


def _collect(grant: ActAsGrant) -> str:
    return f"/api/me/act-as-requests/{grant.pk}/collect"

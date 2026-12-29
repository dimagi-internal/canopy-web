"""An approved act-as-you request starts the asking conversation's next turn, so the person need not go
back and write "approved".

Only an approval does, once, and only when nothing is running there and nobody has collected the token:
a turn still at work polls and hears it itself. One that ends without collecting is followed up by the
approvals clock (`tell_due`, each minute). It is not sent when that turn was stopped or failed after
the approval, when the person has written since, or when the conversation is closed or someone else's now
(`act_as.token_ready`).

The turn is the asking turn again (`carry_on.as_run`): the same person and profile, the lower of the roles the
conversation has run in, and never `auto` for a request a `manual` turn made, so it can do nothing the
conversation could not. canopy wrote it, and it says so (`initiator.BY_CANOPY`): it is never
the person's own words, so it attends no unreviewed write (`act_as.attended_by`) and carries no yes of
theirs to another agent (`dispatch_approval.check`).
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import logging

from django.db import transaction
from django.utils import timezone

from apps.canopy_sessions import access, carry_on, child_signals, send_paths, staleness
from apps.canopy_sessions.models import Session
from apps.harness import act_as, turn_mode
from apps.harness import initiator as who
from apps.harness.models import ActAsGrant, Turn
from apps.workspaces import role_cap

logger = logging.getLogger(__name__)

VIA = "act_as_approved"
_SELECT = ("person", "agent", "turn__initiator_user", "turn__initiator_contact", "login_session__agent",
           "login_session__runner_binding")


class _NotSent(Exception):
    """The turn would run unreviewed where the asking turn was reviewed (`manual`)."""


def tell_safely(grant_id) -> None:
    """Never raises: the permission is already approved."""
    try:
        with transaction.atomic():
            _tell(grant_id)
    except (send_paths.NotInIt, _NotSent):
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
    # Locked, so the approval's own commit and the clock send one between them.
    if not ActAsGrant.objects.select_for_update(of=("self",)).filter(pk=grant_id).exists():
        return None
    grant = ActAsGrant.objects.select_related(*_SELECT).get(pk=grant_id)
    session = grant.login_session
    if session is None or session.status == Session.ARCHIVED or not act_as.token_ready(grant):
        return None
    if child_signals.is_busy(session) or _heard_or_stopped(grant) or not access.can_write(grant.person, session):
        return None
    was, asker = carry_on.as_run(grant.turn)
    ref = {k: was[k] for k in ("on_behalf_of",) if k in was}
    if cap := _role(grant):
        ref["acts_as"] = cap
    _message, turn = send_paths.send_from(
        "canopy", session=session, user=grant.person, runner_requirements=(), chat_surface=False,
        initiator=dataclasses.replace(asker["initiator"], via=VIA, written_by=who.BY_CANOPY),
        capability=asker["capability"], origin_ref=ref, client_id=f"{VIA}-{grant.pk}", text=_text(grant))
    asked, now = turn_mode.for_turn(grant.turn), turn_mode.for_turn(turn)
    if now is not None and now.mode == turn_mode.AUTO and (asked is None or asked.mode != turn_mode.AUTO):
        raise _NotSent   # rolls the message back
    return turn


def _role(grant: ActAsGrant) -> str:
    """The lower of the roles the asking turn and the person's newest turn here ran in."""
    newest = (staleness.driving_turns_of(grant.login_session).filter(initiator_user_id=grant.person_id)
              .order_by("-created_at").first())
    asked, now = (role_cap.cap_from((t.origin_ref or {}).get("acts_as")) if t is not None else ""
                  for t in (grant.turn, newest))
    return role_cap.stronger(asked, now)


def _heard_or_stopped(grant: ActAsGrant) -> bool:
    """Since the approval, a turn for this person has started here (this message's, or their own), or the
    one that was running was stopped or failed."""
    turns = staleness.driving_turns_of(grant.login_session)
    if turns.filter(created_at__gt=grant.approved_at, initiator_kind=grant.turn.initiator_kind,
                    initiator_user_id=grant.turn.initiator_user_id).exists():
        return True
    last = turns.order_by("-created_at").first()
    return bool(last is not None and last.status != Turn.DONE and last.finished_at is not None
                and last.finished_at >= grant.approved_at)


def _text(grant: ActAsGrant) -> str:
    may = (f"only this: {act_as.describe_bound(grant.bound_actions)}" if grant.bound_actions
           else "read and write" if grant.scope == ActAsGrant.WRITE else "read only")
    return (
        f"Automatic message from canopy: {grant.person.email} approved the act-as-you permission you asked for here "
        f"({may}), until {grant.expires_at.astimezone(dt.UTC):%H:%M} UTC. Collect its token once, with "
        f"`canopy act-as status` or `POST /api/me/act-as-requests/{grant.pk}/collect`, and go on with what "
        "was waiting for it.")

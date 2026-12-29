"""Opting into coaching, and who coaches (read-only).

COACHING IS CANOPY'S, NOT AN AGENT'S. The person's own act, on their memory page or the first-run
screen, is to opt in to coaching: `CoachingOptIn`, naming no agent. Who coaches them is a separate fact
(`CoachingRole`: an agent designated for a workspace and everything below it, by that workspace's
owner; coaching is an agent's role, never a person's), so the program can change hands without anyone
opting in again. The person is always shown who coaches them now
(`coaches_for`) and the session ACL (`canopy_sessions.access`, leg 5) enforces it: coaches read the
chats the person started and the runner-discovered sessions on their own boxes, never a sensitive
conversation, never a write. Revoking ends it at once.

Every opt-in and opt-out is on the person's audit (`sessionReviewer.granted` / `.revoked`) and in the
event log of each workspace that coaches them; every coach designated or removed is in that workspace's
event log. The coach lists who opted in within its reach (`granted_to`); nobody else can.

No agent is canopy's coach by default: who is offered, to opt in to or to ask about one session, is
who that workspace designated (`coach_offers`, `coaches_covering`).
"""
from __future__ import annotations

from django.db import transaction
from django.dispatch import receiver
from django.utils import timezone

from apps.agents.models import Agent
from apps.canopy_sessions import lifecycle
from apps.canopy_sessions.models import CoachingOptIn, CoachingRole
from apps.harness.signals import session_content_deleted
from apps.workspaces import access_requests

from apps.brain import consent as brain_consent

from . import coaching_pass, hcp
from .models import Person
from .services import person_for


def live(user):
    return CoachingOptIn.objects.filter(user=user, revoked_at__isnull=True)


def coaches_for(user) -> list[dict]:
    """Who coaches `user` now: every live role that covers a workspace they are in (that workspace or
    one above it). Agents by slug and name, people by name. Shown to the person before they opt in
    and after, because this list is what they are agreeing to."""
    from apps.workspaces import services as wsvc  # noqa: PLC0415 — as the other lazy imports here

    mine = wsvc.user_workspace_slugs(user)
    if not mine:
        return []
    out = []
    roles = (CoachingRole.objects.filter(revoked_at__isnull=True, workspace_id__in=wsvc.with_ancestors(mine))
             .select_related("agent", "workspace").order_by("created_at"))
    for r in roles:
        out.append({"kind": "agent", "slug": r.agent.slug, "name": r.agent.display_name,
                    "workspace": r.workspace_id, "not_running": coaching_pass.not_running(r.agent)})
    return out


def opt_in(person: Person, *, user, by=None) -> CoachingOptIn:
    """Turn learning mode (coaching) on for `user`: their own act, or `by`'s, an owner acting for them
    (`learning_mode.set_for`). Doing it again is a no-op."""
    brain_consent.refuse_test_person(user)  # a test person is never coached
    by = by or user
    with transaction.atomic():
        current = live(user).first()
        if current is not None:
            return current
        row = CoachingOptIn.objects.create(user=user, set_by=by)
        _sharing_changed(user, granted=True, by=by)
        hcp.audit(person, "sessionReviewer.granted", actor=hcp.user_actor(by),
                  purpose="turn learning mode on: canopy's coaches and the admins where you work may read "
                          "your sessions, read-only" + ("" if by == user else f" (by {by.email})"))
        brain_consent.mirror_coaching(user, on=True)
    return row


def opt_out(person: Person, *, user, by=None) -> bool:
    """Turn learning mode off for `user` (theirs, or `by`'s for them). False when it was not on."""
    by = by or user
    with transaction.atomic():
        n = live(user).update(revoked_at=timezone.now(), revoked_by=by)
        if n:
            _sharing_changed(user, granted=False, by=by)
            hcp.audit(person, "sessionReviewer.revoked", actor=hcp.user_actor(by),
                      purpose="turn learning mode off: nobody may read your sessions for learning"
                              + ("" if by == user else f" (by {by.email})"))
            brain_consent.mirror_coaching(user, on=False)
    return bool(n)


def _sharing_changed(user, *, granted: bool, by=None) -> None:
    """Coaching of a person began or ended: one event in each workspace whose coaches reach them
    (`canopy_sessions.lifecycle`)."""
    for ws in sorted({c["workspace"] for c in coaches_for(user)}):
        lifecycle.record(lifecycle.SHARING_CHANGED, None, by=by or user, workspace_id=ws,
                         change={"field": "coaching", "user_id": user.pk, "before": not granted,
                                 "after": granted})


@receiver(session_content_deleted, dispatch_uid="person_audit_session_content_deleted")
def _on_content_deleted(sender, session, by, **kwargs) -> None:
    """A person deleted one of their sessions' words: on their own audit, the session's id
    and nothing else. In the deleting transaction, so there is no unrecorded delete."""
    if by is None:
        return
    hcp.audit(person_for(user=by), "session.contentDeleted", actor=hcp.user_actor(by),
              workspace_slug=session.workspace_id, purpose="delete a session's stored content",
              detail=str(session.pk))


def granted_to(user) -> list[CoachingOptIn]:
    """Who opted into coaching, among the people `user`'s request (a coach: an agent's own login or a
    person with a role) may read now: the same rule as the sessions themselves
    (`access.review_grantors`), so a turn asked by one person is not told who else enrolled."""
    from apps.canopy_sessions import access  # noqa: PLC0415 — as this module's other lazy imports

    return list(access.review_grantors(user).select_related("user").order_by("created_at"))


def coaches_covering(slugs) -> list[Agent]:
    """The agents designated to coach any of the workspaces `slugs`, or one above it, the first designated first."""
    from apps.workspaces import services as wsvc  # noqa: PLC0415 — as the other lazy imports here

    slugs = set(slugs)
    if not slugs:
        return []
    roles = (CoachingRole.objects.filter(revoked_at__isnull=True, workspace_id__in=wsvc.with_ancestors(slugs))
             .select_related("agent", "agent__workspace", "agent__user").order_by("created_at", "pk"))
    return list({r.agent_id: r.agent for r in roles}.values())


def coach_offers(user, member_slugs) -> list[dict]:
    """The coaches `user` may opt in to: those of each workspace they belong to (`member_slugs`), then those of each
    they may ask to join, so the offer never names an agent or a workspace they could not otherwise reach. An offer
    grants nothing: only their own opt-in does."""
    on = live(user).exists()
    joinable = [ws.slug for ws, _domain, _pending in access_requests.requestable_workspaces(user)]
    return [{"agent": agent.slug, "name": agent.display_name, "workspace": slug, "member": member, "on": member and on}
            for member, slugs in ((True, sorted(member_slugs)), (False, joinable))
            for slug in slugs for agent in coaches_covering({slug})]

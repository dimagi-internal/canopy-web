"""Coaching uploads: which of a box's sessions its OWN runner ships in full.

A person who opted into coaching (a live `CoachingOptIn`) has
also told their own machine to send those sessions up — canopy never reaches down
to a laptop for them, and a reviewer reads only stored rows. The runner already
ships every ACTIVE session it backs; this widens that, for a coached person, to
the sessions that stopped being active before their history was all sent
(`apps/harness/api_session_sync.list_streams`, the `ship_full` descriptor field).

Revoking the last grant empties the set on the runner's next poll (ACTIVE sessions
keep shipping, as they do for everyone). What was already uploaded stays until its
person deletes it: `DELETE /api/canopy-sessions/{id}/content`, the person's own act
(`content_deletion`), which works whether or not they are still coached and leaves a
tombstone so this set never lists that session again. `reset` re-ships a session's rows
and `archive` keeps them; neither deletes anything.
"""
from __future__ import annotations

import copy
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.harness import runner_requirements as rr

from . import lifecycle
from .access import coach_scope, removed_from_learning, review_grantors, sessions_of_q
from .models import CoachingOptIn, CoachingRole, Session


def is_coached(user_id) -> bool:
    """Whether this person has opted into coaching (a live `CoachingOptIn`)."""
    if user_id is None:
        return False
    return CoachingOptIn.objects.filter(user_id=user_id, revoked_at__isnull=True).exists()


#: The prompt of a schedule that runs the coaching pass over everyone enrolled (canopy's `coach-sweep`).
PASS_PROMPTS = [[f"/canopy:{name}", *flags] for name in ("coach", "coach-sweep") for flags in ((), ("--dry-run",))]


def nobody_enrolled(schedule) -> str:
    """Why a slot of `schedule` needs no turn (`harness.schedule_hooks`): it is the coaching pass and its list of
    people would be empty, asked of the one rule (`access.review_grantors`) as that turn would ask it. "" for any other
    schedule and a pass with more in its prompt."""
    from apps.harness import schedule_turns, turn_asker  # noqa: PLC0415 — harness imports this app
    from apps.harness.models import Turn  # noqa: PLC0415 — as above

    agent = schedule.agent
    if schedule.job or (schedule.prompt or "").split() not in PASS_PROMPTS:
        return ""
    if agent.user is None or not coach_scope(agent.user):
        return f"{agent.display_name} is no workspace's coach, so it has nobody to coach"
    by = schedule_turns.schedule_initiator(schedule)
    login = copy.copy(agent.user)       # this copy alone answers as the turn would; nothing is saved
    turn = Turn(agent=agent, initiator_kind=by.kind, initiator_user=by.user, initiator_via=by.via)
    setattr(login, turn_asker.STANDING_ATTR, turn_asker.standing_of(turn, agent))
    if review_grantors(login).filter(user__is_active=True).exists():
        return ""
    if schedule.created_by_id is None:
        return "nobody has turned coaching on"
    return ("nobody its schedule may coach has turned coaching on (a pass sees whoever set its schedule up, or everyone "
            "when that is an owner or admin of the agent)")


def full_upload_session_ids(runner) -> set:
    """The ids of the sessions `runner` should ship in full for its owner's coach:
    the runner-discovered sessions it backs that are its owner's own work (not an
    agent's, not a contact's), never a sensitive one, never one whose words its person
    deleted, never one taken out of learning or outside what its person's learning consent allows
    coaching (its workspaces and standing rules, as the coaching leg, `access._coach_q`), and none at all from a sensitive-data
    box or a box whose owner has no live grant. The project opt-in
    is applied where every stream is (`_is_canopys`), not here."""
    from apps.brain.eligibility import coaching_allows  # noqa: PLC0415 — brain imports this app
    from apps.brain.models import LearningConsent  # noqa: PLC0415 — brain imports this app

    if runner.owner_id is None or rr.is_sensitive_data_box(runner):
        return set()
    if not is_coached(runner.owner_id):
        return set()
    rows = (
        Session.objects.filter(sessions_of_q([runner.owner_id]))
        .filter(Q(origin=Session.ORIGIN_RUNNER, created_by__isnull=True, agent__isnull=True,
                  contact__isnull=True, content_deleted_at__isnull=True,
                  runner_binding__runner=runner))
        # Any runner requirement at all reads as sensitive (fails closed), the
        # same test the review-grant leg of the session ACL applies.
        .exclude(metadata__has_key=rr.METADATA_KEY)
        .exclude(pk__in=removed_from_learning())
        .values_list("id", "workspace_id")
    )
    consent = LearningConsent.objects.filter(user_id=runner.owner_id, revoked_at__isnull=True).first()
    return {pk for pk, ws in rows if coaching_allows(consent, ws)}


# ---- who coaches (a workspace owner's act) ----------------------------------------------------------

def designate(workspace, *, agent, by) -> CoachingRole:
    """Make an agent a coach for `workspace` and everything below it. Doing it again is a no-op. The
    caller has checked `by` owns the workspace and that `agent` may coach it (`api_coaching.coach_candidates`)."""
    with transaction.atomic():
        existing = CoachingRole.objects.filter(workspace=workspace, agent=agent,
                                               revoked_at__isnull=True).first()
        if existing is not None:
            return existing
        role = CoachingRole.objects.create(workspace=workspace, agent=agent, granted_by=by)
        lifecycle.record(lifecycle.SHARING_CHANGED, None, by=by, workspace_id=workspace.slug,
                         change={"field": "coach", "agent": agent.slug, "before": False, "after": True})
    return role


def remove(role: CoachingRole, *, by) -> None:
    with transaction.atomic():
        role.revoked_at = timezone.now()
        role.save(update_fields=["revoked_at"])
        lifecycle.record(lifecycle.SHARING_CHANGED, None, by=by, workspace_id=role.workspace_id,
                         change={"field": "coach", "agent": role.agent.slug, "before": True, "after": False})


def roles_in(workspace) -> list[CoachingRole]:
    return list(CoachingRole.objects.filter(workspace=workspace, revoked_at__isnull=True)
                .select_related("agent").order_by("created_at"))

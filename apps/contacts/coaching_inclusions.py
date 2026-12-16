"""Including ONE direct turn in coaching, the person's own act, one by one.

A direct turn (`harness.local_turns`, `Turn.ORIGIN_LOCAL`) is a person's own Claude Code session that used
an agent: its transcript is uploaded to the turn (`TurnTranscript`), never to a `Session`, so no coaching
leg of the session ACL reaches it. Nothing of it is included by default. The person picks which ones a
coach may read, on Settings → Learning, and can take any back at once.

`candidates` is every direct turn of theirs that could be included: theirs alone (they are its
initiator), with a transcript, never a sensitive one. `include` writes a `CoachingInclusion`, `exclude`
ends it; each is on the person's audit (`coachingInclusion.included` / `.excluded`) and in the settings
audit (the route's `@gate(..., setting=True)`). Anything not among the person's candidates is "not
found", whoever's it is, so nobody learns another person's turn exists; ending one of their own live
inclusions always works, even if the turn has since stopped being a candidate.

An inclusion opens nothing by itself. A coach reads an included turn only while every condition of
`canopy_sessions.access.coach_readable_direct_turns` holds: the person in learning mode and among the
coach's `review_grantors`, the agent's workspace in its `coach_scope`, their consent allowing coaching
there, never sensitive. Ending it refuses the coach's next read; it cannot take back what was read.
"""
from __future__ import annotations

import os

from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.api.errors import TYPE_NOT_FOUND, ProblemError
from apps.canopy_sessions import access
from apps.canopy_sessions.models import CoachingInclusion
from apps.harness.local_turns import LOCAL_LEASE
from apps.harness.models import Turn

from . import hcp, session_reviewers
from .models import Person

#: The newest direct turns a person is shown; older ones are still theirs to include by id.
LIMIT = 200


def _own_direct_turns(user):
    """The person's own direct turns that kept a transcript, newest first. Narrows; grants nothing."""
    return (Turn.objects.filter(origin=Turn.ORIGIN_LOCAL, initiator_user=user, agent__isnull=False,
                                chat_session__isnull=True, raised_from_task__isnull=True,
                                content_purged_at__isnull=True, transcript__isnull=False)
            .select_related("agent", "canopy_session", "parent_session", "parent_turn", "transcript")
            .order_by("-created_at", "-pk"))


def _candidate(user, turn_id):
    """One of the person's candidates by id, or None (not theirs, not direct, no transcript, sensitive)."""
    turn = _own_direct_turns(user).filter(pk=turn_id).first()
    if turn is None or access.direct_turn_is_sensitive(turn):
        return None
    return turn


def _last_activity(turn):
    """When the session last did something: its finish, its transcript's last upload, its last renewal."""
    seen = [t for t in (turn.started_at, turn.finished_at, turn.transcript.updated_at) if t is not None]
    if turn.status == Turn.RUNNING and turn.lease_expires_at is not None:
        seen.append(turn.lease_expires_at - LOCAL_LEASE)   # the prompt hook renews it
    return min(max(seen), timezone.now()) if seen else turn.created_at


def _item(turn, *, included: bool, part: int, parts: int) -> dict:
    ref = turn.origin_ref if isinstance(turn.origin_ref, dict) else {}
    return {"turn_id": turn.pk, "agent": turn.agent.slug, "agent_name": turn.agent.display_name,
            "workspace": turn.agent.workspace_id, "started_at": turn.started_at or turn.created_at,
            "last_activity_at": _last_activity(turn), "status": turn.status,
            "title": (turn.report_title or "")[:200],
            "folder": os.path.basename(str(ref.get("cwd") or "").rstrip("/"))[:100],
            "part": part, "parts": parts, "included": included}


def candidates(user) -> list[dict]:
    """The person's direct turns that could be included, newest first, each saying whether it is. A
    Claude session resumed after its turn ended has several turns (`local_turns.open_turn`): each is its
    own item, numbered `part` of `parts` within that session, oldest first."""
    turns = [t for t in _own_direct_turns(user)[:LIMIT] if not access.direct_turn_is_sensitive(t)]
    included = set(CoachingInclusion.objects.filter(user=user, revoked_at__isnull=True,
                                                    turn_id__in=[t.pk for t in turns])
                   .values_list("turn_id", flat=True))
    by_session: dict[str, list] = {}
    for t in sorted(turns, key=lambda t: (t.created_at, str(t.pk))):
        by_session.setdefault(t.session_key or str(t.pk), []).append(t.pk)
    out = []
    for t in turns:
        siblings = by_session[t.session_key or str(t.pk)]
        out.append(_item(t, included=t.pk in included, part=siblings.index(t.pk) + 1, parts=len(siblings)))
    return out


def learning_mode_on(user) -> bool:
    """Whether the person is in learning mode now: a coach reads included turns only while it is."""
    return session_reviewers.live(user).exists()


def state(user) -> dict:
    return {"learning_mode": learning_mode_on(user), "sessions": candidates(user)}


def _not_found() -> ProblemError:
    return ProblemError(404, "Direct session not found", type_=TYPE_NOT_FOUND)


def include(person: Person, turn_id, *, user) -> CoachingInclusion:
    """Include one of the person's own direct turns. Idempotent: a live inclusion stands. Not found for
    anything that is not one of their candidates."""
    turn = _candidate(user, turn_id)
    if turn is None:
        raise _not_found()
    with transaction.atomic():
        row = CoachingInclusion.objects.filter(user=user, turn=turn, revoked_at__isnull=True).first()
        if row is not None:
            return row
        try:
            with transaction.atomic():
                row = CoachingInclusion.objects.create(user=user, turn=turn)
        except IntegrityError:  # a concurrent include of the same turn
            return CoachingInclusion.objects.get(user=user, turn=turn, revoked_at__isnull=True)
        hcp.audit(person, "coachingInclusion.included", actor=hcp.user_actor(user),
                  detail=str(turn.pk),
                  purpose=f"included one direct session with {turn.agent.display_name} in coaching, read-only")
    return row


def exclude(person: Person, turn_id, *, user) -> bool:
    """End the person's live inclusion of one direct turn, at once: a coach's next read is refused. Returns
    whether one was live. Not found when the turn is neither theirs to include nor included by them."""
    with transaction.atomic():
        rows = list(CoachingInclusion.objects.filter(user=user, turn_id=turn_id, revoked_at__isnull=True)
                    .select_related("turn__agent"))
        if not rows:
            if _candidate(user, turn_id) is None:
                raise _not_found()
            return False
        CoachingInclusion.objects.filter(pk__in=[r.pk for r in rows]).update(revoked_at=timezone.now())
        agent = rows[0].turn.agent
        hcp.audit(person, "coachingInclusion.excluded", actor=hcp.user_actor(user),
                  detail=str(rows[0].turn_id),
                  purpose=f"took one direct session with {agent.display_name if agent else 'an agent'} "
                          "out of coaching")
    return True


def included_for_coach(coach_user, person_id) -> list[dict]:
    """For a coach: the direct turns `person_id` included that `coach_user` may read now, newest first, by
    exactly the leg the content routes ask (`access.coach_readable_direct_turns`). Read the transcript
    with `GET /api/harness/turns/{turn_id}/messages` (or `/transcript`)."""
    from apps.workspaces import services as wsvc  # noqa: PLC0415 — as the other lazy imports here

    live = (CoachingInclusion.objects.filter(user_id=person_id, revoked_at__isnull=True)
            .values_list("turn_id", flat=True))
    turns = list(Turn.objects.filter(pk__in=live, initiator_user_id=person_id, content_purged_at__isnull=True,
                                     transcript__isnull=False)
                 .select_related("agent", "canopy_session", "parent_session", "parent_turn", "transcript")
                 .order_by("-created_at", "-pk")[:LIMIT])
    member_of = wsvc.member_scope(coach_user)     # the turn routes' tenant gate comes first there too
    turns = [t for t in turns if t.agent_id and t.agent.workspace_id in member_of]
    readable = access.coach_readable_direct_turns(coach_user, turns)
    return [_item(t, included=True, part=1, parts=1) for t in readable]

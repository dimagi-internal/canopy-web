"""Including ONE direct session in coaching, the person's own act, one session at a time.

A direct turn (`harness.local_turns`, `Turn.ORIGIN_LOCAL`) is a person's own Claude Code session that used
an agent: its transcript is uploaded to the turn (`TurnTranscript`), never to a `Session`, so no coaching
leg of the session ACL reaches it. Nothing of it is included by default. The person picks which ones a
coach may read, on Settings → Learning, and can take any back at once.

What the person switches on is a SESSION: one Claude session (`Turn.session_key`) with one agent. A session
resumed after its turn ended has several turns (`local_turns.open_turn`); they are one item here, and one
switch covers every part of it, including a part resumed after it was switched on
(`canopy_sessions.access.included_direct_turn_ids`). A turn with no session key is a session of its own.

`candidates` is every direct session of theirs that could be included: theirs alone (they are its
initiator), with a transcript, never a sensitive one. `include` writes a `CoachingInclusion` on each of its
turns, `exclude` ends them all; each act is on the person's audit once (`coachingInclusion.included` /
`.excluded`) and in the settings audit (the route's `@gate(..., setting=True)`). Anything not among the
person's candidates is "not found", whoever's it is, so nobody learns another person's turn exists; ending
one of their own live inclusions always works, even if the session has since stopped being a candidate.

An inclusion opens nothing by itself. A coach reads an included turn only while every condition of
`canopy_sessions.access.coach_readable_direct_turns` holds: the person in learning mode and among the
coach's `review_grantors`, the agent's workspace in its `coach_scope`, their consent allowing coaching
there, never sensitive (each part judged on its own). Ending it refuses the coach's next read; it cannot
take back what was read.
"""
from __future__ import annotations

import os

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from apps.api.errors import TYPE_NOT_FOUND, ProblemError
from apps.canopy_sessions import access
from apps.canopy_sessions.models import CoachingInclusion
from apps.harness.local_turns import LOCAL_LEASE
from apps.harness.models import Turn

from . import hcp, session_reviewers
from .models import Person

#: The newest direct turns a person is shown, grouped into sessions.
LIMIT = 200


def _direct_turns(user_id):
    """A person's own direct turns that kept a transcript, newest first. Narrows; grants nothing."""
    return (Turn.objects.filter(origin=Turn.ORIGIN_LOCAL, initiator_user_id=user_id, agent__isnull=False,
                                chat_session__isnull=True, raised_from_task__isnull=True,
                                content_purged_at__isnull=True, transcript__isnull=False)
            .select_related("agent", "canopy_session", "parent_session", "parent_turn", "transcript")
            .order_by("-created_at", "-pk"))


def _session_q(turn) -> Q:
    """Every turn of `turn`'s session: the same person, agent and Claude session, or itself when it has no key."""
    if not turn.session_key:
        return Q(pk=turn.pk)
    return Q(initiator_user_id=turn.initiator_user_id, agent_id=turn.agent_id, session_key=turn.session_key)


def _session_key(turn) -> tuple:
    return (turn.agent_id, turn.session_key) if turn.session_key else ("turn", turn.pk)


def _candidate(user, turn_id):
    """One of the person's own non-sensitive direct turns by id, or None."""
    turn = _direct_turns(user.pk).filter(pk=turn_id).first()
    if turn is None or access.direct_turn_is_sensitive(turn):
        return None
    return turn


def _last_activity(turn):
    """When the turn last did something: its finish, its transcript's last upload, its last renewal."""
    seen = [t for t in (turn.started_at, turn.finished_at, turn.transcript.updated_at) if t is not None]
    if turn.status == Turn.RUNNING and turn.lease_expires_at is not None:
        seen.append(turn.lease_expires_at - LOCAL_LEASE)   # the prompt hook renews it
    return min(max(seen), timezone.now()) if seen else turn.created_at


def _item(parts: list, *, included: bool, part: int = 1, of: int | None = None) -> dict:
    """One row: `parts` are turns of one session, newest first; the newest names it."""
    newest = parts[0]
    ref = newest.origin_ref if isinstance(newest.origin_ref, dict) else {}
    return {"turn_id": newest.pk, "agent": newest.agent.slug, "agent_name": newest.agent.display_name,
            "workspace": newest.agent.workspace_id,
            "started_at": min(t.started_at or t.created_at for t in parts),
            "last_activity_at": max(_last_activity(t) for t in parts), "status": newest.status,
            "title": next((t.report_title for t in parts if t.report_title), "")[:200],
            "folder": os.path.basename(str(ref.get("cwd") or "").rstrip("/"))[:100],
            "part": part, "parts": of if of is not None else len(parts), "included": included}


def candidates(user) -> list[dict]:
    """The person's direct SESSIONS that could be included, newest activity first: one item per agent and
    Claude session, named by its newest turn (`turn_id`), with `parts` turns. A sensitive part is left out."""
    turns = [t for t in _direct_turns(user.pk)[:LIMIT] if not access.direct_turn_is_sensitive(t)]
    included = access.included_direct_turn_ids(turns)
    sessions: dict[tuple, list] = {}
    for t in turns:                                    # newest first, so each list is too
        sessions.setdefault(_session_key(t), []).append(t)
    items = [_item(parts, included=any(t.pk in included for t in parts)) for parts in sessions.values()]
    return sorted(items, key=lambda i: i["last_activity_at"], reverse=True)


def learning_mode_on(user) -> bool:
    """Whether the person is in learning mode now: a coach reads included sessions only while it is."""
    return session_reviewers.live(user).exists()


def state(user) -> dict:
    return {"learning_mode": learning_mode_on(user), "sessions": candidates(user)}


def _not_found() -> ProblemError:
    return ProblemError(404, "Direct session not found", type_=TYPE_NOT_FOUND)


def include(person: Person, turn_id, *, user) -> list[CoachingInclusion]:
    """Include the session of one of the person's own direct turns: an inclusion on each of its turns now
    (and a part resumed later is covered by the session's). Idempotent. Not found for anything that is not
    one of their candidates. Audited once."""
    turn = _candidate(user, turn_id)
    if turn is None:
        raise _not_found()
    parts = [t for t in _direct_turns(user.pk).filter(_session_q(turn)) if not access.direct_turn_is_sensitive(t)]
    made = []
    with transaction.atomic():
        live = set(CoachingInclusion.objects.filter(user=user, revoked_at__isnull=True,
                                                    turn_id__in=[t.pk for t in parts])
                   .values_list("turn_id", flat=True))
        for t in parts:
            if t.pk in live:
                continue
            try:
                with transaction.atomic():
                    made.append(CoachingInclusion.objects.create(user=user, turn=t))
            except IntegrityError:  # a concurrent include of the same turn
                continue
        if made:
            hcp.audit(person, "coachingInclusion.included", actor=hcp.user_actor(user), detail=str(turn.pk),
                      purpose=f"included one direct session with {turn.agent.display_name} in coaching, "
                              "read-only")
    return made


def exclude(person: Person, turn_id, *, user) -> bool:
    """End the person's live inclusions on every turn of this turn's session, at once: a coach's next read
    of any part is refused. Returns whether any was live. Not found when the turn is neither theirs to
    include nor included by them. Audited once."""
    turn = (Turn.objects.filter(pk=turn_id, origin=Turn.ORIGIN_LOCAL, initiator_user=user)
            .select_related("agent").first())
    with transaction.atomic():
        rows = CoachingInclusion.objects.filter(user=user, revoked_at__isnull=True)
        rows = (rows.filter(turn__in=Turn.objects.filter(_session_q(turn))) if turn is not None
                else rows.filter(turn_id=turn_id))
        ended = rows.update(revoked_at=timezone.now())
        if not ended:
            if _candidate(user, turn_id) is None:
                raise _not_found()
            return False
        name = turn.agent.display_name if turn is not None and turn.agent_id else "an agent"
        hcp.audit(person, "coachingInclusion.excluded", actor=hcp.user_actor(user), detail=str(turn_id),
                  purpose=f"took one direct session with {name} out of coaching")
    return True


def included_for_coach(coach_user, person_id) -> list[dict]:
    """For a coach: every turn of the sessions `person_id` included that `coach_user` may read now, newest
    first, each its own `turn_id`, `part` k of `parts` in its session, by exactly the leg the content routes
    ask (`access.coach_readable_direct_turns`). Read each with `GET /api/harness/turns/{turn_id}/messages`."""
    from apps.workspaces import services as wsvc  # noqa: PLC0415 — as the other lazy imports here

    live = list(CoachingInclusion.objects.filter(user_id=person_id, revoked_at__isnull=True,
                                                 turn__initiator_user_id=person_id)
                .values_list("turn_id", "turn__agent_id", "turn__session_key"))
    if not live:
        return []
    q = Q(pk__in=[tid for tid, _a, _k in live])
    for _tid, agent_id, key in live:
        if key:
            q |= Q(agent_id=agent_id, session_key=key)
    turns = list(_direct_turns(person_id).filter(q)[:LIMIT])
    member_of = wsvc.member_scope(coach_user)     # the turn routes' tenant gate comes first there too
    turns = [t for t in turns if t.agent.workspace_id in member_of]
    readable = access.coach_readable_direct_turns(coach_user, turns)
    order: dict[tuple, list] = {}
    for t in sorted(turns, key=lambda t: (t.created_at, str(t.pk))):
        order.setdefault(_session_key(t), []).append(t.pk)
    out = []
    for t in readable:
        ids = order[_session_key(t)]
        out.append(_item([t], included=True, part=ids.index(t.pk) + 1, of=len(ids)))
    return out

"""Sessions handed to you (`ownership.HANDOFF`, `handoff_to` you), until they are closed.

The attention source for child sessions an agent (or a person) handed to someone to take
over (`apps/canopy_sessions/ownership.py`). Your own branch or fork of a session is born
handed to you but asks nothing of you, so it is not listed.
"""
from __future__ import annotations

from django.db.models import F, Q

from apps.attention.types import YOUR_MOVE, AttentionRow
from apps.harness import sensitivity
from apps.workspaces.links import scoped_path

from . import access, housekeeping, ownership, transcript_read
from .models import Session

LIMIT = 200


def items(request, *, slugs: set[str]) -> list[AttentionRow]:
    user = request.user
    rows = transcript_read.with_activity(
        access.readable_sessions(user, workspace_slugs=slugs)
        .filter(ownership=ownership.HANDOFF, handoff_to=user)
        .exclude(status=Session.ARCHIVED)
        .exclude(Q(relation__in=list(ownership.BORN_REASON)) & Q(created_by=F("handoff_to")))
        .select_related("agent", "owner_agent")
    ).annotate(_nudged=housekeeping.last_nudge()).distinct().order_by("-_activity")[:LIMIT]
    out = []
    for s in rows:
        private = sensitivity.is_sensitive(s)
        who = s.owner_agent.slug if s.owner_agent_id else ""
        out.append(AttentionRow(
            key=f"session_handoff:{s.pk}",
            kind="session_handoff",
            state=YOUR_MOVE,
            reason=s.handoff_reason or "Handed to you",
            title=("A private conversation" if private else (s.title or "A session handed to you"))[:200],
            body=f"Handed to you by {who}" if who else "",
            workspace=s.workspace_id,
            url=scoped_path(s.workspace_id, f"/sessions/{s.pk}"),
            # A stale handoff's nudge lifts it again (`housekeeping.nudge_stale_handoffs`).
            last_activity_at=max(t for t in (s._activity, s._nudged) if t is not None),
            agent_slug=s.agent.slug if s.agent_id else "",
            actions=("open",),
            target={"session": str(s.pk)},
            private=private,
        ))
    return out

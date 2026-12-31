"""Work an agent sent out for you that finished when the conversation it was for was closed (`closed_parent.py`).

Nobody was told of it, so it is listed until you open it in your own browser or close it. canopy closes a finished session by
itself, which is not you seeing it: one it closed stays listed.
"""
from __future__ import annotations

import datetime as dt

from django.db.models import Q

from apps.attention.types import YOUR_MOVE, AttentionRow
from apps.harness import sensitivity
from apps.workspaces.links import scoped_path

from . import access, blocked, closed_parent, lineage_api, ownership
from .models import Session, SessionOwnershipEvent

LIMIT = 200


def items(request, *, slugs: set[str]) -> list[AttentionRow]:
    user = request.user
    kept = Q(ownership=ownership.MANAGED, content_deleted_at__isnull=True,
             **{f"metadata__{closed_parent.KEPT_KEY}__at__isnull": False})
    rows = list(access.readable_sessions(user, workspace_slugs=slugs, among=kept).exclude(blocked.unanswered_q())
                .select_related("agent__owner", "created_by", "owner_agent", "parent_turn__initiator_user")
                .order_by("-reported_back_at")[:LIMIT])
    if not rows:
        return []
    closed: dict = {}
    for pk, at in (SessionOwnershipEvent.objects.filter(session__in=rows, kind=SessionOwnershipEvent.CLOSED, actor=user)
                   .order_by("at").values_list("session_id", "at")):
        closed[pk] = at
    out = []
    for s in rows:
        at = dt.datetime.fromtimestamp(s.metadata[closed_parent.KEPT_KEY].get("at") or 0, tz=dt.UTC)
        if lineage_api.work_person(s) != user or (s.pk in closed and closed[s.pk] >= at and s.status == Session.ARCHIVED):
            continue
        private = sensitivity.is_sensitive(s)
        by = f" by {s.owner_agent.name}" if s.owner_agent_id else ""
        out.append(AttentionRow(
            key=f"session_finished:{s.pk}",
            kind="session_finished",
            state=YOUR_MOVE,
            reason="Finished: its sender was closed",
            title=("A private conversation" if private else (s.title or "A session working for you"))[:200],
            body=f"Started for you{by}. The conversation that sent it was closed before it finished, so nobody was told. "
                 "Open it to read the result.",
            workspace=s.workspace_id,
            url=scoped_path(s.workspace_id, f"/sessions/{s.pk}"),
            last_activity_at=at,
            agent_slug=s.agent.slug if s.agent_id else "",
            actions=("open",),
            target={"session": str(s.pk)},
            private=private,
        ))
    return out

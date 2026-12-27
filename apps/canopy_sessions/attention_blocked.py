"""Sessions an agent manages for you that are blocked, until somebody answers (`blocked.py`).

The session told the conversation managing it at once, and that agent may well settle it alone, so it
is listed here only when nobody has within `PARENT_HAS`, or at once when that conversation is closed
and nobody else would hear. It comes up again every `AGAIN` for as long as it waits: a session kept
open for an answer must not be forgotten.
"""
from __future__ import annotations

import datetime as dt

from django.db.models import Q
from django.utils import timezone

from apps.attention.types import ASKING, AttentionRow
from apps.harness import sensitivity
from apps.workspaces.links import scoped_path

from . import access, blocked, lineage_api, ownership
from .models import Session

#: How long the conversation managing it has to answer before its person is asked too.
PARENT_HAS = dt.timedelta(hours=1)
#: How often one still waiting returns to the top of the list (and out of the hidden ones).
AGAIN = dt.timedelta(hours=48)
LIMIT = 200


def items(request, *, slugs: set[str]) -> list[AttentionRow]:
    user, now = request.user, timezone.now()
    rows = (access.readable_sessions(user, workspace_slugs=slugs)
            .filter(blocked.unanswered_q()).exclude(status=Session.ARCHIVED).exclude(ownership=ownership.HANDOFF)
            .filter(Q(blocked_at__lte=now - PARENT_HAS) | Q(parent_session__isnull=True)
                    | Q(parent_session__status=Session.ARCHIVED))
            .select_related("agent__owner", "created_by", "owner_agent", "parent_turn__initiator_user").distinct()
            .order_by("-blocked_at")[:LIMIT])
    out = []
    for s in rows:
        if lineage_api.work_person(s) != user:
            continue
        private = sensitivity.is_sensitive(s)
        by = s.owner_agent.name if s.owner_agent_id else ""
        out.append(AttentionRow(
            key=f"session_blocked:{s.pk}",
            kind="session_blocked",
            state=ASKING,
            reason="Blocked: waiting for an answer",
            title=("A private conversation" if private else (s.title or "A session working for you"))[:200],
            body=f"Started for you by {by}. It stays open until someone answers in it, or closes it." if by
            else "It stays open until someone answers in it, or closes it.",
            workspace=s.workspace_id,
            url=scoped_path(s.workspace_id, f"/sessions/{s.pk}"),
            last_activity_at=s.blocked_at + AGAIN * ((now - s.blocked_at) // AGAIN),
            agent_slug=s.agent.slug if s.agent_id else "",
            actions=("open",),
            target={"session": str(s.pk)},
            private=private,
        ))
    return out

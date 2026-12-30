"""A scheduled run's result in a chat you have not opened since (`schedule_results.py`).

One row a chat, for its newest result, until you open the chat, hide the row, or `FRESH_FOR` is over. It names the schedule
and never says the result, which is on the chat's page.
"""
from __future__ import annotations

from django.db.models import Exists, OuterRef
from django.utils import timezone

from apps.attention.types import YOUR_MOVE, AttentionRow
from apps.workspaces.links import scoped_path

from . import access
from .models import ScheduleResult, SessionSeen
from .schedule_results import FRESH_FOR

LIMIT = 100


def items(request, *, slugs: set[str]) -> list[AttentionRow]:
    user = request.user
    seen = SessionSeen.objects.filter(session=OuterRef("session"), user=user, seen_at__gte=OuterRef("created_at"))
    rows = (ScheduleResult.objects.filter(person=user, created_at__gt=timezone.now() - FRESH_FOR)
            .filter(~Exists(seen), session__in=access.readable_sessions(user, workspace_slugs=slugs).values("pk"))
            .select_related("session__agent").order_by("-created_at", "-pk")[:LIMIT])
    newest: dict = {}
    for r in rows:
        newest.setdefault(r.session_id, r)
    return [AttentionRow(
        key=f"schedule_result:{r.session_id}",
        kind="schedule_result",
        state=YOUR_MOVE,
        reason="A scheduled result to read",
        title=r.schedule_name,
        body=f"{r.session.agent.display_name} posted its result, automatically, in the chat you set it up in.",
        workspace=r.session.workspace_id,
        url=scoped_path(r.session.workspace_id, f"/sessions/{r.session_id}"),
        last_activity_at=r.created_at,
        agent_slug=r.session.agent.slug,
        actions=("open",),
        target={"session": str(r.session_id)},
    ) for r in newest.values()]

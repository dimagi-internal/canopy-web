"""Your sessions moved by someone who cannot read them, emptying the box they were on.

The attention source for `TransferRequest.mover_cannot_read`: a runner's administrator
emptied it (`runner_leave._authority`) and moved a session of yours they may not
read. You are told where it went and who moved it, for `SHOWN_FOR` after the move or
until you hide it.
"""
from __future__ import annotations

import datetime as dt

from django.utils import timezone

from apps.attention.types import YOUR_MOVE, AttentionRow
from apps.harness import sensitivity
from apps.workspaces.links import scoped_path

from . import access
from .models import TransferRequest
from .session_names import person_name

SHOWN_FOR = dt.timedelta(days=14)
LIMIT = 100


def notice(req: TransferRequest) -> str:
    """`'Your Otto session was moved to dimagi-fleet-1 (fleet-box-3) because
    cloud-ec2-live is being retired by Jonathan Jackson.'`"""
    session = req.session
    agent = session.agent.display_name if session.agent_id else ""
    target = req.to_runner
    where = f"{target.fleet.name} ({target.name})" if target.fleet_id else target.name
    source = req.from_runner.name if req.from_runner_id else "the machine it was on"
    by = person_name(req.requested_by) or "its administrator"
    return (f"Your {agent + ' ' if agent else ''}session was moved to {where} because "
            f"{source} is being retired by {by}.")


def items(request, *, slugs: set[str]) -> list[AttentionRow]:
    user = request.user
    readable = access.readable_sessions(user, workspace_slugs=slugs).filter(created_by=user)
    rows = (TransferRequest.objects
            .filter(mover_cannot_read=True, status=TransferRequest.APPROVED,
                    created_at__gte=timezone.now() - SHOWN_FOR,
                    session__in=readable.values("pk"))
            .select_related("session__agent", "to_runner__fleet", "from_runner", "requested_by")
            .order_by("-created_at")[:LIMIT])
    out = []
    for req in rows:
        s = req.session
        private = sensitivity.is_sensitive(s)
        out.append(AttentionRow(
            key=f"session_moved:{req.pk}",
            kind="session_moved",
            state=YOUR_MOVE,
            reason="Moved to another machine",
            title=notice(req)[:200],
            body="" if private else (s.title or ""),
            workspace=s.workspace_id,
            url=scoped_path(s.workspace_id, f"/sessions/{s.pk}"),
            last_activity_at=req.created_at,
            agent_slug=s.agent.slug if s.agent_id else "",
            actions=("open",),
            target={"session": str(s.pk)},
            private=private,
        ))
    return out

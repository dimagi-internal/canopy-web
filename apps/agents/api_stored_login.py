"""/api/agents/stored-login-uses — who used an agent's STORED canopy login, and why.

The stored login (the vault's `CANOPY_WEB_PAT`) is a fallback under review: every use of
it is recorded (`apps/tokens/stored_login.py`). This is the read for the people deciding
which uses are legitimate.
"""
from __future__ import annotations

import datetime as dt

from django.http import HttpRequest
from django.utils import timezone
from ninja import Router
from ninja.errors import HttpError

from apps.api.auth import session_auth
from apps.api.route_gates import gate
from apps.tokens.models import AgentStoredLoginUse
from apps.workspaces import permissions as perms

from . import gates
from .models import Agent
from .schemas.stored_login import StoredLoginUseOut

router = Router(auth=session_auth, tags=["agents"])

_DEFAULT_DAYS = 30
_MAX_ROWS = 2000


@router.get("/stored-login-uses", response=list[StoredLoginUseOut],
            summary="Uses of agents' stored canopy logins: route, client, reason, last seen")
@gate("own")  # workspace owners (and superusers) of the agent's workspace; never a token value
def agent_stored_login_uses(request: HttpRequest, since: dt.date | None = None, agent: str = "",
                            limit: int = 500) -> list[StoredLoginUseOut]:
    """Every recorded use of an agent's stored canopy login (its long-lived
    `CANOPY_WEB_PAT`, not a turn's or session's own login), aggregated per day, method,
    route template, REST or MCP, client, address, the client's `X-Canopy-Login-Fallback`
    reason and turn id; newest first. `since` is a date (default 30 days ago); `agent` a
    slug narrows to one agent. Only agents in workspaces where the caller is an owner or
    superuser. An `agent` the caller can see but does not own the workspace of is 403, saying so;
    one it may not know of is 404. Never a token value."""
    slugs = perms.request_read_slugs_with(request, perms.OWN)
    since = since or (timezone.localdate() - dt.timedelta(days=_DEFAULT_DAYS))
    qs = AgentStoredLoginUse.objects.filter(agent__workspace_id__in=slugs, day__gte=since)
    if agent:
        if not Agent.objects.filter(slug=agent, workspace_id__in=slugs).exists():
            found = gates.agent_for_read(request, agent)  # the 404 for an agent the caller may not know of
            raise HttpError(403, f"you can see agent {found.slug} but not its stored-login uses: that list takes "
                                 f"an owner of its workspace, '{found.workspace_id}'")
        qs = qs.filter(agent__slug=agent)
    rows = qs.select_related("agent", "token").order_by("-last_seen")[:max(1, min(limit, _MAX_ROWS))]
    return [StoredLoginUseOut(
        agent=r.agent.slug, agent_name=r.agent.name, workspace=r.agent.workspace_id,
        token_id=r.token_id, token_label=r.token.label if r.token_id else "",
        day=r.day, method=r.method, route=r.route, via=r.via, client=r.client, ip=r.ip,
        reason=r.reason, turn_id=r.turn_id, first_seen=r.first_seen, last_seen=r.last_seen,
        count=r.count, last_status=r.last_status,
    ) for r in rows]

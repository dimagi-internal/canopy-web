"""Uses of an agents' stored canopy login (`apps/tokens/stored_login.py`)."""
from __future__ import annotations

import datetime as dt

from apps.common.schemas import StrictModel


class StoredLoginUseOut(StrictModel):
    """One day's uses of an agent's stored login, by one route, client, address and reason."""

    agent: str
    agent_name: str = ""
    workspace: str
    #: The `PersonalToken` used (its id and label, never its value); None once deleted.
    token_id: int | None = None
    token_label: str = ""
    day: dt.date
    method: str
    #: The URL pattern matched, never the raw path.
    route: str
    #: `rest`, or `mcp` for a canopy-web MCP tool call.
    via: str
    client: str = ""
    ip: str = ""
    #: The client's `X-Canopy-Login-Fallback` code; "" when it said nothing.
    reason: str = ""
    turn_id: str = ""
    first_seen: dt.datetime
    last_seen: dt.datetime
    count: int
    last_status: int = 0


class MachineLoginOut(StrictModel):
    """A short-lived login as the agent, for the machine whose device key signed for it."""

    token: str
    expires_at: dt.datetime
    agent_slug: str
    machine: str

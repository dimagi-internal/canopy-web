"""The MCP servers one turn of an agent is given, generated from the one model: THE generator of what a box tells
its harness about connections as MCP servers (docs/architecture/vault-connections.md). Nothing else decides it.

For each provider the turn can use (`services.providers_for_agent`, then the one connection
`services.connection_for_agent` picks; none while the turn holds a temporary lend for the provider, see `_source`),
every server in the provider's catalog (`mcp_catalog.servers`) that:

- the token's granted scopes reach (at least one of the server's `scopes_supported`), and
- the provider's client takes (for Google, only a connection made with the workspace's agents app),

with its tools split into allowed and denied by the classes the agent is given: every class for its own connection,
the lend's `ConnectionGrant.tool_classes` otherwise. A server none of whose tools is allowed is left out.
A runner turn has no person to answer a provider's confirmation prompts, so a server's `self_url` wins.

No token, no envelope: the box already holds the token (`canopy cred connection-token`), and the harness asks for it
through `--mcp-headers`.
"""
from __future__ import annotations

from dataclasses import dataclass

from . import mcp_catalog, providers, services, temporary
from .models import ConnectionGrant


@dataclass(frozen=True)
class ServerEntry:
    name: str
    provider: str
    server: str
    url: str
    allowed_tools: tuple[str, ...]
    denied_tools: tuple[str, ...]
    tool_classes: tuple[str, ...]
    account_label: str


def _client_takes_mcp(cls, app) -> bool:
    """For a provider with an app per audience (Google), only a connection made with its agents app: that is the
    client marked for AI agents, the only kind its MCP servers take a token from. A person's connection lent to an
    agent was made with the people app, so it keeps its token path and is offered no server."""
    if cls.audiences:
        return app.audience == services.AGENTS
    return True


def classes_for(agent, conn) -> tuple[str, ...]:
    """The tool classes `agent` is given on `conn`: every one on its own, the lend's on one lent to it. For canopy's
    own tools too (`agent_calls`)."""
    if conn.agent_id == agent.pk:
        return mcp_catalog.CLASSES
    grant = ConnectionGrant.objects.filter(connection=conn, agent=agent).first()
    return tuple(grant.tool_classes or ()) if grant is not None else ()


def _source(agent, provider: str, turn) -> tuple[object, list[str], tuple[str, ...], str] | None:
    """(app, granted scopes, classes, account label) of the agent's own or lent connection for `provider`, else
    None. A turn's temporary lend is offered no MCP server: the box stages it in the same per-agent file as the
    agent's connection, so its classes could be paired with another turn's token (the headers helper also
    refuses a temporary token); it keeps its token path (`canopy cred connection-token`)."""
    if temporary.for_turn(agent, provider, turn) is not None:
        return None
    try:
        conn = services.connection_for_agent(agent, provider, turn=turn)
    except services.ConnectionError:
        return None
    return conn.app, conn.scopes.split(), classes_for(agent, conn), conn.account_label


def for_turn(agent, turn) -> list[ServerEntry]:
    names = set(services.providers_for_agent(agent, turn=turn))
    out: list[ServerEntry] = []
    for provider in sorted(names):
        cls = providers.CLASSES.get(provider)
        catalog = mcp_catalog.servers(cls) if cls is not None else ()
        if not catalog:
            continue
        source = _source(agent, provider, turn)
        if source is None:
            continue
        app, scopes, classes, label = source
        if not _client_takes_mcp(cls, app):
            continue
        for server in catalog:
            if server.scopes_supported and not set(scopes) & set(server.scopes_supported):
                continue
            allowed = tuple(t.name for t in server.tools if mcp_catalog.tool_class(cls, t) in classes)
            denied = tuple(t.name for t in server.tools if t.name not in allowed)
            if server.tools and not allowed:
                continue  # nothing it may call: no server, rather than an empty one
            out.append(ServerEntry(name=f"{provider}-{server.key}", provider=provider, server=server.key,
                                   url=server.self_url or server.url, allowed_tools=allowed, denied_tools=denied,
                                   tool_classes=tuple(classes), account_label=label))
    return out

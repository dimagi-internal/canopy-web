"""Which connected tools an agent can write with: what its readiness check holds its rails against
(`agents.facts.for_its_check`, registered from this app's `ready`)."""
from __future__ import annotations

from apps.agents.models import Agent

from . import mcp_catalog, mcp_manifest, salesforce_tools, services

#: canopy's own tools as an agent's harness names their server.
CANOPY_TOOLS = "plugin_canopy_canopy-web"


def write_tools(agent: Agent) -> dict[str, list[str]]:
    """{MCP server, as the agent's harness names it: the tools there that create, change, delete or send}, for the
    accounts connected to this agent and the classes it was given on each."""
    out = {}
    for entry in mcp_manifest.for_turn(agent, None):
        cls = services.providers.CLASSES[entry.provider]
        catalog = {t.name: t for s in mcp_catalog.servers(cls) if s.key == entry.server for t in s.tools}
        writes = sorted(t for t in entry.allowed_tools if mcp_catalog.tool_class(cls, catalog[t]) != "read")
        if writes:
            out[entry.name] = writes
    try:
        conn = services.connection_for_agent(agent, "salesforce")
    except services.ConnectionError:
        return out
    given = mcp_manifest.classes_for(agent, conn)
    writes = sorted(t for t, cls in salesforce_tools.WRITE_TOOLS.items() if cls in given)
    if writes:
        out[CANOPY_TOOLS] = writes
    return out

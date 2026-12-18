"""The canopy-web FastMCP server instance.

Every tool runs AS a person; there is no shared server bearer (a tool run under
one identity would hand every caller that identity's reach). `CanopyPATVerifier`
(`auth.py`) resolves each credential the server accepts — a PAT, an OAuth access
token (an ordinary PAT tied to an `OAuthGrant`, `apps/oauth_server/mcp_oauth.py`),
a confined turn's caller token, an act-as-you token, or a DPoP-proved host-grant
token — and the middleware below narrows which tools each one lists.

Tools are registered as a side effect of importing `apps.mcp.tools`.

Beyond those static tools, `PageActionProvider` contributes the actions
declared by whatever pages the CALLER currently has open — computed per
request, because they differ per user and vanish when a tab closes. See
`apps/mcp/page_tools.py`.

The module exposes:
  * `mcp`            — the FastMCP instance (auth attached)
  * `build_http_app()` — builds the Streamable-HTTP ASGI app (called
    once from config/asgi.py at mount time)
  * `warm()`         — builds the REST-route tools, which are otherwise built
    on first use (config/asgi.py calls it at startup)
"""
from __future__ import annotations

import logging

from fastmcp import FastMCP

from apps.common import thread_context as _thread_context

from .auth import CanopyPATVerifier
from .schema_cache import CachedDereferenceRefsMiddleware

logger = logging.getLogger(__name__)

def _verifier() -> CanopyPATVerifier:
    """The verifier, told the MCP's public URL so a 401 carries
    `WWW-Authenticate: Bearer resource_metadata="…"` — how an MCP client finds
    where to sign in (RFC 9728 §5.1; `apps/oauth_server/mcp_oauth.py`). Without a
    public base URL (dev) the challenge is a bare `Bearer`, as before."""
    from apps.host_grants.client_identity import public_base

    base = public_base()
    return CanopyPATVerifier(resource_base_url=f"{base}/api/mcp" if base else None)


# FastMCP's own `$ref` inlining re-does every tool's schema on every tools/list, on
# the event loop; this one does each schema once (`apps/mcp/schema_cache.py`). Same
# place in the chain as the built-in it replaces: just inside the thread context.
mcp = FastMCP("canopy-web", auth=_verifier(), dereference_schemas=False)
mcp.middleware.append(CachedDereferenceRefsMiddleware())
mcp.middleware.insert(0, _thread_context.mcp_middleware())  # outermost: apps/common/thread_context.py

# A confined session's caller token sees only its profile's canopy tools.
from .turn_scope import TurnScopeMiddleware  # noqa: E402

mcp.add_middleware(TurnScopeMiddleware())

# An act-as-you token (an agent acting as its turn's person, approved with their
# passkey) sees only what its permission covers. See `apps/mcp/act_as_scope.py`.
from .act_as_scope import ActAsScopeMiddleware  # noqa: E402

mcp.add_middleware(ActAsScopeMiddleware())

# A host-grant token (canopy-web as a host of its own MCP) sees only its scopes'
# tools. See `apps/mcp/delegation.py`.
from .delegation import DelegatedScopeMiddleware  # noqa: E402

mcp.add_middleware(DelegatedScopeMiddleware())

# Every connection is told, in `initialize`'s instructions, the canopy tools that fit the
# situation its turn is in (a Slack channel thread, a child session…), and those tools are
# listed as never-deferred. See `apps/mcp/situational.py`.
from .situational import SituationalToolsMiddleware  # noqa: E402

mcp.add_middleware(SituationalToolsMiddleware())

# Registering tools is a side effect of importing the tools package.
from . import tools  # noqa: E402,F401
from .page_tools import PageActionProvider  # noqa: E402

# Dynamic tools: the actions of the pages the caller has open right now.
# Registered AFTER the static tools deliberately — FastMCP resolves static
# components ahead of providers, so a page can never capture a canopy tool
# name even if the `page_` prefix were dropped.
mcp.add_provider(PageActionProvider())

# Every REST route, as a tool (`apps/mcp/api_tools.py`). After the static tools
# for the same reason as the page provider: a hand-written tool keeps its name.
# Built on first use, not at import (seconds of schema work); `warm()` builds it.
from .api_tools import LazyAPIProvider  # noqa: E402

api_provider = LazyAPIProvider()
mcp.add_provider(api_provider)

# No per-agent tools. This server is canopy the PRODUCT (board, sessions,
# turns, runners, mail, every REST route, page actions). It never runs an
# agent on someone's behalf: to use an agent, install its plugin from the
# workspace marketplace and run it in your own Claude Code (`/get-started`).


def warm() -> None:
    """Build the REST-route tools now — what a serving process does before its first
    request (`config/asgi.py`), so no `tools/list` waits on the build."""
    api_provider.warm()


def build_http_app():
    """Build the Streamable-HTTP ASGI app for mounting at /api/mcp/.

    `path="/"` because config/asgi.py mounts this app under the
    /api/mcp prefix; the MCP endpoint then lives at /api/mcp/.

    Stateless (`stateless_http=True`), as are the project and gateway servers: no
    `mcp-session-id` is issued, so any web process or task answers any call. Keep it
    that way unless a tool needs server-initiated messages (sampling, elicitation,
    resource-updated notifications, a standalone GET stream); none does — page and
    app-view updates reach a browser over the realtime socket, not MCP.
    """
    return mcp.http_app(path="/", transport="streamable-http", stateless_http=True)

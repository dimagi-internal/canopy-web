"""
ASGI config for canopy-web project.

It exposes the ASGI callable as a module-level variable named ``application``.

The FastMCP Streamable-HTTP server (apps/mcp) is mounted at /api/mcp/, and each
workspace project's own server at /api/mcp/projects/<workspace>/<handle>/.
Auth is enforced INSIDE the MCP app via FastMCP MultiAuth (per-user PAT +
optional OAuth) — there is no hand-rolled gate here.

Streamable-HTTP requires the MCP app's lifespan to run for session
management. Django's bare ASGI app has no lifespan, so we build a
combined app: a Starlette router that mounts the Django ASGI app at "/"
and the MCP app under /api/mcp, with the MCP app's lifespan wired into
the Starlette app. Starlette owns the ASGI `lifespan` events; Django
sub-mounts only ever see `http`/`websocket` scopes.
"""

import os

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "config.settings.development")

from django.core.asgi import get_asgi_application  # noqa: E402

# Initialize Django (populates the app registry) before importing any
# module that touches ORM models (apps.mcp.server imports tools that
# import services/models).
_django_asgi_app = get_asgi_application()

from channels.routing import ProtocolTypeRouter, URLRouter  # noqa: E402
from starlette.applications import Starlette  # noqa: E402
from starlette.middleware import Middleware  # noqa: E402
from starlette.routing import Mount  # noqa: E402

from apps.canopy_sessions.routing import websocket_urlpatterns as chat_ws_urlpatterns  # noqa: E402
from apps.common.thread_context import PerConnectionThread  # noqa: E402
from apps.listen.routing import websocket_urlpatterns as listen_ws_urlpatterns  # noqa: E402
from apps.mcp.server import build_http_app  # noqa: E402
from apps.mcp.server import warm as _warm_mcp  # noqa: E402
from apps.realtime.channels_auth import RealtimeAuthMiddleware  # noqa: E402
from apps.realtime.late_frames import DropLateFrames  # noqa: E402
from apps.realtime.origin import OriginValidator  # noqa: E402
from apps.realtime.routing import websocket_urlpatterns as realtime_ws_urlpatterns  # noqa: E402
from apps.realtime.unknown_path import UnknownPathConsumer  # noqa: E402
from django.urls import re_path  # noqa: E402

# Last: a path no route above matches is a 4004 close, not URLRouter's
# "No route found" exception, which the ASGI server answers with a 500 that the
# client retries forever (apps/realtime/unknown_path.py).
_websocket_urlpatterns = (
    realtime_ws_urlpatterns + chat_ws_urlpatterns + listen_ws_urlpatterns
    + [re_path(r"", UnknownPathConsumer.as_asgi())]
)

_MCP_PREFIX = "/api/mcp"

# Streamable-HTTP ASGI app. path="/" -> the MCP endpoint is the mount
# root, i.e. /api/mcp/.
_mcp_app = build_http_app()
# The REST-route tools are built on first use (apps/mcp/api_tools.py `LazyAPIProvider`);
# a serving process builds them now, before its first request, as it always has.
_warm_mcp()

# Each workspace project that serves something gets its OWN MCP server at
# /api/mcp/projects/<workspace>/<handle>/ — only its tools, the same sign-in
# (apps/mcp/projects.py). One app serves every project; the dispatcher names it.
from apps.mcp.projects import ProjectMcpDispatch  # noqa: E402
from apps.mcp.projects import build_http_app as build_project_http_app  # noqa: E402

_project_mcp_app = build_project_http_app()

# /api/mcp/projects/ itself: the projects connection, one server that opens any
# project's toolbox on demand (apps/mcp/project_gateway.py).
from apps.mcp.project_gateway import build_http_app as build_gateway_http_app  # noqa: E402

_gateway_mcp_app = build_gateway_http_app()

# The catch-all: HTTP goes to Django as before; WebSocket goes through the
# realtime handshake auth + URL router (apps/realtime). Same shape ace-web uses.
_django_with_ws = ProtocolTypeRouter(
    {
        "http": _django_asgi_app,
        # Origins, not hosts: ALLOWED_HOSTS is `*` here (apps/realtime/origin.py).
        # Each socket gets its own sync thread (apps/common/thread_context.py).
        # A frame sent after the socket closed is dropped (apps/realtime/late_frames.py).
        "websocket": DropLateFrames(PerConnectionThread(OriginValidator(
            RealtimeAuthMiddleware(URLRouter(_websocket_urlpatterns))
        ))),
    }
)

from apps.mcp.delegation import gate as _dpop_gate  # noqa: E402

#: MCP endpoints Claude Code stores without their trailing slash.
_BARE_MCP_PATHS = (_MCP_PREFIX, _MCP_PREFIX + "/projects")


class _McpWithoutSlash:
    """`/api/mcp` reaches the MCP app, not Django.

    Claude Code stores an MCP URL without its trailing slash (`claude mcp add
    … /api/mcp/` becomes `…/api/mcp`), and `Mount("/api/mcp")` matches only
    `/api/mcp/…`, so the bare path would fall through to Django: a 401 with no OAuth
    challenge before sign-in, and a 404 HTML page for every MCP call after it.
    Middleware rather than a wrapper, so `application` stays the
    Starlette app its lifespan and mounts are read from."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] in ("http", "websocket") and scope.get("path") in _BARE_MCP_PATHS:
            path = scope["path"] + "/"
            scope = {**scope, "path": path, "raw_path": path.encode()}
        await self.app(scope, receive, send)


import contextlib  # noqa: E402

from apps.common import health as _health  # noqa: E402
from apps.common import ticks as _ticks  # noqa: E402


@contextlib.asynccontextmanager
async def _lifespan(app):
    """The MCP session manager, the off-request clock (apps/common/ticks.py:
    every app's registered periodic jobs) and the health heartbeat
    (apps/common/health.py), for the life of the process."""
    async with _mcp_app.lifespan(app), _project_mcp_app.lifespan(app), _gateway_mcp_app.lifespan(app):
        async with _ticks.running(), _health.heartbeat():
            yield


application = Starlette(
    # /health/ is answered on the event loop, ahead of routing and Django, so the
    # ALB check cannot queue behind slow requests (apps/common/health.py).
    middleware=[Middleware(_health.HealthMiddleware), Middleware(_McpWithoutSlash)],
    routes=[
        # The DPoP gate: a host-grant token (canopy-web as a host of its own
        # MCP, apps/host_grants/self_host.py) arrives as `Authorization: DPoP`; the
        # gate verifies the proof and hands FastMCP a plain bearer. Every other
        # request passes through untouched.
        # A project's own server, ahead of the main one so its prefix wins.
        Mount(_MCP_PREFIX + "/projects", app=PerConnectionThread(_dpop_gate(ProjectMcpDispatch(_project_mcp_app, gateway=_gateway_mcp_app)))),
        Mount(_MCP_PREFIX, app=PerConnectionThread(_dpop_gate(_mcp_app))),
        # Django + realtime WS handle everything else (mounted last as catch-all).
        Mount("/", app=_django_with_ws),
    ],
    # Run the MCP session-manager lifespan (and the off-request clock) for the whole process.
    lifespan=_lifespan,
)



# Strip a path prefix from incoming scopes so the mounts above (MCP at /api/mcp,
# Django at /) match. On labs that is the LEGACY prefix: canopy is served at the
# root of canopy.dimagi.com, and only the old address
# (labs.connect.dimagi.com/canopy) arrives prefixed — CANOPY_STRIP_PREFIX names
# it without FORCE_SCRIPT_NAME, which would make Django generate prefixed URLs
# for the new address too. See config/asgi_prefix.py. No-op where both are
# unset (dev/CI).
from config.asgi_prefix import StripScriptName  # noqa: E402

_script_name = os.environ.get("CANOPY_STRIP_PREFIX", "") or os.environ.get("FORCE_SCRIPT_NAME", "")
if _script_name:
    application = StripScriptName(application, _script_name)

# Everything loaded so far (Django's apps, URL patterns, the MCP tool catalogues) lives
# for the life of the process. Freeze it out of the collector, so a full collection
# scans only what requests made: on one vCPU a full pass over the whole heap stalled a
# request in flight by ~100ms (a keeper's poll measured 134ms, 262ms when one landed).
import gc  # noqa: E402

gc.collect()
gc.freeze()

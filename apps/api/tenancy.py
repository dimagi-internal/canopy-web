"""Tenant (workspace) resolution for the /api surface.

Scoped routers are mounted ONCE, flat (``/api/agents/...``) — that keeps the
OpenAPI schema single + clean. The canonical tenant URL ``/api/w/{ws}/agents/...``
is served by this middleware, which:

  * verifies the caller is a member of ``{ws}`` (non-member → 404, no leak),
  * stashes ``request.workspace_slug = ws``,
  * strips the ``/w/{ws}`` segment so the request reroutes to the flat mount.

Legacy flat ``/api/agents/...`` calls (existing PAT / plugin callers) fall
through untouched: ``workspace_slug`` stays ``None`` and the handler applies its
pre-tenancy default-workspace logic (non-breaking).

Handlers read ``getattr(request, "workspace_slug", None)``: truthy pins the
tenant; ``None`` means flat/compat.
"""
from __future__ import annotations

import re

from django.http import HttpRequest, HttpResponse

from apps.api.errors import problem_response
from apps.workspaces import services as wsvc

_WS_RE = re.compile(r"^/api/w/(?P<ws>[^/]+)(?P<rest>/.*)$")


#: The only tenant routes a guest reaches through ``/api/w/{ws}/``: the chat routes canopy's own panel calls.
_GUEST_PANEL_PREFIX = "/canopy-sessions/"


def _guest_in_own_panel(request: HttpRequest, ws: str, rest: str) -> bool:
    """A guest (an app member) of `ws` whose token is canopy's own panel on a page of an app of `ws`
    (the token's `page_app`, which minting gives only to someone whose scope names that app), calling a
    chat route. The panel addresses its workspace as ``/api/w/{ws}/canopy-sessions/``; the handlers below
    decide the rest (a guest starts a chat only with that app's agent, re-checking the app's scope)."""
    if not rest.startswith(_GUEST_PANEL_PREFIX) or not getattr(request, "own_panel", False):
        return False
    slug, _, key = (getattr(request, "page_app", "") or "").partition("/")
    return bool(key) and slug == ws and wsvc.is_member(request.user, ws, include_guests=True)


def _problem_404(detail: str) -> HttpResponse:
    return problem_response(404, detail=detail)


class WorkspaceResolveMiddleware:
    """Gate + strip the ``/api/w/{ws}/`` prefix, then reroute to the flat mount.

    Runs after auth middleware (so ``request.user`` is resolved for session +
    PAT) and before URL resolution, so the path rewrite reroutes cleanly.
    Anonymous callers are left for LoginRequiredMiddleware (401)."""

    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        request.workspace_slug = None  # type: ignore[attr-defined]
        m = _WS_RE.match(request.path_info)
        if m:
            user = getattr(request, "user", None)
            if user is not None and user.is_authenticated:
                ws = m.group("ws")
                if not (wsvc.is_member(user, ws) or _guest_in_own_panel(request, ws, m.group("rest"))):
                    return _problem_404(f"workspace '{ws}' not found")
                request.workspace_slug = ws  # type: ignore[attr-defined]
                flat = "/api" + m.group("rest")  # strip /w/{ws} → reroute to flat mount
                request.path = flat
                request.path_info = flat
        return self.get_response(request)

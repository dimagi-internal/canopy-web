"""Static docs UI views — Scalar (primary) and Redoc (reference) — and the site's 404.

Scalar fetches /api/openapi.json client-side and renders it; no
Python deps needed beyond Django.
"""
from __future__ import annotations

from django.http import HttpRequest, HttpResponse
from django.views.defaults import page_not_found

from apps.api import nearest
from apps.api.errors import TYPE_NOT_FOUND, problem_response

_SCALAR_HTML = """<!doctype html>
<html>
<head>
  <title>canopy-web API — Scalar</title>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
</head>
<body>
  <script id="api-reference" data-url="/api/openapi.json"></script>
  <script>
    var configuration = {
      theme: "default",
      layout: "modern",
      hideDownloadButton: false,
      searchHotKey: "k",
    };
    document.getElementById("api-reference").dataset.configuration =
      JSON.stringify(configuration);
  </script>
  <script src="https://cdn.jsdelivr.net/npm/@scalar/api-reference"></script>
</body>
</html>
"""

_REDOC_HTML = """<!doctype html>
<html>
<head>
  <title>canopy-web API — Redoc</title>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <style>body { margin: 0; padding: 0; }</style>
</head>
<body>
  <redoc spec-url="/api/openapi.json"></redoc>
  <script src="https://cdn.jsdelivr.net/npm/redoc/bundles/redoc.standalone.js"></script>
</body>
</html>
"""


def scalar_docs(request: HttpRequest) -> HttpResponse:
    return HttpResponse(_SCALAR_HTML, content_type="text/html; charset=utf-8")


def redoc_docs(request: HttpRequest) -> HttpResponse:
    return HttpResponse(_REDOC_HTML, content_type="text/html; charset=utf-8")


def not_found(request: HttpRequest, exception: Exception) -> HttpResponse:
    """``handler404``: an ``/api/`` address no route matches answers problem+json, like every error there.

    A malformed ``{uuid:…}`` never reaches its route, so without this a route that declares its 404
    answered Django's HTML page instead. The detail names the closest routes (`apps/api/nearest.py`)."""
    if request.path_info.startswith("/api/"):
        return problem_response(404, type=TYPE_NOT_FOUND, title="Not found",
                                detail=nearest.said(request.path_info, request.method or "",
                                                    pinned=bool(getattr(request, "workspace_slug", None))),
                                instance=request.path)
    return page_not_found(request, exception)

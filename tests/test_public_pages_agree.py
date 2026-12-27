"""A page a signed-out visitor may open is public in the browser's lists and in the server's.

The browser keeps `isPublicLinkRoute` twice (`auth/publicLinkRoutes.test.ts` holds those two together) and the shared
viewers in `SCOPED_VIEWER_RE`; the server has its own in `apps/common/middleware.py`. A page on only one side sends its
visitor to sign in."""
from __future__ import annotations

import re
from pathlib import Path

import pytest
from django.contrib.auth.models import AnonymousUser
from django.http import HttpResponse
from django.test import RequestFactory

from apps.common import middleware

pytestmark = pytest.mark.guard

SRC = Path(__file__).resolve().parents[1] / "frontend" / "src"
VIEWERS = re.compile(r"\(((?:[a-z-]+\|)+[a-z-]+)\)")
#: Public on the server only, and why.
SERVER_ONLY = {
    "/listen": "its shell loads signed out to take the pairing secret from the link, then the app sends you to sign in",
    "/robots.txt": "a file for crawlers, not a page of the app",
    "/sitemap.xml": "a file for crawlers, not a page of the app",
}


def _browser_routes() -> tuple[set[str], set[str]]:
    """(pages named whole, prefixes) of the browser's `isPublicLinkRoute`."""
    source = (SRC / "auth" / "AuthProvider.tsx").read_text(encoding="utf-8")
    body = source.split("function isPublicLinkRoute", 1)[1].split("\n}", 1)[0]
    return set(re.findall(r"===\s*'([^']+)'", body)), set(re.findall(r"startsWith\('([^']+)'\)", body))


def _viewers(pattern: str) -> set[str]:
    return set(VIEWERS.search(pattern)[1].split("|"))


def _served_signed_out(path: str) -> bool:
    request = RequestFactory().get(path)
    request.user = AnonymousUser()
    answer = middleware.LoginRequiredMiddleware(lambda _r: HttpResponse("the page"))(request)
    return answer.status_code == 200


def test_every_public_page_of_the_browser_is_served_to_a_signed_out_visitor(settings):
    settings.REQUIRE_AUTH = True
    pages, prefixes = _browser_routes()
    assert "/about" in pages and "/invite/" in prefixes, "the browser's list was not found where this reads it"
    assert not _served_signed_out("/supervisor")
    bounced = sorted(p for p in pages | {f"{prefix}x" for prefix in prefixes} if not _served_signed_out(p))
    assert not bounced, (f"public in the browser, but the server sends a signed-out visitor to sign in: {bounced}. "
                         "Add them to apps/common/middleware.py")


def test_every_public_page_of_the_server_is_public_in_the_browser():
    pages, prefixes = _browser_routes()
    missing = sorted(p for p in middleware._PUBLIC_PAGES - pages - set(SERVER_ONLY)
                     if not p.startswith(tuple(prefixes)))
    assert not missing, (f"public on the server, but the browser sends a signed-out visitor to sign in: {missing}. Add "
                         "them to isPublicLinkRoute in auth/AuthProvider.tsx and api/client.v2.ts, or to SERVER_ONLY")
    assert not set(SERVER_ONLY) - middleware._PUBLIC_PAGES, "SERVER_ONLY names a page the server no longer serves"


def test_the_shared_viewers_are_the_same_on_both_sides():
    source = (SRC / "lib" / "scopedLinks.ts").read_text(encoding="utf-8")
    browser = _viewers(source.split("SCOPED_VIEWER_RE =", 1)[1].split("\n\n", 1)[0].replace("(?:teams", ""))
    assert browser == _viewers(middleware._SCOPED_VIEWER.pattern)

"""Every chrome-less public surface must pass the login-middleware allowlist.

There are THREE allowlists for these routes and they can silently disagree:

  apps/common/middleware.py       whether the SERVER serves the request
  frontend/src/api/client.v2      whether a 401 bounces the browser to Google
  frontend/src/auth/AuthProvider  what gets painted

`/narrative/` shipped in the two frontend lists and NOT in the middleware, so an
anonymous reader loaded the shared arc fine and hit a Google login the moment
they clicked "Read the scenes" — the exact link a domain expert was about to be
sent. Nothing caught it: the API answered the token correctly, and the page only
rendered for me because my browser held an authenticated session.

Note this asserts against the ALLOWLIST PREDICATE, not an HTTP status. The test
settings disable REQUIRE_AUTH, so a status-code test passes for every route and
would prove nothing — the first version of this file did exactly that.

The frontend half of the guard is frontend/src/auth/publicLinkRoutes.test.ts.
"""
from __future__ import annotations

import pytest

from apps.common.middleware import (
    _is_artifact_api,
    _is_ddd_release_link,
    _is_flat_artifact,
    _is_invite_link,
    _is_public,
    _is_public_page,
    _is_recipe_run_share_link,
    _is_scoped_viewer,
    _is_storyboard_link,
)


class _Req:
    """The minimum LoginRequiredMiddleware's predicates read off a request."""

    def __init__(self, path: str, method: str = "GET"):
        self.path = path
        self.method = method


def _allowlisted(path: str, method: str = "GET") -> bool:
    """Mirrors the disjunction in LoginRequiredMiddleware.__call__."""
    request = _Req(path, method)
    return (
        _is_public(path)
        or _is_public_page(path)
        or _is_artifact_api(request)
        or _is_scoped_viewer(path)
        or _is_flat_artifact(path)
        or _is_ddd_release_link(request)
        or _is_recipe_run_share_link(request)
        or _is_storyboard_link(request)
        or _is_invite_link(request)
    )


# Every surface mounted outside the app shell. A new one belongs here the day it
# ships — being served while logged out is the entire point of a share link.
PUBLIC_PATHS = [
    "/w/connect/storyboard/ecf-supply",
    "/w/connect/narrative/verified-monitoring",
    "/w/connect/ddd-release/verified-monitoring/verified-monitoring-2026-07-26-001",
    "/w/connect/review/00000000-0000-0000-0000-000000000000/",
    "/w/connect/share/any-token",
    # A shared recipe run: the page and the one anonymous read it makes.
    "/w/connect/recipe-share/any-token",
    "/api/recipes/shared/any-token/",
    "/api/harness/drills/1/report",
    "/w/connect/walkthrough/00000000-0000-0000-0000-000000000000",
    "/w/connect/walkthrough/00000000-0000-0000-0000-000000000000/content",
    # A team's public link, at the team's nested address under its workspace.
    "/w/strategy/teams/virtual-board-94a5/share/any-token",
    # The retired flat addresses serve only "this link no longer works"; a
    # signed-out reader must be told so, not sent to sign in first.
    "/review/00000000-0000-0000-0000-000000000000/",
    "/share/any-token",
    "/walkthrough/00000000-0000-0000-0000-000000000000",
    "/storyboard/ecf-supply",
    "/narrative/verified-monitoring",
    "/ddd-release/verified-monitoring/verified-monitoring-2026-07-26-001",
    "/invite/any-token",
    "/api/storyboards/ecf-supply",
    "/api/storyboards/ecf-supply/narratives/verified-monitoring",
    "/api/storyboards/ecf-supply/feedback",
    "/about",
    "/about/brain",
    "/get-started",
    "/listen",
    "/api/system/public-stats",
    "/robots.txt",
    "/sitemap.xml",
]


@pytest.mark.parametrize("path", PUBLIC_PATHS)
def test_a_public_surface_is_allowlisted(path):
    assert _allowlisted(path), (
        f"{path} is not allowlisted, so an anonymous visitor is redirected to "
        f"Google. Add it in apps/common/middleware.py."
    )


# The allowlist must stay an ALLOWLIST. Without these, a regression that
# admitted everything would make every test above pass for the wrong reason.
GATED_PATHS = [
    "/supervisor",
    "/activity",
    "/settings",
    "/sessions",
    "/w/dimagi",
    "/w/dimagi/walkthroughs",
    "/w/dimagi/storyboards",
    "/w/dimagi/recipes",
    "/w/dimagi/recipes/rfi-outreach/runs/rfi-outreach-2026-12-04-001",
    "/api/recipes/",
    "/api/recipes/runs/rfi-outreach-2026-12-04-001/",
    "/w/dimagi/agents",
    "/w/strategy/teams/virtual-board-94a5/team",
    "/w/strategy/teams/virtual-board-94a5/agents",
    "/w/dimagi/ddd/verified-monitoring",
    "/ddd/verified-monitoring",
    "/api/walkthroughs/",
    "/api/reviews/",
    "/api/agents/",
    "/api/feedback/",
    # "/about" is an EXACT match, not a prefix — a future route that merely
    # begins "/about" must not become public as a side effect (C8).
    "/about-billing",
    "/aboutus",
    "/get-started-now",
    "/get-started/x",
    "/listen/x",
    "/api/listen/runners",
]


@pytest.mark.parametrize("path", GATED_PATHS)
def test_an_authenticated_surface_is_not_allowlisted(path):
    assert not _allowlisted(path), f"{path} is reachable without login"


def test_the_ddd_console_is_gated_even_though_ddd_release_is_public():
    """A prefix check that was too loose here would expose the operator console."""
    assert _allowlisted("/w/connect/ddd-release/x/y")
    assert not _allowlisted("/ddd/x")
    assert not _allowlisted("/w/connect/ddd/x/y")
    assert not _allowlisted("/api/ddd/narratives/x/")

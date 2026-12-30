"""A wrong API address is answered with the routes it is closest to (`apps/api/nearest.py`)."""
from __future__ import annotations

import re

import pytest
from django.contrib.auth.models import User
from django.test import Client

from apps.api import nearest
from apps.workspaces import services as wsvc
from apps.workspaces.models import WorkspaceMembership
from apps.workspaces.testing import a_workspace

pytestmark = pytest.mark.django_db


@pytest.fixture
def caller():
    user = User.objects.create_user("cal", "cal@dimagi.com", "pw")
    wsvc.ensure_member(a_workspace("teal"), user, WorkspaceMembership.EDITOR)
    c = Client()
    c.force_login(user)
    return c


def _detail(client, path, method="get"):
    r = getattr(client, method)(path)
    assert (r.status_code, r["content-type"]) == (404, "application/problem+json"), r.content
    return r.json()["detail"]


SCHEDULES = "GET, POST /api/agents/{slug}/schedules/"


@pytest.mark.parametrize("path", [
    "/api/agents/ada/schedule/",                      # a word mistyped
    "/api/teal/agents/ada/schedules/",                # the workspace without its /w
    "/api/agents/w/teal/ada/schedules/",              # ... in the wrong place
    "/api/workspaces/teal/agents/ada/schedules/",     # ... as if the list were under it
    "/api/agents/ada/w/teal/schedules/",
])
def test_a_wrong_address_names_the_right_route_and_where_a_workspace_goes(caller, path):
    said = _detail(caller, path)
    assert said.startswith(f"no API route matches this address. Closest: {SCHEDULES}")
    assert "/api/w/{workspace}/" in said and "/api/openapi.json" in said


def test_a_route_that_ends_without_a_slash_is_named_that_way(caller):
    assert "Closest: GET /api/harness/turns/{turn_id}." in _detail(caller, "/api/harness/turns/abc/")


def test_an_address_in_a_workspace_is_corrected_in_that_workspace(caller):
    said = _detail(caller, "/api/w/teal/agents/ada/schedule/")
    assert "Closest: GET, POST /api/w/{workspace}/agents/{slug}/schedules/" in said


def test_a_value_of_the_wrong_kind_names_the_kind_the_route_takes(caller):
    said = _detail(caller, "/api/me/act-as-requests/null,null/collect", "post")
    assert "Closest: POST /api/me/act-as-requests/{uuidstr:request_id}/collect" in said


@pytest.mark.parametrize("path", ["/api/no/such/route", "/api/wp-admin/setup.php", "/api/", "/api/w",
                                  "/api/" + "x" * 5000, "/api/" + "agents/" * 200])
def test_an_address_like_none_is_given_no_guess(caller, path):
    said = nearest.said(path)
    assert "Closest" not in said and "/api/openapi.json" in said


def test_it_names_only_documented_routes_and_repeats_nothing_the_caller_wrote(caller):
    from apps.api.api import api

    documented = set(api.shared_openapi_schema()["paths"])
    named = {re.sub(r"\{[a-z]+:", "{", "/api" + template) for _, template, _ in nearest._routes()}
    assert named == documented
    assert "zebra" not in _detail(caller, "/api/agents/zebra/schedule/")

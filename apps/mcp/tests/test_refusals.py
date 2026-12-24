"""A refused MCP call is not one of canopy's own problems; a failed one is."""
from __future__ import annotations

import contextlib
import logging

import httpx2
import pytest
from asgiref.sync import async_to_sync
from canopy_sdk import errors as sdk
from django.contrib.auth import get_user_model
from django.test import override_settings
from fastmcp.exceptions import ToolError, ValidationError
from fastmcp.server.auth import AccessToken
from fastmcp.server.providers.openapi.components import OpenAPITool
from mcp.server.auth.middleware.auth_context import AuthenticatedUser, auth_context_var

from apps.host_grants import host_gateway
from apps.mcp.refusals import Refusal, as_tool_error
from apps.mcp.server import mcp
from tests.fixtures import site_gateway as sg


@contextlib.contextmanager
def as_user(user):
    access = AccessToken(token="t", client_id=str(user.pk), scopes=["canopy:user"],
                         claims={"sub": str(user.pk), "user_id": user.pk, "email": user.email})
    tok = auth_context_var.set(AuthenticatedUser(access))
    try:
        yield
    finally:
        auth_context_var.reset(tok)


@pytest.fixture()
def counted(monkeypatch):
    """The classes canopy's reporter counts while the test runs."""
    monkeypatch.setattr(sdk.Reporter, "start", lambda self: None)
    reporter = sdk.install(None, heartbeat=False)
    yield lambda: [group["type"] for group in reporter._groups.values()]
    sdk.uninstall()


@pytest.fixture()
def person(db):
    return get_user_model().objects.create_user(username="p", email="p@dimagi.com")


def _call(name, args):
    return async_to_sync(mcp.call_tool)(name, args)


def test_a_404_is_told_to_the_caller_and_not_counted(person, counted):
    with as_user(person), pytest.raises(ToolError, match="404"):
        _call("list_schedules", {"slug": "no-such-agent"})
    assert counted() == []


@override_settings(MCP_WRITE_LIMIT=0)
def test_a_rate_limited_write_is_not_counted(person, counted):
    with as_user(person), pytest.raises(ToolError, match="rate limit"):
        _call("run_schedule_now", {"slug": "eva", "schedule_id": 1})
    assert counted() == []


def test_a_call_that_breaks_is_still_counted(person, counted, monkeypatch):
    async def broken(self, arguments):
        raise RuntimeError("boom")

    monkeypatch.setattr(OpenAPITool, "run", broken)
    with as_user(person), pytest.raises(ToolError, match="boom"):
        _call("list_schedules", {"slug": "eva"})
    assert counted() == ["fastmcp.exceptions.ToolError"]


def test_a_site_tool_refused_for_want_of_a_permission_is_not_counted(db, counted):
    w = sg.world()
    with sg.visitor(w), pytest.raises(ToolError, match="back on the page"):
        _call("site_tools", {})
    assert counted() == []


@pytest.mark.parametrize("step", ["resolve_waiting", "list_tools"])
@pytest.mark.parametrize("code, problems", [
    ("expired", []),
    ("not_allowed", []),
    ("host_unreachable", ["fastmcp.exceptions.ToolError"]),
    ("no_client_key", ["fastmcp.exceptions.ToolError"]),
    ("bad_resource", ["fastmcp.exceptions.ToolError"]),
])
def test_a_site_tool_counts_only_what_is_broken(db, counted, monkeypatch, step, code, problems):
    async def refuses(*args, **kwargs):
        raise host_gateway.GatewayRefusal(code, "the words for the agent")

    w = sg.world()
    sg.grant(w)
    monkeypatch.setattr(host_gateway, step, refuses)
    with sg.visitor(w), pytest.raises(ToolError, match="the words for the agent"):
        _call("site_tools", {})
    assert counted() == problems


def _answer(status):
    request = httpx2.Request("GET", "https://x/")
    return httpx2.HTTPStatusError(f"HTTP error {status}", request=request,
                                  response=httpx2.Response(status, request=request))


@pytest.mark.parametrize("exc, level", [
    (_answer(404), logging.WARNING),
    (_answer(422), logging.WARNING),
    (_answer(500), logging.ERROR),
    (_answer(503), logging.ERROR),
    (httpx2.ReadTimeout("slow"), logging.ERROR),
    (ValidationError("missing", log_level=logging.WARNING), logging.WARNING),
])
def test_the_level_each_outcome_is_logged_at(exc, level):
    made = as_tool_error(exc)
    assert (made.log_level, str(made)) == (level, str(exc))
    assert isinstance(made, Refusal) == (isinstance(exc, httpx2.HTTPStatusError) and level == logging.WARNING)

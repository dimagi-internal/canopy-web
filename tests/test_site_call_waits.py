"""An agent's call to a slow site tool is waited for; everything else about a site is given up on soon."""
from __future__ import annotations

import asyncio
import json
import logging

import httpx2
import pytest
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from apps.host_grants import host_gateway
from tests.fixtures import site_gateway as sg

pytestmark = pytest.mark.django_db

w = pytest.fixture(sg.world)


class SlowHost:
    """A site whose one tool takes `seconds`, and the read timeout canopy put on each request."""

    def __init__(self, seconds: float = 0.0):
        self.reads: dict[str, float] = {}
        server = FastMCP("slow")

        @server.tool
        async def marketplace_rounds_list() -> dict:
            await asyncio.sleep(seconds)
            return {"rounds": []}

        self.inner = server.http_app(path="/mcp/", stateless_http=True, json_response=True)
        self.app = httpx2.ASGITransport(app=self.inner)

    def lifespan(self):
        return self.inner.router.lifespan_context(self.inner)

    async def handle_async_request(self, request):
        if request.method == "POST":
            self.reads[json.loads(request.content)["method"]] = request.extensions["timeout"]["read"]
        return await self.app.handle_async_request(request)

    async def aclose(self):
        pass


def _site_call(w, monkeypatch, host):
    monkeypatch.setattr(host_gateway, "_transport_override", host)
    sg.grant(w)
    with sg.visitor(w):
        return sg.call(host, "site_call", {"tool": "marketplace_rounds_list", "arguments": {}})


def test_only_the_tool_call_itself_may_take_minutes(w, monkeypatch):
    host = SlowHost()
    assert _site_call(w, monkeypatch, host).structured_content["structured"] == {"rounds": []}
    assert host.reads.pop("tools/call") > host_gateway.CALL_SECONDS > host_gateway.READ_SECONDS
    assert host.reads and set(host.reads.values()) == {host_gateway.READ_SECONDS}


def test_a_call_that_outlasts_the_wait_says_it_may_still_be_running(w, monkeypatch, caplog):
    monkeypatch.setattr(host_gateway, "CALL_SECONDS", 0.3)
    with caplog.at_level(logging.WARNING, "apps.host_grants.host_gateway"), \
            pytest.raises(ToolError, match="may still finish there"):
        _site_call(w, monkeypatch, SlowHost(seconds=3))
    line = next(r.getMessage() for r in caplog.records if "site call failed" in r.getMessage())
    assert "site=connect-labs tool=marketplace_rounds_list" in line and sg.HOST_TOKEN not in line


def test_a_site_that_is_down_is_said_to_be_down(w, monkeypatch):
    class Down(SlowHost):
        async def handle_async_request(self, request):
            raise httpx2.ConnectError("refused", request=request)

    with pytest.raises(ToolError, match="did not answer"):
        _site_call(w, monkeypatch, Down())

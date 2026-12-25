"""Every request canopy makes to a connected site leaves through one guarded way, whichever caller makes it.

Sign-in (metadata, token), the reply webhook, a client's revocation webhook, the site's MCP server and Test connection,
each against a real HTTPS server: one lookup per request, connected to the address that lookup gave, no redirect
followed. What the way out itself refuses is tests/test_site_discovery_fetch.py.
"""
from __future__ import annotations

import json
import socket
import threading
import time

import pytest
import uvicorn
from asgiref.sync import async_to_sync
from django.core.cache import cache
from fastmcp import FastMCP

from apps.contacts import hcp_webhooks
from apps.embedding import connection_test, jwks
from apps.host_grants import host_gateway, host_grants, outbound, reply_relay
from tests.fixtures.https_site import HOST, PUBLIC, cert, https_site  # noqa: F401 — fixtures

ORIGIN = f"https://{HOST}"
INSIDE = "169.254.169.254"


@pytest.fixture
def site(https_site):  # noqa: F811 — the imported fixture
    cache.clear()
    return https_site


def _metadata(origin=ORIGIN) -> bytes:
    return json.dumps({"issuer": origin, "token_endpoint": f"{origin}/token",
                       "grant_types_supported": ["urn:ietf:params:oauth:grant-type:jwt-bearer"],
                       "token_endpoint_auth_methods_supported": ["private_key_jwt"],
                       "dpop_signing_alg_values_supported": ["EdDSA", "ES256"]}).encode()


#: Each caller that sends one request: how to make it, and what it raises when it may not.
CALLERS = {
    "metadata": lambda url: outbound.get_json(url, what="host metadata URL"),
    "token": lambda url: outbound.post_form(url, {"a": "b"}, headers={}, what="token endpoint"),
    "reply": lambda url: reply_relay._post(url, "a.signed.reply"),
    "revocation": lambda url: hcp_webhooks._post(url, b"{}", {"HCP-Delivery-Id": "1"}),
    "test connection": connection_test._fetch_json,
}


@pytest.fixture(params=CALLERS, ids=lambda name: name.replace(" ", "-"))
def call(request):
    return CALLERS[request.param]


def test_each_looks_the_name_up_once_and_connects_to_that_answer(site, call):
    site.answers["/x"] = (200, {}, b"{}")
    answers = iter([[PUBLIC]])
    site.dns = lambda host: next(answers, [INSIDE])      # a second lookup would get the inside address
    call(f"{ORIGIN}/x")
    assert site.lookups == [HOST] and site.connected == [PUBLIC]


@pytest.mark.parametrize("url, dns", [
    (f"{ORIGIN}/x", [INSIDE]), (f"{ORIGIN}/x", [PUBLIC, "10.0.0.5"]), (f"http://{HOST}/x", [PUBLIC]),
    (f"https://user:pw@{HOST}/x", [PUBLIC]), ("https://[", [PUBLIC]), (f"https://{HOST}:x/", [PUBLIC]),
])
def test_each_refuses_an_address_it_may_not_reach(site, call, url, dns):
    site.dns = lambda host: dns
    with pytest.raises(Exception) as refused:
        call(url)
    assert type(refused.value).__name__ in ("OutboundError", "FetchError", "OSError")
    assert site.connected == []


def test_a_port_of_the_sites_own_still_works(site, call):
    site.answers["/x"] = (200, {}, b"{}")
    call(f"{ORIGIN}:8443/x")
    assert site.ports == [8443] and site.asked[0][1]["host"] == f"{HOST}:8443"


def test_an_address_that_does_not_answer_gives_way_to_the_next(site, call):
    site.answers["/x"] = (200, {}, b"{}")
    site.dns = lambda host: ["93.184.216.99", PUBLIC]
    site.dead = {"93.184.216.99"}
    call(f"{ORIGIN}/x")
    assert site.connected == ["93.184.216.99", PUBLIC] and len(site.asked) == 1


def test_no_redirect_is_followed(site):
    site.answers["/x"] = (302, {"Location": f"{ORIGIN}/y"}, b"")
    with pytest.raises(outbound.OutboundError, match="302"):
        CALLERS["metadata"](f"{ORIGIN}/x")
    with pytest.raises(outbound.OutboundError, match="redirected"):
        CALLERS["token"](f"{ORIGIN}/x")
    # For a webhook the 30x is the delivery's answer.
    assert CALLERS["reply"](f"{ORIGIN}/x") == 302 and CALLERS["revocation"](f"{ORIGIN}/x") == 302
    assert set(site.paths) == {"/x"}


def test_a_token_request_arrives_as_a_form_and_its_answer_is_read_whatever_the_status(site):
    site.answers["/token"] = (400, {"dpop-nonce": "n1"}, b'{"error": "use_dpop_nonce"}')
    status, body, headers = outbound.post_form(
        f"{ORIGIN}/token", {"scope": "a b", "none": None}, headers={"DPoP": "proof"})
    assert (status, body) == (400, {"error": "use_dpop_nonce"})
    assert headers.get("DPoP-Nonce") == "n1", "a server may write the name in any case"
    assert site.bodies == [b"scope=a+b"]
    sent = site.asked[0][1]
    assert sent["dpop"] == "proof" and sent["content-type"] == "application/x-www-form-urlencoded"
    assert sent["user-agent"].startswith("dimagi-canopy/")


def test_a_webhook_gets_the_body_and_a_long_answer_is_not_a_failure(site):
    """Reading it would turn a delivered reply into a retry, and the site would get it twice."""
    site.answers["/hook"] = (200, {}, b"x" * 2_000_000)
    assert reply_relay._post(f"{ORIGIN}/hook", "a.signed.reply") == 200
    assert hcp_webhooks._post(f"{ORIGIN}/hook", b'{"a":1}', {"HCP-Signature": "s"}) == 200
    assert site.bodies == [b"a.signed.reply", b'{"a":1}'] and site.asked[1][1]["hcp-signature"] == "s"


def test_sign_in_finds_the_token_endpoint(site):
    site.answers["/.well-known/oauth-authorization-server"] = (200, {}, _metadata())
    assert host_grants.discover(ORIGIN)["token_endpoint"] == f"{ORIGIN}/token"


# --- the site's MCP server --------------------------------------------------------------------


@pytest.fixture
def mcp_site(site, cert):  # noqa: F811 — the imported fixture
    """A real MCP server over TLS at the site's address."""
    server = FastMCP("site")

    @server.tool
    def hello(name: str) -> str:
        return f"hello {name}"

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    uv = uvicorn.Server(uvicorn.Config(server.http_app(path="/mcp/", stateless_http=True, json_response=True),
                                       ssl_certfile=str(cert), log_level="error"))
    thread = threading.Thread(target=uv.run, kwargs={"sockets": [sock]}, daemon=True)
    thread.start()
    deadline = time.monotonic() + 20
    while not uv.started and time.monotonic() < deadline:
        time.sleep(0.02)
    site.serving = sock.getsockname()
    yield site
    uv.should_exit = True
    thread.join(10)


def _ctx(resource=f"{ORIGIN}/mcp/"):
    return host_gateway.SiteContext(turn_id="t", agent_slug="a", site="a-site", resource=resource, scope="",
                                    expires_at=None, ceiling=[], _token="token")


@pytest.fixture
def unsigned(monkeypatch):
    """The proofs are other tests' business; this server asks for none."""
    monkeypatch.setattr(host_gateway, "_auth", lambda *a, **k: None)


@pytest.mark.parametrize("port", ["", ":8443"])
def test_the_mcp_server_is_reached_at_the_vetted_address_by_its_own_name(mcp_site, unsigned, port):
    answers = iter([[PUBLIC]])
    mcp_site.dns = lambda host: next(answers, [INSIDE])
    tools = async_to_sync(host_gateway.list_tools)(_ctx(f"{ORIGIN}{port}/mcp/"))
    assert [t["name"] for t in tools] == ["hello"]
    assert mcp_site.lookups == [HOST] and set(mcp_site.connected) == {PUBLIC}
    assert set(mcp_site.ports) == {int(port[1:] or 443)}


def test_a_dead_address_of_the_mcp_server_gives_way_to_the_next(mcp_site, unsigned):
    mcp_site.dns = lambda host: ["93.184.216.99", PUBLIC]
    mcp_site.dead = {"93.184.216.99"}
    assert async_to_sync(host_gateway.list_tools)(_ctx())


def test_an_mcp_server_at_a_private_address_is_refused_by_name(site, unsigned):
    site.dns = lambda host: [INSIDE]
    with pytest.raises(host_gateway.GatewayRefusal) as refused:
        async_to_sync(host_gateway.list_tools)(_ctx())
    assert refused.value.code == "bad_resource" and site.connected == []


def test_an_mcp_server_whose_certificate_is_another_names_is_refused(mcp_site, unsigned):
    """Connecting by address must not stop the certificate being checked against the site's name."""
    with pytest.raises(host_gateway.GatewayRefusal):
        async_to_sync(host_gateway.list_tools)(_ctx("https://other.example.org/mcp/"))
    assert mcp_site.connected


# --- a Signing keys URL saved before canopy read keys only on the standard port -------------------


def test_a_keys_url_on_another_port_is_refused_in_words_that_say_what_to_change(site):
    """Test connection says it too: it must not pass a site whose keys canopy will not read."""
    url = f"{ORIGIN}:8443/jwks.json"
    for read in (jwks.keys_for, connection_test._fetch_keys, jwks.validate_url):
        with pytest.raises(Exception) as refused:
            read(url)
        said = str(refused.value)
        assert "Signing keys URL is on port 8443" in said and "443" in said and "change the Signing keys URL" in said
    assert site.connected == []

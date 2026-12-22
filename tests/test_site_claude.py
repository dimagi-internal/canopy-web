"""Anthropic's API passed through for an authorized host site (`/api/sites/anthropic/…`).

Driven by Anthropic's own SDK, over canopy's real ASGI app with every middleware, against a
stand-in for api.anthropic.com: a pass means a site can point the SDK here and nothing else changes.
"""
from __future__ import annotations

import asyncio
import json
import time

import anthropic
import httpx2
import pytest
from asgiref.sync import sync_to_async
from canopy_sdk import claude, site_agents
from canopy_sdk.host import HostConfig
from canopy_sdk.keys import generate_private_key, public_pem
from django.contrib.auth import get_user_model
from django.core.asgi import get_asgi_application
from django.test import AsyncClient, Client

from apps.host_grants import site_claude
from apps.passkeys.testing import grant_step_up
from apps.tokens.models import AppCredential, SiteClaudeCall
from apps.workspaces.models import Workspace, WorkspaceMembership

pytestmark = pytest.mark.django_db(transaction=True)

SITE = "example-site"
CANOPY = "https://canopy.example.org"
URL = "/api/sites/anthropic/v1/messages"
ASK = {"model": "claude-sonnet-4-6", "max_tokens": 64, "messages": [{"role": "user", "content": "hi"}]}
USAGE = {"input_tokens": 11, "output_tokens": 7, "cache_creation_input_tokens": 3, "cache_read_input_tokens": 5}
MESSAGE = {"id": "msg_1", "type": "message", "role": "assistant", "model": "claude-sonnet-4-6",
           "content": [{"type": "text", "text": "hello"}], "stop_reason": "end_turn", "stop_sequence": None,
           "usage": USAGE}


def _event(data: dict) -> bytes:
    return f"event: {data['type']}\ndata: {json.dumps(data)}\n\n".encode()


STREAM = [
    _event({"type": "message_start", "message": {**MESSAGE, "content": [], "stop_reason": None,
                                                 "usage": {**USAGE, "output_tokens": 1}}}),
    _event({"type": "content_block_start", "index": 0, "content_block": {"type": "text", "text": ""}}),
    _event({"type": "content_block_delta", "index": 0, "delta": {"type": "text_delta", "text": "hello"}}),
    _event({"type": "content_block_stop", "index": 0}),
    _event({"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
            "usage": {"output_tokens": 7}}),
    _event({"type": "message_stop"}),
]


@pytest.fixture()
def w(settings):
    settings.SITE_CLAUDE_API_KEY = "canopy-upstream-key"
    settings.CANOPY_PUBLIC_BASE_URL = CANOPY
    settings.ALLOWED_HOSTS = ["canopy.example.org", "testserver"]
    owner = get_user_model().objects.create_user("jo", "jo@example.org", "pw")
    ws = Workspace.objects.create(slug="acme", display_name="Acme", created_by=owner)
    WorkspaceMembership.objects.create(user=owner, workspace=ws, role=WorkspaceMembership.OWNER)
    key = generate_private_key("EdDSA")
    app = AppCredential.create_credential(name=SITE, created_by=owner, workspace=ws)
    app.public_keys, app.may_call_claude = [public_pem(key)], True
    app.save()
    return {"app": app, "key": key, "owner": owner, "ws": ws}


@pytest.fixture()
def upstream(monkeypatch):
    """What Anthropic answers; the requests it got land in `seen`."""

    class Upstream:
        seen: list = []
        answer = staticmethod(lambda request: httpx2.Response(200, json=MESSAGE, headers={"request-id": "req_1"}))

    fake = Upstream()
    fake.seen = []

    async def handle(request):
        await request.aread()
        fake.seen.append(request)
        answer = fake.answer(request)
        if not answer.is_stream_consumed:
            return answer

        async def body():  # off the wire, as a real answer is, not already read
            yield answer.content

        return httpx2.Response(answer.status_code, headers=answer.headers, content=body())

    monkeypatch.setattr(site_claude, "_client", lambda: httpx2.AsyncClient(
        base_url=site_claude.UPSTREAM, transport=httpx2.MockTransport(handle)))
    return fake


def _sdk(w, **kw) -> anthropic.AsyncAnthropic:
    config = HostConfig(app_name=SITE, signing_key=w["key"], canopy_base_url=CANOPY, workspace="acme")
    return anthropic.AsyncAnthropic(
        **claude.client_options(config), max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.ASGITransport(app=get_asgi_application())), **kw)


def _bearer(w, **kw) -> dict:
    token, _ = claude.access_token(SITE, w["key"], claude.base_url(CANOPY), **kw)
    return {"Authorization": f"Bearer {token}"}


async def _calls() -> list[SiteClaudeCall]:
    return await sync_to_async(lambda: list(SiteClaudeCall.objects.all()))()


@pytest.mark.asyncio
async def test_a_message_crosses_unchanged_on_canopys_key(w, upstream):
    answer = await _sdk(w).beta.messages.create(**ASK, betas=["some-beta-2026-01-01"])
    assert answer.content[0].text == "hello"
    assert answer._request_id == "req_1"

    sent = upstream.seen[0]
    assert str(sent.url) == "https://api.anthropic.com/v1/messages?beta=true"
    assert json.loads(sent.content) == ASK
    assert sent.headers["x-api-key"] == "canopy-upstream-key"
    assert sent.headers["anthropic-version"]
    # The SDK's own mark for "I hold a token" goes with the token; the caller's beta stays.
    assert sent.headers["anthropic-beta"] == "some-beta-2026-01-01"
    assert "authorization" not in sent.headers and "cookie" not in sent.headers

    [call] = await _calls()
    assert (call.app_id, call.app_name, call.endpoint, call.status) == (w["app"].pk, SITE, "v1/messages", 200)
    assert (call.model, call.error) == ("claude-sonnet-4-6", "")
    assert {f: getattr(call, f) for f in USAGE} == USAGE


@pytest.mark.asyncio
async def test_a_stream_is_the_sdks_own_stream(w, upstream):
    async def chunks():
        # Cut mid-line, as a socket does.
        whole = b"".join(STREAM)
        for i in range(0, len(whole), 37):
            yield whole[i:i + 37]

    upstream.answer = lambda r: httpx2.Response(200, content=chunks(), headers={"content-type": "text/event-stream"})
    async with _sdk(w).messages.stream(**ASK) as stream:
        assert [t async for t in stream.text_stream] == ["hello"]
        final = await stream.get_final_message()
    assert final.usage.output_tokens == 7
    [call] = await _calls()
    assert (call.model, call.error) == ("claude-sonnet-4-6", "")
    assert {f: getattr(call, f) for f in USAGE} == USAGE


@pytest.mark.asyncio
async def test_a_stream_is_relayed_as_it_arrives(w, upstream):
    gate = asyncio.Event()

    async def chunks():
        yield STREAM[0]
        await gate.wait()
        yield STREAM[-1]

    upstream.answer = lambda r: httpx2.Response(200, content=chunks(), headers={"content-type": "text/event-stream"})
    response = await AsyncClient().post(URL, data=ASK, content_type="application/json", headers=_bearer(w))
    body = aiter(response.streaming_content)
    assert await asyncio.wait_for(anext(body), 5) == STREAM[0]  # before Anthropic has finished
    gate.set()
    assert [c async for c in body] == [STREAM[-1]]


@pytest.mark.asyncio
async def test_a_site_that_hangs_up_closes_the_call_and_it_is_still_recorded(w, upstream):
    closed = []

    async def chunks():
        try:
            yield STREAM[0]
            await asyncio.Event().wait()
        finally:
            closed.append(True)

    upstream.answer = lambda r: httpx2.Response(200, content=chunks(), headers={"content-type": "text/event-stream"})
    response = await AsyncClient().post(URL, data=ASK, content_type="application/json", headers=_bearer(w))
    started = asyncio.Event()

    async def read():
        async for _ in response.streaming_content:
            started.set()

    # What Django's ASGI handler does when the client disconnects.
    reading = asyncio.create_task(read())
    await asyncio.wait_for(started.wait(), 5)
    reading.cancel()
    with pytest.raises(asyncio.CancelledError):
        await reading
    [call] = await _calls()
    assert closed == [True]
    assert (call.error, call.input_tokens) == ("interrupted", 11)


@pytest.mark.asyncio
async def test_anthropics_errors_arrive_as_the_sdks_own(w, upstream):
    error = {"type": "error", "error": {"type": "rate_limit_error", "message": "slow down"}}
    upstream.answer = lambda r: httpx2.Response(429, json=error, headers={
        "retry-after": "7", "anthropic-ratelimit-requests-remaining": "0", "set-cookie": "x=1"})
    with pytest.raises(anthropic.RateLimitError) as exc:
        await _sdk(w).messages.create(**ASK)
    assert exc.value.body == error
    assert exc.value.response.headers["retry-after"] == "7"
    assert exc.value.response.headers["anthropic-ratelimit-requests-remaining"] == "0"
    assert "set-cookie" not in exc.value.response.headers
    [call] = await _calls()
    assert (call.status, call.error) == (429, "rate_limit_error")


@pytest.mark.asyncio
async def test_canopys_own_dead_key_is_not_the_sites_401(w, upstream):
    upstream.answer = lambda r: httpx2.Response(401, json={"type": "error", "error": {
        "type": "authentication_error", "message": "invalid x-api-key"}})
    with pytest.raises(anthropic.InternalServerError) as exc:
        await _sdk(w).messages.create(**ASK)
    assert exc.value.status_code == 503 and "canopy's key" in str(exc.value)


@pytest.mark.asyncio
async def test_anthropic_unreachable_is_a_502(w, upstream):
    def down(request):
        raise httpx2.ConnectError("no route")

    upstream.answer = down
    with pytest.raises(anthropic.InternalServerError) as exc:
        await _sdk(w).messages.create(**ASK)
    assert exc.value.status_code == 502


@pytest.mark.asyncio
async def test_models_and_token_counts_are_served(w, upstream):
    upstream.answer = lambda r: httpx2.Response(200, json={"input_tokens": 9})
    assert (await _sdk(w).messages.count_tokens(model=ASK["model"], messages=ASK["messages"])).input_tokens == 9
    upstream.answer = lambda r: httpx2.Response(200, json={
        "data": [{"id": "claude-sonnet-4-6", "type": "model", "display_name": "x",
                  "created_at": "2026-01-01T00:00:00Z"}], "has_more": False, "first_id": None, "last_id": None})
    assert [m.id async for m in _sdk(w).models.list(limit=5)] == ["claude-sonnet-4-6"]
    assert str(upstream.seen[-1].url) == "https://api.anthropic.com/v1/models?limit=5"


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "path"), [
    ("GET", "v1/files"), ("POST", "v1/files"), ("GET", "v1/messages/batches"), ("POST", "v1/messages/batches"),
    ("GET", "v1/organizations/me"), ("GET", "v1/models/../files"), ("GET", "v1/models/.."), ("GET", "v1/messages"),
    ("POST", "v1/messages/")])
async def test_what_canopys_key_holds_is_not_served(w, upstream, method, path):
    response = await AsyncClient().generic(method, f"/api/sites/anthropic/{path}", headers=_bearer(w))
    assert response.status_code == 404
    assert upstream.seen == []


@pytest.mark.asyncio
async def test_a_large_request_crosses_and_one_over_anthropics_limit_does_not(w, upstream, monkeypatch):
    big = {**ASK, "messages": [{"role": "user", "content": "x\u0000" + "x" * 4_000_000}]}
    await _sdk(w).messages.create(**big)
    assert json.loads(upstream.seen[0].content) == big
    monkeypatch.setattr(site_claude, "MAX_BODY", 1000)
    with pytest.raises(anthropic.APIStatusError) as exc:
        await _sdk(w).messages.create(**big)
    assert exc.value.status_code == 413 and len(upstream.seen) == 1


@pytest.mark.asyncio
async def test_only_an_authorized_sites_own_live_token_opens_it(w, upstream):
    async def status(headers):
        r = await AsyncClient().post(URL, data=ASK, content_type="application/json", headers=headers)
        assert r.json()["type"] == "error"  # Anthropic's shape, so the SDK raises its own exceptions
        return r.status_code

    def signed(key, audience=claude.base_url(CANOPY), **kw):
        return {"Authorization": f"Bearer {claude.access_token(SITE, key, audience, **kw)[0]}"}

    other = site_agents.request_assertion(SITE, w["key"], claude.base_url(CANOPY))
    for headers in ({}, {"Authorization": "Bearer nonsense"}, {"x-api-key": "sk-ant-x"},
                    signed(generate_private_key("EdDSA")), signed(w["key"], "https://elsewhere.example.org/x"),
                    signed(w["key"], now=time.time() - 3600), {"Authorization": f"Bearer {other}"}):
        assert await status(headers) == 401, headers

    await AppCredential.objects.filter(pk=w["app"].pk).aupdate(may_call_claude=False)
    assert await status(_bearer(w)) == 403
    assert upstream.seen == [] and await _calls() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["", "PLACEHOLDER"])
async def test_off_until_canopy_holds_a_key(w, upstream, settings, key):
    settings.SITE_CLAUDE_API_KEY = key
    r = await AsyncClient().post(URL, data=ASK, content_type="application/json", headers=_bearer(w))
    assert r.status_code == 503 and upstream.seen == []


def test_only_a_superuser_lets_a_site_call_claude_and_new_keys_end_it(w):
    AppCredential.objects.filter(pk=w["app"].pk).update(may_call_claude=False)
    client = Client()
    client.force_login(w["owner"])
    grant_step_up(client)
    url = f"/api/workspaces/acme/host-sites/{w['app'].pk}"

    def patch(**body):
        return client.patch(url, data=body, content_type="application/json")

    assert patch(may_call_claude=True).status_code == 403
    get_user_model().objects.filter(pk=w["owner"].pk).update(is_superuser=True)
    assert patch(may_call_claude=True).json()["may_call_claude"] is True
    assert patch(origins=["https://example.org"]).json()["may_call_claude"] is True
    new = public_pem(generate_private_key("EdDSA"))
    assert patch(public_keys=[new]).json()["may_call_claude"] is False

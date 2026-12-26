"""Anthropic's Messages API for an authorized host site (`/api/sites/anthropic/v1/messages`).

Driven by Anthropic's own SDK, over canopy's real ASGI app with every middleware, with a runner
that speaks the real control channel and routes. What the runner does with a call is
`runner/canopy_acp/tests/test_model_call.py` and `runner/ec2/tests/test_site_calls.py`.
"""
from __future__ import annotations

import asyncio
import time
from types import SimpleNamespace

import anthropic
import httpx2
import pytest
from asgiref.sync import sync_to_async
from canopy_sdk import claude, site_agents
from canopy_sdk.host import HostConfig
from canopy_sdk.keys import generate_private_key, public_pem
from channels.layers import get_channel_layer
from django.contrib.auth import get_user_model
from django.core.asgi import get_asgi_application
from django.core.cache import cache
from django.test import AsyncClient, Client
from django.utils import timezone

from apps.harness import model_calls
from apps.harness.models import Runner, RunnerEnrollment, RunnerFlag, WorkspaceRunnerOrder
from apps.host_grants import site_claude
from apps.passkeys.testing import grant_step_up
from apps.realtime import groups
from apps.realtime.consumers import RunnerConsumer
from apps.tokens.models import AppCredential, PersonalToken, SiteClaudeCall
from apps.workspaces.models import Workspace, WorkspaceMembership

pytestmark = pytest.mark.django_db(transaction=True)

SITE = "example-site"
CANOPY = "https://canopy.example.org"
URL = "/api/sites/anthropic/v1/messages"
ASK = {"model": "claude-sonnet-4-6", "max_tokens": 64, "messages": [{"role": "user", "content": "hi"}]}
USAGE = {"input_tokens": 11, "output_tokens": 7, "cache_creation_input_tokens": 3, "cache_read_input_tokens": 5}
START = {"type": "message_start", "message": {
    "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-sonnet-4-6", "content": [],
    "stop_reason": None, "stop_sequence": None, "usage": {**USAGE, "output_tokens": 1}}}
STOP = [{"type": "message_delta", "delta": {"stop_reason": "end_turn", "stop_sequence": None},
         "usage": {"output_tokens": 7}}, {"type": "message_stop"}]


def _block(index: int, block: dict, *deltas: dict) -> list[dict]:
    return [{"type": "content_block_start", "index": index, "content_block": block},
            *({"type": "content_block_delta", "index": index, "delta": d} for d in deltas),
            {"type": "content_block_stop", "index": index}]


HELLO = [START, *_block(0, {"type": "text", "text": ""}, {"type": "text_delta", "text": "hel"},
                        {"type": "text_delta", "text": "lo"}), *STOP]


@pytest.fixture()
def w(settings):
    settings.CANOPY_PUBLIC_BASE_URL = CANOPY
    settings.ALLOWED_HOSTS = ["canopy.example.org", "testserver"]
    cache.clear()
    owner = get_user_model().objects.create_user("jo", "jo@example.org", "pw")
    ws = Workspace.objects.create(slug="acme", display_name="Acme", created_by=owner)
    WorkspaceMembership.objects.create(user=owner, workspace=ws, role=WorkspaceMembership.OWNER)
    key = generate_private_key("EdDSA")
    app = AppCredential.create_credential(name=SITE, created_by=owner, workspace=ws)
    app.public_keys, app.may_call_claude = [public_pem(key)], True
    app.save()
    return {"app": app, "key": key, "owner": owner, "ws": ws, "runner": _runner(owner, ws, "box")}


def _runner(owner, ws, name, **kw) -> Runner:
    runner = Runner.objects.create(**{"owner": owner, "name": name, "kind": Runner.CLOUD, "status": Runner.ONLINE,
                                      "ready": True, "last_heartbeat_at": timezone.now(), **kw})
    RunnerEnrollment.objects.create(runner=runner, workspace=ws)
    WorkspaceRunnerOrder.objects.create(workspace=ws, runner=runner, rank=WorkspaceRunnerOrder.objects.count())
    return runner


class Box:
    """A runner on its control channel: takes each call it hears of and answers with `parts`."""

    def __init__(self, w, runner=None):
        self.runner = runner or w["runner"]
        # Over the ASGI app, as a real box: Django's own test client would run the box's request
        # and the site's on one thread, each waiting for the other.
        self.http = httpx2.AsyncClient(base_url=CANOPY, transport=httpx2.ASGITransport(app=get_asgi_application()))
        self.parts = [{"events": HELLO, "done": True}]
        self.asked: list[dict] = []
        self.heard: list[bool] = []
        self.gate: asyncio.Event | None = None
        self.full_for = 0  # how many offers go by while it has no room

    async def __aenter__(self):
        await self.sign_in(await get_user_model().objects.aget(pk=self.runner.owner_id))
        self.layer = get_channel_layer()
        self.channel = await self.layer.new_channel()
        await self.layer.group_add(groups.runner_group(self.runner.pk), self.channel)
        self.task = asyncio.create_task(self._serve())
        return self

    async def __aexit__(self, *exc):
        self.task.cancel()
        await asyncio.gather(self.task, return_exceptions=True)
        if exc[0] is None and self.task.done() and not self.task.cancelled() and self.task.exception():
            raise self.task.exception()

    async def sign_in(self, user):
        raw, _ = await sync_to_async(PersonalToken.create_for_user)(user=user, label="box")
        self.http.headers["Authorization"] = f"Bearer {raw}"

    def _url(self, call_id, what):
        return f"/api/harness/runners/{self.runner.pk}/model-calls/{call_id}/{what}"

    async def take(self, call_id):
        return await self.http.post(self._url(call_id, "take"), json={})

    async def part(self, call_id, **part):
        r = await self.http.post(self._url(call_id, "parts"), json=part)
        return r.json()["listening"]

    async def _serve(self):
        while True:
            message = await self.layer.receive(self.channel)
            assert set(message) == {"type", "call_id"}  # nothing of the site's on the frame
            if self.full_for:
                self.full_for -= 1
                continue
            got = await self.take(message["call_id"])
            assert got.status_code == 200, got.content
            self.asked.append(got.json())
            for seq, part in enumerate(self.parts):
                if seq and self.gate:
                    await self.gate.wait()
                self.heard.append(await self.part(message["call_id"], **{"seq": seq, **part}))


def _sdk(w, **kw) -> anthropic.AsyncAnthropic:
    config = HostConfig(app_name=SITE, signing_key=w["key"], canopy_base_url=CANOPY, workspace="acme")
    return anthropic.AsyncAnthropic(
        **claude.client_options(config), max_retries=0,
        http_client=httpx2.AsyncClient(transport=httpx2.ASGITransport(app=get_asgi_application())), **kw)


def _bearer(w, **kw) -> dict:
    token, _ = claude.access_token(SITE, w["key"], claude.base_url(CANOPY), **kw)
    return {"Authorization": f"Bearer {token}"}


async def _post(w, body, headers=None):
    return await AsyncClient().post(URL, data=body, content_type="application/json",
                                    headers=_bearer(w) if headers is None else headers)


async def _calls() -> list[SiteClaudeCall]:
    return await sync_to_async(lambda: list(SiteClaudeCall.objects.all()))()


@pytest.mark.asyncio
async def test_a_message_goes_to_a_runner_as_written_and_comes_back_as_the_sdks_own(w):
    ask = {**ASK, "system": [{"type": "text", "text": "be brief"}], "temperature": 0,
           "tools": [{"name": "t", "input_schema": {"type": "object"}}], "some_new_field": {"a": 1}}
    new = {k: ask[k] for k in ("temperature", "some_new_field")}  # not in this SDK's signature
    known = {k: v for k, v in ask.items() if k not in new}
    async with Box(w) as box:
        answer = await _sdk(w).beta.messages.create(**known, extra_body=new,
                                                    betas=["some-beta-2026-01-01"])
    assert (answer.content[0].text, answer.stop_reason, answer.usage.output_tokens) == ("hello", "end_turn", 7)
    assert answer._request_id.startswith("req_canopy_")
    assert box.asked == [{"body": ask, "betas": "some-beta-2026-01-01"}]

    [call] = await _calls()
    assert (call.app_id, call.app_name, call.endpoint, call.status) == (w["app"].pk, SITE, "v1/messages", 200)
    assert (call.model, call.error) == ("claude-sonnet-4-6", "")
    assert {f: getattr(call, f) for f in USAGE} == USAGE


@pytest.mark.asyncio
async def test_whole_and_streamed_answers_are_the_same_message(w):
    """canopy puts a whole answer together itself, so it is held to the SDK's own accumulator."""
    async with Box(w) as box:
        box.parts = [{"done": True, "events": [
            START,
            *_block(0, {"type": "thinking", "thinking": "", "signature": ""},
                    {"type": "thinking_delta", "thinking": "hmm"}, {"type": "signature_delta", "signature": "c2ln"}),
            *_block(1, {"type": "text", "text": "", "citations": None}, {"type": "text_delta", "text": "see"},
                    {"type": "citations_delta", "citation": {
                        "type": "char_location", "cited_text": "x", "document_index": 0, "document_title": None,
                        "start_char_index": 0, "end_char_index": 1, "file_id": None}}),
            *_block(2, {"type": "tool_use", "id": "toolu_1", "name": "t", "input": {}},
                    {"type": "input_json_delta", "partial_json": '{"city": "Os'},
                    {"type": "input_json_delta", "partial_json": 'lo"}'}),
            *_block(3, {"type": "tool_use", "id": "toolu_2", "name": "none", "input": {}},
                    {"type": "input_json_delta", "partial_json": ""}),
            {"type": "message_delta", "delta": {"stop_reason": "tool_use", "stop_sequence": None},
             "usage": {"output_tokens": 7}}, STOP[-1]]}]
        whole = await _sdk(w).messages.create(**ASK)
        async with _sdk(w).messages.stream(**ASK) as stream:
            streamed = await stream.get_final_message()
    fields = {"id", "model", "content", "stop_reason", "stop_sequence", "usage", "role"}
    assert whole.model_dump(include=fields) == streamed.model_dump(include=fields)
    assert whole.content[2].input == {"city": "Oslo"} and whole.content[3].input == {}


@pytest.mark.asyncio
async def test_a_stream_arrives_as_it_is_written(w):
    async with Box(w) as box:
        box.gate = asyncio.Event()
        box.parts = [{"events": []}, {"events": HELLO[:3]}, {"events": []}, {"events": HELLO[3:], "done": True}]
        # The empty first part must not start the answer: the call could still fail with a status.
        asking = asyncio.create_task(_post(w, {**ASK, "stream": True}))
        await asyncio.sleep(0.3)
        assert not asking.done()
        box.gate.set()
        response = await asyncio.wait_for(asking, 5)
        body = [c async for c in response.streaming_content]
    assert response["Content-Type"].startswith("text/event-stream")
    assert body[0].startswith(b"event: message_start\ndata: {")
    assert body[1] == b'event: ping\ndata: {"type":"ping"}\n\n'
    assert body[-1].endswith(b'event: message_stop\ndata: {"type":"message_stop"}\n\n')


@pytest.mark.asyncio
async def test_a_site_that_hangs_up_stops_the_runner_and_is_still_recorded(w):
    async with Box(w) as box:
        box.gate = asyncio.Event()
        box.parts = [{"events": HELLO[:3]}, {"events": HELLO[3:], "done": True}]
        response = await _post(w, {**ASK, "stream": True})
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
        box.gate.set()
        while len(box.heard) < 2:
            await asyncio.sleep(0.01)
    assert box.heard == [True, False]
    [call] = await _calls()
    assert (call.error, call.input_tokens) == ("interrupted", 11)


@pytest.mark.asyncio
@pytest.mark.parametrize(("status", "kind", "raised"), [
    (400, "invalid_request_error", anthropic.BadRequestError), (429, "rate_limit_error", anthropic.RateLimitError),
    (529, "overloaded_error", anthropic.InternalServerError)])
async def test_errors_arrive_as_the_sdks_own(w, status, kind, raised):
    error = {"status": status, "type": kind, "message": "tools.0: no"}
    async with Box(w) as box:
        box.parts = [{"events": []}, {"events": [], "done": True, "error": error}]
        for stream in (False, True):
            with pytest.raises(raised) as exc:
                await _sdk(w).messages.create(**ASK, stream=stream)
            assert exc.value.status_code == status
            assert exc.value.body == {"type": "error", "error": {"type": kind, "message": "tools.0: no"}}
    assert {(c.status, c.error) for c in await _calls()} == {(status, kind)}


@pytest.mark.asyncio
async def test_a_failure_mid_stream_is_an_error_event(w):
    async with Box(w) as box:
        box.parts = [{"events": HELLO[:3]}, {"events": [], "done": True, "error": {
            "status": 529, "type": "overloaded_error", "message": "later"}}]
        with pytest.raises(anthropic.APIStatusError, match="later"):
            async with _sdk(w).messages.stream(**ASK) as stream:
                await stream.get_final_message()


@pytest.mark.asyncio
async def test_a_lost_part_ends_the_call_rather_than_losing_words(w):
    async with Box(w) as box:
        box.parts = [{"events": HELLO[:3]}, {"seq": 2, "events": HELLO[4:], "done": True}]
        with pytest.raises(anthropic.InternalServerError, match="lost"):
            await _sdk(w).messages.create(**ASK)


@pytest.mark.asyncio
async def test_no_runner_a_busy_one_and_one_that_dies(w, monkeypatch):
    monkeypatch.setattr(model_calls, "OFFER_SECONDS", 0.2)
    r = await _post(w, ASK)  # online, and nobody takes it
    assert (r.status_code, r.json()["error"]["type"]) == (529, "overloaded_error")
    monkeypatch.setattr(model_calls, "OFFER_SECONDS", 5)
    monkeypatch.setattr(model_calls, "SILENCE_SECONDS", 0.2)
    async with Box(w) as box:
        box.parts = [{"events": HELLO[:3]}]
        assert (await _post(w, ASK)).status_code == 502
    await Runner.objects.filter(pk=w["runner"].pk).aupdate(paused=True)
    assert (await _post(w, ASK)).status_code == 503


@pytest.mark.asyncio
async def test_a_call_that_found_every_runner_full_gets_the_room_that_comes_free(w, monkeypatch):
    monkeypatch.setattr(model_calls, "OFFER_AGAIN_SECONDS", 0.05)
    async with Box(w) as box:
        box.full_for = 3
        assert (await _post(w, ASK)).status_code == 200
        assert (box.full_for, len(box.asked)) == (0, 1)


@pytest.mark.asyncio
async def test_a_call_taken_at_the_last_moment_is_not_called_busy(w, monkeypatch):
    """The offer runs out while the runner has the call and has not reported yet. Stepped by
    events, not by sleeping: a slow machine cannot turn it into a call nobody took."""
    taken, looked, skew = asyncio.Event(), asyncio.Event(), [0.0]

    async def wait_for(coming, timeout):
        if skew[0]:
            looked.set()  # past its look at who has the call, and waiting on
            return await asyncio.wait_for(coming, timeout)
        coming.close()
        await taken.wait()
        skew[0] = model_calls.OFFER_SECONDS + 1
        raise TimeoutError

    monkeypatch.setattr(model_calls, "asyncio", SimpleNamespace(wait_for=wait_for))
    monkeypatch.setattr(model_calls, "time", SimpleNamespace(monotonic=lambda: time.monotonic() + skew[0]))
    async with Box(w) as box:
        report = box.part

        async def late(call_id, **part):
            if part["seq"] == 0:
                taken.set()
                await looked.wait()
            return await report(call_id, **part)

        monkeypatch.setattr(box, "part", late)
        assert (await _post(w, ASK)).status_code == 200
        assert len(box.asked) == 1  # not offered again once taken


@pytest.mark.asyncio
async def test_the_control_channel_carries_the_offer_as_the_runner_reads_it(monkeypatch):
    sent = []

    async def doorbell(self, frame):
        sent.append(frame)

    monkeypatch.setattr(RunnerConsumer, "_doorbell", doorbell)
    await RunnerConsumer().runner_model_call({"type": "runner.model_call", "call_id": "c"})
    assert sent == [{"type": "model_call", "call_id": "c"}]


def test_only_the_sites_own_ready_cloud_runners_are_asked(w):
    owner, ws = w["owner"], w["ws"]
    _runner(owner, ws, "laptop", kind=Runner.EMDASH)
    _runner(owner, ws, "gone", last_heartbeat_at=timezone.now() - timezone.timedelta(hours=1))
    RunnerFlag.objects.create(runner=_runner(owner, ws, "keyed"), flag="sensitive_data", declared_by=owner)
    _runner(owner, ws, "put-on-only", directed=True)
    RunnerEnrollment.objects.filter(runner=_runner(owner, ws, "not-enrolled")).delete()
    other = Workspace.objects.create(slug="other", display_name="Other", created_by=owner)
    _runner(owner, other, "elsewhere")
    assert [r.name for r in model_calls.runners_for("acme")] == ["box"]

    # A workspace with no runner list of its own follows its parent's, as its agents do.
    child = Workspace.objects.create(slug="team", display_name="Team", created_by=owner, parent=ws)
    WorkspaceMembership.objects.create(user=owner, workspace=child, role=WorkspaceMembership.OWNER)
    assert [r.name for r in model_calls.runners_for("team")] == ["box"]


@pytest.mark.asyncio
async def test_a_call_is_one_runners_and_only_while_it_lasts(w):
    second = await sync_to_async(_runner)(w["owner"], w["ws"], "second")
    stranger = await get_user_model().objects.acreate_user("sam", "sam@example.org", "pw")
    await WorkspaceMembership.objects.acreate(user=stranger, workspace=w["ws"], role=WorkspaceMembership.EDITOR)
    layer = get_channel_layer()
    channel = await layer.new_channel()
    await layer.group_add(groups.runner_group(second.pk), channel)
    one, two, sam = Box(w), Box(w, second), Box(w)
    for box, user in ((one, w["owner"]), (two, w["owner"]), (sam, stranger)):
        await box.sign_in(user)
    asking = asyncio.create_task(_post(w, ASK))
    call_id = (await asyncio.wait_for(layer.receive(channel), 5))["call_id"]

    assert (await sam.take(call_id)).status_code == 404  # sees the runner, is not the runner
    assert (await one.take(call_id)).status_code == 200
    assert (await two.take(call_id)).status_code == 404
    assert await two.part(call_id, seq=0, events=HELLO, done=True) is False
    assert await one.part(call_id, seq=0, events=HELLO, done=True) is True
    assert (await asking).json()["content"] == [{"type": "text", "text": "hello"}]
    assert await one.part(call_id, seq=1, events=[]) is False
    assert (await one.take(call_id)).status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("change", [
    {"model": None}, {"model": "--help"}, {"messages": []}, {"max_tokens": None}, {"max_tokens": True},
    {"speed": "fast"}, {"service_tier": "auto"}, {"container": "c"}, {"thread": {}}])
async def test_what_would_be_answered_wrongly_is_refused(w, change):
    r = await _post(w, {**ASK, **change})
    assert (r.status_code, r.json()["error"]["type"]) == (400, "invalid_request_error")


@pytest.mark.asyncio
@pytest.mark.parametrize(("method", "path"), [
    ("GET", "v1/models"), ("POST", "v1/messages/count_tokens"), ("GET", "v1/files"),
    ("POST", "v1/messages/batches"), ("GET", "v1/messages"), ("POST", "v1/messages/")])
async def test_nothing_but_messages_is_served(w, method, path):
    response = await AsyncClient().generic(method, f"/api/sites/anthropic/{path}", headers=_bearer(w))
    assert response.status_code == 404


@pytest.mark.asyncio
async def test_size_and_nul(w, monkeypatch):
    big = {**ASK, "messages": [{"role": "user", "content": "x\u0000" + "x" * 1_500_000}]}
    async with Box(w) as box:
        await _sdk(w).messages.create(**big)
        assert box.asked[0]["body"]["messages"] == big["messages"]
        monkeypatch.setattr(site_claude, "MAX_BODY", 1000)
        with pytest.raises(anthropic.APIStatusError) as exc:
            await _sdk(w).messages.create(**big)
    assert exc.value.status_code == 413 and len(box.asked) == 1


@pytest.mark.asyncio
async def test_only_an_authorized_sites_own_live_token_opens_it(w):
    def signed(key, audience=claude.base_url(CANOPY), **kw):
        return {"Authorization": f"Bearer {claude.access_token(SITE, key, audience, **kw)[0]}"}

    async def status(headers):
        r = await _post(w, ASK, headers)
        assert r.json()["type"] == "error"  # Anthropic's shape, so the SDK raises its own exceptions
        return r.status_code

    other = site_agents.request_assertion(SITE, w["key"], claude.base_url(CANOPY))
    for headers in ({}, {"Authorization": "Bearer nonsense"}, {"x-api-key": "sk-ant-x"},
                    signed(generate_private_key("EdDSA")), signed(w["key"], "https://elsewhere.example.org/x"),
                    signed(w["key"], now=time.time() - 3600), {"Authorization": f"Bearer {other}"}):
        assert await status(headers) == 401, headers

    await AppCredential.objects.filter(pk=w["app"].pk).aupdate(may_call_claude=False)
    assert await status(_bearer(w)) == 403
    assert await _calls() == []


def test_only_a_superuser_lets_a_site_call_claude_and_new_keys_end_it(w):
    AppCredential.objects.filter(pk=w["app"].pk).update(may_call_claude=False)
    client = Client()
    client.force_login(w["owner"])
    grant_step_up(client)
    url = f"/api/workspaces/acme/host-sites/{w['app'].pk}"

    def patch(**body):
        return client.patch(url, data=body, content_type="application/json")

    listed = "/api/workspaces/acme/host-sites"
    assert client.get(listed).json()[0]["can_set_may_call_claude"] is False
    assert patch(may_call_claude=True).status_code == 403
    get_user_model().objects.filter(pk=w["owner"].pk).update(is_superuser=True)
    assert client.get(listed).json()[0]["can_set_may_call_claude"] is True
    assert patch(may_call_claude=True).json()["may_call_claude"] is True
    assert patch(origins=["https://example.org"]).json()["may_call_claude"] is True
    new = public_pem(generate_private_key("EdDSA"))
    assert patch(public_keys=[new]).json()["may_call_claude"] is False

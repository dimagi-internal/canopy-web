"""Anthropic's Messages API for an authorized host site, on canopy's Claude subscriptions:
`POST /api/sites/anthropic/v1/messages`.

A mirror, not an API of canopy's own. The site points Anthropic's SDK here (`canopy_sdk.claude`)
and gets Anthropic's messages, event stream and errors. A runner's Claude Code makes the call on
its subscription login, as it does for every turn (`apps/harness/model_calls.py`): the site names
no agent and needs no page, tools or conversation.

- The site proves itself with a short-lived token signed by its own key (`canopy_sdk.claude`).
- A canopy superuser must have turned `AppCredential.may_call_claude` on: the calls spend the
  same usage the agents run on.
- What crosses changed is listed in docs/architecture/site-claude.md § Not mirrored. A field that
  could not be honoured is refused (`REFUSED`), never dropped.

Each call leaves a `SiteClaudeCall` row (site, model, tokens, outcome), never the prompt or answer.
How a call is answered is `model_calls.answer`'s business alone, so another backend goes there.
"""
from __future__ import annotations

import json
import logging
import time
import uuid

from asgiref.sync import sync_to_async
from canopy_sdk import claude as wire
from canopy_sdk.contract import ContractError
from django.conf import settings
from django.db import connection
from django.http import HttpRequest, HttpResponse, JsonResponse, StreamingHttpResponse
from django.views.decorators.csrf import csrf_exempt

from apps.embedding import assertions
from apps.harness import model_calls
from apps.events import metering
from apps.tokens.models import AppCredential, SiteClaudeCall

from . import client_identity, site_agents

logger = logging.getLogger(__name__)

PATH = "v1/messages"
#: What Claude Code can carry (`canopy_acp.model_call.SETTINGS_LIMIT`), which answers for itself
#: when the escaping takes a smaller body past it.
MAX_BODY = 2 * 1024 * 1024
#: Set by the SDK because it holds a token, not a key.
TOKEN_BETA = "oauth-2025-04-20"
#: Fields refused, and why: they spend beyond the plan, or name things the ACCOUNT holds, which
#: every site shares.
REFUSED = {
    "speed": "fast mode is billed beyond the subscription",
    "service_tier": "the subscription has one tier",
    "container": "containers belong to the account",
    "thread": "message threads belong to the account",
}
USAGE = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")


def _error(kind: str, message: str) -> dict:
    return {"type": "error", "error": {"type": kind, "message": message}}


class Refused(Exception):  # noqa: N818 — named as site_agents.SiteAgentsRefused
    """Answered in Anthropic's error shape, so its SDK raises its own exceptions."""

    def __init__(self, status: int, kind: str, message: str):
        super().__init__(message)
        self.status, self.kind, self.message = status, kind, message

    def response(self) -> JsonResponse:
        return JsonResponse(_error(self.kind, self.message), status=self.status)


def audiences() -> list[str]:
    bases = [client_identity.public_base(), getattr(settings, "CANOPY_PUBLIC_BASE_URL", "") or ""]
    return list(dict.fromkeys(wire.base_url(b) for b in bases if b))


def authorize(authorization: str) -> AppCredential:
    """The site this request's token is from, if it may call Claude."""
    token = authorization[len("Bearer "):].strip() if authorization.startswith("Bearer ") else ""
    if not token:
        raise Refused(401, "authentication_error", "send the site's signed token as Authorization: Bearer")
    try:
        app = site_agents.site_for_request(token)
        wire.verify_token(token, assertions.keys_for_app(app, token), audiences=audiences(),
                          algorithms=assertions.allowed_algorithms())
    except (site_agents.SiteAgentsRefused, assertions.AssertionError_, ContractError) as exc:
        raise Refused(401, "authentication_error", f"{exc.code}: {exc.message}") from exc
    finally:
        # The answer can take minutes; don't hold a database connection through it.
        if not connection.in_atomic_block:
            connection.close()
    if not app.may_call_claude:
        raise Refused(403, "permission_error", f"{app.name} may not call Claude; a canopy superuser turns it on")
    return app


def _request(raw: bytes) -> dict:
    """The body, checked only for what would otherwise be answered wrongly: Claude Code fills in
    a model or `max_tokens` the site left out. Everything else is Anthropic's to judge."""
    def invalid(message: str) -> Refused:
        return Refused(400, "invalid_request_error", message)

    try:
        body = json.loads(raw)
    except (ValueError, RecursionError) as exc:
        raise invalid("the body is not JSON") from exc
    if not isinstance(body, dict):
        raise invalid("the body is not an object")
    if not isinstance(body.get("model"), str) or not body["model"] or body["model"].startswith("-"):
        raise invalid("model: a model id is required")
    if not isinstance(body.get("messages"), list) or not body["messages"]:
        raise invalid("messages: at least one message is required")
    if type(body.get("max_tokens")) is not int or body["max_tokens"] < 1:
        raise invalid("max_tokens: a positive integer is required")
    for field, why in REFUSED.items():
        if body.get(field) is not None:
            raise invalid(f"{field} is not served through canopy: {why}")
    # Claude Code sends its own, which names the account it is signed in as.
    body.pop("metadata", None)
    return body


class Answer:
    """Anthropic's `Message`, put together from its events: the answer to a call that does not
    stream, and what the log says of any call."""

    def __init__(self):
        self.message: dict = {}
        self._json: dict[int, str] = {}

    @property
    def model(self) -> str:
        return str(self.message.get("model") or "")[:120]

    def tokens(self) -> dict[str, int]:
        usage = self.message.get("usage") or {}
        return {f: usage[f] for f in USAGE if type(usage.get(f)) is int and usage[f] >= 0}

    def add(self, event: dict) -> None:
        kind = event.get("type")
        if kind == "message_start":
            self.message = {**event["message"], "content": []}
        elif kind == "content_block_start":
            self.message["content"].append(dict(event["content_block"]))
        elif kind == "content_block_delta":
            self._delta(event["index"], event["delta"])
        elif kind == "content_block_stop" and event["index"] in self._json:
            self.message["content"][event["index"]]["input"] = json.loads(self._json.pop(event["index"]) or "{}")
        elif kind == "message_delta":
            self.message.update({k: v for k, v in event["delta"].items()})
            self.message["usage"] = {**(self.message.get("usage") or {}),
                                     **{k: v for k, v in (event.get("usage") or {}).items() if v is not None}}
            self.message.update({k: v for k, v in event.items() if k not in ("type", "delta", "usage")})

    def _delta(self, index: int, delta: dict) -> None:
        block, kind = self.message["content"][index], delta.get("type")
        if kind == "input_json_delta":
            self._json[index] = self._json.get(index, "") + delta["partial_json"]
        elif kind == "citations_delta":
            block["citations"] = [*(block.get("citations") or []), delta["citation"]]
        elif kind == "signature_delta":
            block["signature"] = delta["signature"]
        else:  # text_delta, thinking_delta: the field is named for the kind
            for field, value in delta.items():
                if field != "type" and isinstance(value, str):
                    block[field] = (block.get(field) or "") + value


def _record(app: AppCredential, status: int, started: float, answer: Answer, error: str) -> None:
    SiteClaudeCall.objects.create(
        app=app, app_name=app.name, endpoint=PATH, status=status, model=answer.model, error=error[:60],
        ms=int((time.monotonic() - started) * 1000), **answer.tokens())
    metering.write_site_call(app, answer.message)


async def _log(*args) -> None:
    try:
        await sync_to_async(_record)(*args)
    except Exception:  # noqa: BLE001 — a lost row must not lose the site its answer
        logger.exception("site claude: could not record a call")


@csrf_exempt
async def anthropic_api(request: HttpRequest, path: str) -> HttpResponse:
    try:
        response = await _messages(request, path)
    except Refused as exc:
        response = exc.response()
    response["request-id"] = f"req_canopy_{uuid.uuid4().hex}"
    return response


async def _messages(request: HttpRequest, path: str) -> HttpResponse:
    started = time.monotonic()
    app = await sync_to_async(authorize)(request.headers.get("Authorization", ""))
    if request.method != "POST" or path != PATH:
        raise Refused(404, "not_found_error", f"{request.method} /{path} is not served through canopy")
    # Not `request.body`: that stops at DATA_UPLOAD_MAX_MEMORY_SIZE.
    raw = request.read(MAX_BODY + 1)
    if len(raw) > MAX_BODY:
        raise Refused(413, "request_too_large", "the request is over 2 MB")
    body = _request(raw)
    stream = bool(body.pop("stream", False))
    betas = ",".join(b for b in (x.strip() for x in request.headers.get("anthropic-beta", "").split(","))
                     if b and b != TOKEN_BETA)

    answer = Answer()
    batches = model_calls.answer(app.workspace_id, {"body": body, "betas": betas})

    async def events():
        """Every event, folded into `answer` as it passes; the call is logged however it ends."""
        status, error = 200, "interrupted"
        try:
            async for batch in batches:
                for event in batch:
                    answer.add(event)
                yield batch
            error = ""
        except model_calls.Failed as exc:
            status, error = exc.status, exc.kind
            raise
        finally:
            await batches.aclose()
            await _log(app, status, started, answer, error)

    parts = events()
    try:
        # Until there is an event, a failure can still be the HTTP status Anthropic would give.
        first = await anext(parts)
        while not first:
            first = await anext(parts)
        if not stream:
            async for _ in parts:
                pass
            return JsonResponse(answer.message)
    except model_calls.Failed as exc:
        raise Refused(exc.status, exc.kind, exc.message) from exc
    except StopAsyncIteration:
        raise Refused(502, "api_error", "the answer was empty") from None
    finally:
        if not stream:
            await parts.aclose()

    async def relay():
        try:
            yield b"".join(map(_sse, first))
            async for batch in parts:
                yield b"".join(map(_sse, batch or [{"type": "ping"}]))
        except model_calls.Failed as exc:
            yield _sse(_error(exc.kind, exc.message))
        finally:
            await parts.aclose()

    response = StreamingHttpResponse(relay(), content_type="text/event-stream; charset=utf-8")
    response["Cache-Control"] = "no-cache"
    response["X-Accel-Buffering"] = "no"
    return response


def _sse(event: dict) -> bytes:
    return f"event: {event.get('type')}\ndata: {json.dumps(event, separators=(',', ':'))}\n\n".encode()

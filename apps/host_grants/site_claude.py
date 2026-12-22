"""Anthropic's API for an authorized host site, on canopy's key: `/api/sites/anthropic/v1/…`.

A pass-through, not an API of canopy's own. The site points Anthropic's SDK here
(`canopy_sdk.claude`); the body, the query, the `anthropic-*` headers, the status, the errors and
the event stream cross unread and unchanged, so a new model or parameter needs no change here.
canopy replaces the credential and nothing else:

- the site proves itself with a short-lived token signed by its own key (`canopy_sdk.claude`),
  which never goes upstream;
- a canopy superuser must have turned `AppCredential.may_call_claude` on, since canopy pays;
- `ENDPOINTS` are the calls that keep nothing. Files, batches and the rest hold objects that
  belong to the KEY, so on canopy's one key a site could list another's.

Each call leaves a `SiteClaudeCall` row (site, model, tokens, outcome), never the prompt or answer.
docs/architecture/site-claude.md.
"""
from __future__ import annotations

import json
import logging
import re
import ssl
import time
from functools import cache

import httpx2
from asgiref.sync import sync_to_async
from canopy_sdk import claude as wire
from canopy_sdk.contract import ContractError
from django.conf import settings
from django.db import connection
from django.http import HttpRequest, HttpResponse, JsonResponse, StreamingHttpResponse
from django.views.decorators.csrf import csrf_exempt

from apps.embedding import assertions
from apps.tokens.models import AppCredential, SiteClaudeCall

from . import client_identity, site_agents

logger = logging.getLogger(__name__)

UPSTREAM = "https://api.anthropic.com"
ENDPOINTS = (
    ("POST", re.compile(r"v1/messages")),
    ("POST", re.compile(r"v1/messages/count_tokens")),
    ("GET", re.compile(r"v1/models")),
    ("GET", re.compile(r"v1/models/[A-Za-z0-9][A-Za-z0-9._:@-]*")),
)
#: Anthropic's own limit on a Messages request.
MAX_BODY = 32 * 1024 * 1024
#: Its SDKs' default: a long answer is quiet until it is done.
TIMEOUT = httpx2.Timeout(600, connect=10)
#: Set by the SDK because it holds a token, not a key; upstream sees canopy's key.
TOKEN_BETA = "oauth-2025-04-20"
_REQUEST_HEADERS = ("content-type", "accept", "user-agent")
_RESPONSE_HEADERS = ("content-type", "request-id", "retry-after", "retry-after-ms", "cache-control")
#: The most of a plain JSON answer kept to read its usage from.
_USAGE_BYTES = 8 * 1024 * 1024


class Refused(Exception):  # noqa: N818 — named as site_agents.SiteAgentsRefused
    """canopy's own refusal, in Anthropic's error shape so its SDK raises its own exceptions."""

    def __init__(self, status: int, kind: str, message: str):
        super().__init__(message)
        self.status, self.kind, self.message = status, kind, message

    def response(self) -> JsonResponse:
        return JsonResponse({"type": "error", "error": {"type": self.kind, "message": f"canopy: {self.message}"}},
                            status=self.status)


def audiences() -> list[str]:
    bases = [client_identity.public_base(), getattr(settings, "CANOPY_PUBLIC_BASE_URL", "") or ""]
    return list(dict.fromkeys(wire.base_url(b) for b in bases if b))


def _key() -> str:
    value = (settings.SITE_CLAUDE_API_KEY or "").strip()
    return "" if value == "PLACEHOLDER" else value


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


def _forwarded(request: HttpRequest) -> dict[str, str]:
    headers = {k.lower(): v for k, v in request.headers.items()}
    out = {k: v for k, v in headers.items()
           if k in _REQUEST_HEADERS or k.startswith(("anthropic-", "x-stainless-"))}
    # Which workspace is the key's business, and the key is canopy's.
    out.pop("anthropic-workspace-id", None)
    betas = [b for b in (x.strip() for x in out.pop("anthropic-beta", "").split(",")) if b and b != TOKEN_BETA]
    if betas:
        out["anthropic-beta"] = ",".join(betas)
    # Uncompressed, so the usage can be read off the bytes passing through.
    return {**out, "accept-encoding": "identity", "x-api-key": _key()}


class _Usage:
    """Reads the model and token counts off the answer's bytes as they pass."""

    FIELDS = ("input_tokens", "output_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")

    def __init__(self, content_type: str):
        self._sse = content_type.startswith("text/event-stream")
        self._buf = b""
        self.model, self.error, self.tokens = "", "", {}

    def feed(self, chunk: bytes) -> None:
        if self._sse:
            *lines, self._buf = (self._buf + chunk).split(b"\n")
            for line in lines:
                if line.startswith(b"data:") and (b'"usage"' in line or b'"error"' in line):
                    self._read(line[5:])
        elif len(self._buf) < _USAGE_BYTES:
            self._buf += chunk

    def done(self) -> None:
        if not self._sse:
            self._read(self._buf)

    def _read(self, raw: bytes) -> None:
        try:
            data = json.loads(raw)
        except ValueError:
            return
        if not isinstance(data, dict):
            return
        # A stream's first event carries the message; its last ones the running totals.
        message = data["message"] if isinstance(data.get("message"), dict) else data
        if isinstance(message.get("model"), str):
            self.model = message["model"][:120]
        if data.get("type") == "error" and isinstance(data.get("error"), dict):
            self.error = str(data["error"].get("type") or "error")[:60]
        usage = message.get("usage")
        if isinstance(usage, dict):
            self.tokens.update({f: usage[f] for f in self.FIELDS
                                if isinstance(usage.get(f), int) and usage[f] >= 0})


def _record(app: AppCredential, endpoint: str, status: int, started: float, usage: _Usage | None = None,
            error: str = "") -> None:
    SiteClaudeCall.objects.create(
        app=app, app_name=app.name, endpoint=endpoint[:120], status=status,
        model=usage.model if usage else "", error=error or (usage.error if usage else ""),
        ms=int((time.monotonic() - started) * 1000), **(usage.tokens if usage else {}))


async def _log(*args, **kw) -> None:
    try:
        await sync_to_async(_record)(*args, **kw)
    except Exception:  # noqa: BLE001 — a lost row must not lose the site its answer
        logger.exception("site claude: could not record a call")


@cache
def _tls() -> ssl.SSLContext:
    return httpx2.create_ssl_context()


def _client() -> httpx2.AsyncClient:
    return httpx2.AsyncClient(base_url=UPSTREAM, timeout=TIMEOUT, verify=_tls(), follow_redirects=False)


@csrf_exempt
async def anthropic_api(request: HttpRequest, path: str) -> HttpResponse:
    try:
        return await _pass_through(request, path)
    except Refused as exc:
        return exc.response()


async def _pass_through(request: HttpRequest, path: str) -> HttpResponse:
    started = time.monotonic()
    app = await sync_to_async(authorize)(request.headers.get("Authorization", ""))
    if not any(request.method == m and rx.fullmatch(path) for m, rx in ENDPOINTS):
        raise Refused(404, "not_found_error", f"{request.method} /{path} is not served through canopy")
    if not _key():
        raise Refused(503, "api_error", "no Anthropic key is configured")
    # Not `request.body`: that stops at DATA_UPLOAD_MAX_MEMORY_SIZE, far under Anthropic's limit.
    body = request.read(MAX_BODY + 1)
    if len(body) > MAX_BODY:
        raise Refused(413, "request_too_large", "the request is over 32 MB")

    client = _client()
    query = request.META.get("QUERY_STRING", "")
    try:
        upstream = await client.send(
            client.build_request(request.method, f"/{path}" + (f"?{query}" if query else ""),
                                 content=body or None, headers=_forwarded(request)), stream=True)
    except httpx2.HTTPError as exc:
        await client.aclose()
        timed_out = isinstance(exc, httpx2.TimeoutException)
        status = 504 if timed_out else 502
        await _log(app, path, status, started, error=type(exc).__name__)
        raise Refused(status, "timeout_error" if timed_out else "api_error",
                      f"Anthropic could not be reached ({type(exc).__name__})") from exc
    except BaseException:
        await client.aclose()
        raise
    if upstream.status_code == 401:
        # canopy's key, not the site's token: as a 401 the site would go looking for a fault it cannot have.
        await upstream.aclose()
        await client.aclose()
        logger.error("site claude: Anthropic refused canopy's key")
        await _log(app, path, 503, started, error="canopy_key_refused")
        raise Refused(503, "api_error", "Anthropic refused canopy's key; canopy's operators must replace it")

    usage = _Usage(upstream.headers.get("content-type", ""))

    async def relay():
        error = "interrupted"
        try:
            async for chunk in upstream.aiter_raw():
                usage.feed(chunk)
                yield chunk
            usage.done()
            error = ""
        finally:
            await upstream.aclose()
            await client.aclose()
            await _log(app, path, upstream.status_code, started, usage, error=error)

    response = StreamingHttpResponse(relay(), status=upstream.status_code)
    del response["Content-Type"]
    for name, value in upstream.headers.items():
        if name.lower() in _RESPONSE_HEADERS or name.lower().startswith(("anthropic-", "x-should-retry")):
            response[name] = value
    response["X-Accel-Buffering"] = "no"
    return response

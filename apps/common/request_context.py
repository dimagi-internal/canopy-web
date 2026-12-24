"""WHO is calling, from WHAT, on behalf of WHICH parent — for the request in flight.

Without it, a scratch script in one Claude session that posts chat messages to
an agent with a person's PAT leaves only a runner log line plus
`initiator_via=chat / assurance=pat` — byte-identical to the web UI. Nothing
would say a token (which one?), a script (which?), or a parent session (whose?)
was behind it. This module captures that, once, at the edge:

* `RequestContextMiddleware` (after `BearerTokenAuthMiddleware`, so the
  credential is known) mints or accepts an `X-Request-Id`, echoes it on the
  response, and binds a contextvar for the life of the request.
* `RequestIdFilter` stamps that id on every log record emitted meanwhile, and says
  on a warning or error who was calling.
* `apps/harness/provenance.py` reads the contextvar when a Turn or Session is
  created, so no view has to thread a request through to the service layer.

Everything here is CLAIMED by the caller except the credential: the user agent,
`X-Canopy-Client` and the parent headers are correlation material a caller can
set to anything. They are recorded verbatim (clamped) and never authorize.
"""
from __future__ import annotations

import contextvars
import logging
import re
import uuid
from collections.abc import Callable, Iterator
from contextlib import contextmanager

from django.http import HttpRequest, HttpResponse

#: The request-correlation header — accepted when well-formed, minted otherwise,
#: and always echoed on the response.
REQUEST_ID_HEADER = "X-Request-Id"
#: What program is calling ("canopy-runner", "e2e_session_chat.py", "canopy-cli").
CLIENT_HEADER = "X-Canopy-Client"
#: Parent headers: the turn / session / Claude session the CALLER was running
#: inside when it made this request. The `canopy` CLI fills them from
#: CANOPY_TURN_ID / CANOPY_SESSION_ID / CLAUDE_CODE_SESSION_ID, which runners
#: export into every session they launch. The parent TURN is the whole contract:
#: it already records which runner claimed it (so the runner's kind and host), so
#: nothing runner-specific is accepted here and a new kind of runner only has to
#: export CANOPY_TURN_ID. (`X-Canopy-Parent-Task` / `-Host` from older clients
#: are ignored.)
PARENT_HEADERS = {
    "turn": "X-Canopy-Parent-Turn",
    "session": "X-Canopy-Parent-Session",
    "claude_session": "X-Canopy-Claude-Session",
}

_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._:\-]{1,128}$")
_CONTROL_RE = re.compile(r"[\x00-\x1f\x7f]")
MAX_HEADER = 200

_current: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "canopy_request_context", default=None,
)


def current() -> dict:
    """The context of the request in flight, or {} outside one."""
    return _current.get() or {}


def request_id() -> str:
    return current().get("request_id", "")


@contextmanager
def bound(info: dict) -> Iterator[dict]:
    """Bind `info` as the current context for the duration of the block."""
    token = _current.set(info)
    try:
        yield info
    finally:
        _current.reset(token)


def clean(value, limit: int = MAX_HEADER) -> str:
    """A header value safe to log and store: control characters out, clamped."""
    return _CONTROL_RE.sub("", str(value or "")).strip()[:limit]


def mint_request_id(raw: str = "") -> str:
    raw = (raw or "").strip()
    return raw if _REQUEST_ID_RE.match(raw) else uuid.uuid4().hex


def client_ip(request: HttpRequest) -> str:
    """The caller's address (`apps/common/client_ip`), clamped for storage.
    Correlation, not evidence."""
    from .client_ip import client_ip as _client_ip

    return clean(_client_ip(request), 64)


def _meta(request: HttpRequest, header: str) -> str:
    return clean(request.META.get("HTTP_" + header.upper().replace("-", "_"), ""))


def credential_of(request: HttpRequest) -> dict | None:
    """The credential that authenticated this request, as stamped by
    `BearerTokenAuthMiddleware` (`request.auth_credential`), or a browser session."""
    cred = getattr(request, "auth_credential", None)
    if cred:
        return dict(cred)
    user = getattr(request, "user", None)
    if user is not None and getattr(user, "is_authenticated", False):
        return {"type": "session", "id": None, "label": ""}
    return None


def _user_id(request: HttpRequest):
    user = getattr(request, "user", None)
    if user is not None and getattr(user, "is_authenticated", False):
        return user.pk
    return None


def parent_from_headers(request: HttpRequest) -> dict:
    out = {}
    for key, header in PARENT_HEADERS.items():
        value = _meta(request, header)
        if value:
            out[key] = value
    return out


def from_request(request: HttpRequest, *, request_id_value: str | None = None) -> dict:
    """The context for one HTTP request. Empty values are dropped."""
    info = {
        "request_id": request_id_value or mint_request_id(_meta(request, REQUEST_ID_HEADER)),
        "ip": client_ip(request),
        "user_agent": _meta(request, "User-Agent"),
        "client": _meta(request, CLIENT_HEADER),
        "credential": credential_of(request),
        # Who the credential authenticated, so a record made deep in a service
        # (`canopy_sessions.lifecycle`) can name them without a request in hand.
        "user_id": _user_id(request),
        "via_mcp": bool(getattr(request, "via_mcp", False)),
        "mcp_tool": clean(getattr(request, "mcp_tool", "") or ""),
        "parent": parent_from_headers(request),
    }
    # A confined session's caller token names the turn it was minted for: that
    # turn is the parent of anything this request starts, whatever the headers say
    # (a header naming another turn would drop the lineage a sensitive turn passes on).
    cred = info["credential"] or {}
    if cred.get("turn_id"):
        info["parent"]["turn"] = str(cred["turn_id"])
    return {k: v for k, v in info.items() if v not in ("", None, {}, False)}


class RequestContextMiddleware:
    """Bind `from_request` for the request and echo `X-Request-Id`.

    After `BearerTokenAuthMiddleware` in `MIDDLEWARE`: the credential it stamps
    is half of what this records.
    """

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        info = from_request(request)
        request.request_id = info["request_id"]
        request.provenance_context = info
        with bound(info):
            response = self.get_response(request)
        try:
            response[REQUEST_ID_HEADER] = info["request_id"]
        except Exception:  # noqa: BLE001 — a header must never fail a response
            pass
        return response


def caller_fields(info: dict) -> dict:
    """Who a request came from, as log fields: ids and what the caller calls itself,
    never an address or a credential's own label (a person types it) — but for a
    runner's key, whose label is the runner's name."""
    cred = info.get("credential") or {}
    named = cred.get("label") if cred.get("type") == "runner_key" else cred.get("id")
    out = {
        "user_id": info.get("user_id"),
        "credential": ":".join(str(p) for p in (cred.get("type"), named) if p),
        "client": info.get("client"),
        "mcp_tool": info.get("mcp_tool"),
        "parent_turn": (info.get("parent") or {}).get("turn"),
    }
    return {k: v for k, v in out.items() if v}


class RequestIdFilter(logging.Filter):
    """Stamp `record.request_id` ("" outside a request) on every record; on a warning
    or worse, also who was calling (`caller_fields`) and why the API refused them
    (`request.refusal`, set in apps/api/api.py).

    Django logs a refused request, and `SLOW_REQUEST` a slow one, after the context is
    unbound, so for a record that carries its request the context is read off that."""

    def filter(self, record: logging.LogRecord) -> bool:
        request = getattr(record, "request", None)
        info = current() or getattr(request, "provenance_context", None) or {}
        if not getattr(record, "request_id", ""):
            record.request_id = info.get("request_id", "")
        if record.levelno >= logging.WARNING:
            fields = caller_fields(info) if info else {}
            refusal = getattr(request, "refusal", "")
            if refusal:
                fields["refusal"] = refusal
            for key, value in fields.items():
                if not hasattr(record, key):
                    setattr(record, key, value)
        return True

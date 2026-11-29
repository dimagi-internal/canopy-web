"""A screen's call to a provider: `POST /api/connections/{provider}/request`.

A dynamic view or app page never holds a token. It asks here, on the signed-in person's session,
and this does the checks in order, each before anything more is read: a session, the surface and
whether the person may open it, the allowlist (`calls`), what that surface declared
(`declarations`), whose connection, a write's operation. Only then is a token read
(`server_tokens`) and the provider called, with no transaction held, no redirect followed, the
answer capped, and a limit on how many wait at once and how long each may take.

The route is a plain `def`: Django runs it on a worker thread, as it does every route that calls a
provider, so the wait for the provider blocks that thread and not the event loop. That is why
`_in_flight` exists, and why the read has a wall-clock limit.

A composite call (`calls.expand`) is taken apart before anything is read: each call inside it is
checked against the declaration as if made alone, each write inside it spends one place on the lease
(all of them before it is sent, or none), and each write inside it is its own Event, as it would be
alone. It is still one request to the provider, so one place in flight.

Every refusal is a `services.ConnectionError` whose message is a sentence for the screen
(`problems.problem_for_call`). A token appears in none of them, in no log and no Event: an answer
is scrubbed of it as soon as it is read, and an exception from `requests`, which can quote the URL,
is never passed on. A write is an Event once it has been sent, whatever came back. A read is a log
line. Neither says what was asked or answered, only where.
"""
from __future__ import annotations

import json
import re
import threading
import time
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import timedelta
from urllib.parse import quote, quote_plus
from uuid import UUID

import orjson
import requests
import urllib3
from django.core.cache import cache
from django.db.models import DateTimeField, F, Value
from django.db.models.functions import Least
from django.urls import reverse
from django.utils import timezone

from apps.api.renderers import orjson_bytes
from apps.common.rate_limit import over
from apps.common.views_debug import is_machine
from apps.workspaces.links import base_url
from apps.workspaces.models import Workspace

from . import calls, declarations, providers, server_key, server_tokens, services, temporary
from .models import Connection, ConnectionOperation, ConnectionSurfaceShare

RATE_WINDOW_SECONDS = 60
# No count of calls over time: how many a person makes is the provider's to limit, and its own
# refusal (a 429) goes back to the screen as the provider's answer. Only the threads they hold are
# bounded here (`MAX_IN_FLIGHT_*`), and clicks that open a write (`OPERATIONS_PER_MINUTE`).
CONNECT_SECONDS, READ_SECONDS = 5, 30
#: The whole call, however the bytes arrive: `READ_SECONDS` only bounds one wait for them.
TOTAL_SECONDS = 35
#: Calls waiting on a provider at once, each holding a worker thread, per person and per process.
MAX_IN_FLIGHT_PER_PERSON, MAX_IN_FLIGHT = 10, 50
LAST_USED_EVERY_SECONDS = 60
MAX_REQUEST_BYTES = 1024 * 1024
MAX_RESPONSE_BYTES = 5 * 1024 * 1024
MAX_TEXT_CHARS = 1000
#: A lease slides: it ends this long after its last write (or its opening, before any)...
OPERATION_SECONDS = 120
#: ...and this long after its opening, however it is written to.
OPERATION_HARD_LIMIT_SECONDS = 600
OPERATION_MAX_WRITES = 500
#: A screen whose only writes are Drive label changes on the viewer's own Google account gets a click as
#: long as the hour of Google access the viewer granted for their own screens (`temporary=1&for_screens=1`):
#: one click can clear a whole folder. Label changes are all such a screen can make, and only to files the
#: viewer may already relabel; the hour still ends it, and nothing renews it.
DRIVE_LABEL_WRITES = frozenset({("POST", "files/*/modifyLabels")})
DRIVE_LABEL_OPERATION_SECONDS = 900
DRIVE_LABEL_OPERATION_HARD_LIMIT_SECONDS = 3600
DRIVE_LABEL_OPERATION_MAX_WRITES = 20000
OPERATIONS_PER_MINUTE = 60
_CHUNK_BYTES = 64 * 1024
_REDACTED = b"[redacted]"

_monotonic = time.monotonic

_flying_lock = threading.Lock()
_flying: Counter = Counter()


def _title(provider: str) -> str:
    return getattr(providers.CLASSES.get(provider), "title", provider)


#: The one provider header a screen may ask for: save past the org's duplicate rules ("Create anyway"),
#: on a single record's create or update only (`_duplicates_header`).
DUPLICATE_RULE_HEADER = ("Sforce-Duplicate-Rule-Header", "allowSave=true")
_DUPLICATES_ON = frozenset({("POST", "sobjects/{type}"), ("POST", "sobjects/{type}/{id}"),
                            ("PATCH", "sobjects/{type}/{id}")})

#: Salesforce's own count of the org's API use (`api-usage=18/15000`), passed to the page as `limits`.
LIMIT_INFO_HEADER = "Sforce-Limit-Info"
_LIMIT_INFO = re.compile(r"[A-Za-z0-9_\-=/,; ]{1,200}")
#: The longest wait a provider's `Retry-After` is passed on as (seconds).
MAX_RETRY_AFTER = 3600
#: A provider status that says it is limiting calls or busy: it did not do what was asked.
_LIMITED_STATUSES = frozenset({429, 503})


@dataclass(frozen=True)
class _Window:
    """How far one click goes: ends `idle` seconds after its last write, `hard` after the click, at
    `max_writes` writes."""
    idle: int
    hard: int
    max_writes: int


_CLICK = _Window(OPERATION_SECONDS, OPERATION_HARD_LIMIT_SECONDS, OPERATION_MAX_WRITES)
_DRIVE_LABELS_CLICK = _Window(DRIVE_LABEL_OPERATION_SECONDS, DRIVE_LABEL_OPERATION_HARD_LIMIT_SECONDS,
                              DRIVE_LABEL_OPERATION_MAX_WRITES)


def _window(surface: declarations.Surface) -> _Window:
    """The long click only when EVERY write the screen declares is a Drive label change on the viewer's
    own Google account; anything else on the screen keeps the ordinary click."""
    lines = surface.write_lines()
    if lines and all(line.get("provider") == "google" and line.get("as") == "viewer"
                     and (line.get("method"), line.get("path")) in DRIVE_LABEL_WRITES for line in lines):
        return _DRIVE_LABELS_CLICK
    return _CLICK


@dataclass
class _Sent:
    """What an audit line can say about a call: whether anything left, and what came back."""
    sent: bool = False
    status: int | None = None
    outcome: str = "answered"
    #: `LIMIT_INFO_HEADER` as it came, when it is plain; and the provider's `Retry-After`, in seconds.
    limits: str | None = None
    retry_after: int | None = None
    #: The answer's JSON, for a composite call's per-part audit.
    answer: object = None


@dataclass(frozen=True)
class _Planned:
    """A call as checked: what is sent (`matched`, `query`, `body`) and, for a composite call, its parts.
    A composite call's `matched` carries the kind its parts make it: a write when any part is one."""
    matched: calls.Match
    query: dict
    body: object
    composite: calls.Composite | None = None
    #: Headers sent beside the token: only ever `DUPLICATE_RULE_HEADER`, when asked for and allowed.
    headers: tuple[tuple[str, str], ...] = ()

    @property
    def parts(self) -> tuple[calls.Match, ...]:
        return self.composite.parts if self.composite else (self.matched,)

    @property
    def writes(self) -> int:
        if self.composite:
            return self.composite.writes
        return 1 if self.matched.rule.kind == "write" else 0


def call(request, provider: str, payload) -> dict:
    """The provider's `{status, body}` (`text` too, for an answer that isn't JSON), or a
    `services.ConnectionError`. Takes the request, not only its user: whether a session is behind it,
    and which workspaces this request may read a view in, are the request's."""
    _require_session(request)
    if len(request.body) > MAX_REQUEST_BYTES:  # what arrived, not what it parsed to
        raise services.ConnectionError("request_too_large", "That is too much to send in one call.")
    user = request.user
    surface = declarations.resolve_surface(request, payload.surface.model_dump())
    plan = _allowed(provider, payload)
    _check_declared(surface, provider, payload, plan)
    matched, query = plan.matched, plan.query
    try:
        if _on_temporary(user, provider, surface, payload.as_):
            return _call_on_temporary(user, provider, surface, plan, payload)
        conn = (_shared_connection(user, provider, surface, payload.agent) if payload.as_ == "shared"
                else _viewer_connection(user, provider, surface))
        if plan.writes:
            _check_operation(user, conn, surface, matched, payload.operation_id, plan.writes)
        sent = _Sent()
        with _in_flight(user.pk):
            try:
                return _exchange(conn, provider, matched, query, plan.body, sent, plan.headers)
            finally:
                if sent.sent:
                    _mark_used(conn)
                    _audit(conn, user, surface, plan, payload.operation_id, payload.as_, sent)
    except services.ConnectionError as exc:
        said = _said_to_this_caller(exc, provider, payload.as_, payload.agent)
        # Connecting their own account wouldn't bring an agent's back.
        # Google's hour (while canopy-web may not use a stored Google), or a grant that renews (Salesforce).
        grant = payload.as_ == "viewer" and (temporary.renews(provider) or (
            provider in calls.TEMPORARY_ONLY and temporary.supported(provider) and not _server_calls(provider)))
        if grant and temporary.renews(provider):
            said = _ask_for_a_grant(said, provider)
        if payload.as_ == "viewer" and (said.code == "not_connected" or getattr(said, "connect_again", False)):
            start = reverse("connections_start", args=[provider, surface.workspace])
            if grant:  # a grant for this person's screens, for a while: nothing stored, no passkey
                start += "?temporary=1&for_screens=1"
                # An app's page asks for itself: the grant it starts is for that app's pages alone.
                if (for_app := temporary.surface_for_app(surface)):
                    start += f"&for_app={quote(for_app, safe='')}"
            said.members = {"connect_url": f"{base_url()}{start}"}
        raise said from None


#: What a viewer is told when a call can't run on their own account and a grant for screens would fix it:
#: no grant and no stored connection canopy-web may use (`not_connected`, `server_use_off`), or one that
#: ended (`session_ended`, and a stored one the provider no longer takes).
_GRANT_ANSWERS = frozenset({"not_connected", "server_use_off", "session_ended", "needs_reconnect", "server_refused"})


def _ask_for_a_grant(said: services.ConnectionError, provider: str) -> services.ConnectionError:
    """For a provider whose grants renew: the refusal, reworded as the one thing the viewer can do, allow
    `provider` for their screens for as long as they choose (the `connect_url` starts that). The code is
    kept, so a page that reads it as signed out still does."""
    if said.code not in _GRANT_ANSWERS:
        return said
    title = _title(provider)
    ended = said.code == "session_ended" or (said.code != "server_use_off" and getattr(said, "connect_again", False))
    if ended:
        sentence = f"Your {title} access for this page has ended. Click Allow {title} to allow it again."
    else:
        sentence = (f"This page reads your {title} account, and you haven't allowed that right now. Click Allow "
                    f"{title} and choose for how long.")
    out = services.ConnectionError(said.code, sentence)
    out.connect_again = True
    return out


def _server_calls(provider: str) -> bool:
    """Whether canopy-web may call this provider with a person's stored connection (its `server_calls`)."""
    return bool(getattr(providers.CLASSES.get(provider), "server_calls", False))


def _grant_for(user, provider: str, surface: declarations.Surface):
    """The viewer's grant for THIS screen (`temporary.for_screens`): an app page's, made for that app; a
    screen in no app's, made for such screens. Never another app's."""
    return temporary.for_screens(user, provider, surface.workspace, temporary.surface_for_app(surface))


def _on_temporary(user, provider: str, surface: declarations.Surface, as_: str = "viewer") -> bool:
    """Whether a screen's call runs on the viewer's own grant for this screen (`_grant_for`).

    Only a call `as: viewer`: an agent's account shared with the screen is never the viewer's grant.
    A `calls.TEMPORARY_ONLY` provider whose `server_calls` is off (Google today): always, never a stored
    connection. Any other provider that can be granted (`temporary.supported`: Salesforce, for as long as
    the person chose) runs on the viewer's grant while they have one, and otherwise on their stored
    connection with "canopy-web can use this" on (`_viewer_connection`, `server_tokens`), which agents'
    own screens and older set-ups rely on. The rules, declarations, leases and audit are the same either
    way, so nothing else changes."""
    if as_ != "viewer" or not temporary.supported(provider):
        return False
    if provider in calls.TEMPORARY_ONLY and not _server_calls(provider):
        return True
    return _grant_for(user, provider, surface) is not None


def _call_on_temporary(user, provider: str, surface: declarations.Surface, plan: _Planned, payload) -> dict:
    """A call on the viewer's own access for this screen (`_grant_for`: its app's grant, or the grant for
    screens in no app, in the surface's workspace), never a stored connection. None, or one the provider
    no longer takes, is `not_connected` / `session_ended` with a `connect_url` that grants a new one. A grant
    that renews (Salesforce) is renewed when its access token ran out, or once on a 401. The same order of
    checks, limits and audit as any other call, composite calls and the duplicate-rule header included."""
    title = _title(provider)
    matched, query = plan.matched, plan.query
    # No app here means no grant can ever be made: say so, without the link that grants one, or the
    # page loops through a start that lands straight back on it.
    services.app_serving(surface.workspace, provider)
    row = _grant_for(user, provider, surface)
    if row is None:
        raise services.NotConnected(f"This page needs your {title} for the next hour. Allow it, then try again.")
    # An hour allowed before the app's admin ticked another permission: the provider would refuse what
    # needs it, so ask again now rather than spend a write on a call bound to be refused.
    if providers.for_app(row.app).missing_scopes(tuple(row.scopes.split())):
        again = services.ConnectionError("scope_added", f"This page now needs more of your {title} than you "
                                                        "allowed. Allow it again, then try again.")
        again.connect_again = True
        raise again
    if plan.writes:
        _spend_write(user, payload.operation_id, surface, plan.writes)
    sent = _Sent()
    # Recorded against the workspace the screen is in, which a parent's shared app is not.
    where = (row.app.workspace if row.app.workspace_id == surface.workspace
             else Workspace.objects.filter(slug=surface.workspace).first() or row.app.workspace)
    subject = replace(temporary._subject(row), workspace=where)
    ended = services.ConnectionError("session_ended", f"Your hour of {title} for this page has ended. "
                                                      "Allow it again, then try again.")
    ended.connect_again = True
    with _in_flight(user.pk):
        try:
            deadline = _monotonic() + TOTAL_SECONDS
            try:
                row = temporary.current(row)
            except temporary.Ended:
                raise ended from None
            got = server_tokens.Access(temporary.token_of(row), row.instance_url, "")
            status, raw = _ask(provider, matched, query, plan.body, got, deadline, sent, plan.headers)
            # Refused, so it did not land: once more on a renewed token when the grant renews, else it has ended.
            if status == 401 and row.refresh_token:
                try:
                    row = temporary.renewed(row, row.token)
                except temporary.Ended:
                    raise ended from None
                got = server_tokens.Access(temporary.token_of(row), row.instance_url, "")
                status, raw = _ask(provider, matched, query, plan.body, got, deadline, sent, plan.headers)
            if status == 401:
                raise ended
            return _answer(status, raw, provider, matched, sent)
        finally:
            if sent.sent:
                _audit_plan(subject, provider, user, surface, plan, payload.operation_id, "viewer", sent)


def open_operation(request, surface_ref: dict) -> dict:
    """A lease on this person writing from this screen at this revision: `{operation_id, expires_at,
    hard_limit_at, writes}`. Nothing here sees a click, which is the page's to check before it asks.
    What the lease does is limit how far a script that gets one can go."""
    _require_session(request)
    surface = declarations.resolve_surface(request, surface_ref)
    writes = _lease_writes(request.user, surface)
    if over(f"connections:operations:{request.user.pk}", OPERATIONS_PER_MINUTE, RATE_WINDOW_SECONDS):
        raise services.ConnectionError("rate_limited", "Too many clicks in the last minute; wait a moment and try "
                                                       "again.")
    now = timezone.now()
    window = _window(surface)
    row = ConnectionOperation.objects.create(
        user=request.user, surface_kind=surface.kind, surface_ref=surface.full_ref, revision=surface.revision,
        expires_at=now + timedelta(seconds=window.idle),
        hard_limit_at=now + timedelta(seconds=window.hard))
    return {"operation_id": row.pk, "expires_at": row.expires_at, "hard_limit_at": row.hard_limit_at, "writes": writes,
            "max_writes": window.max_writes, "idle_seconds": window.idle, "hard_limit_seconds": window.hard}


@contextmanager
def _in_flight(person) -> Iterator[None]:
    """A place among the calls this process is waiting on, or `rate_limited`. Blocking on a provider
    holds a worker thread, so one person or one slow provider can't take them all."""
    with _flying_lock:
        if _flying[person] >= MAX_IN_FLIGHT_PER_PERSON or _flying.total() >= MAX_IN_FLIGHT:
            raise services.ConnectionError("rate_limited", "Too many calls are running at once; wait a moment and "
                                                           "try again.")
        _flying[person] += 1
    try:
        yield
    finally:
        with _flying_lock:
            _flying[person] -= 1
            if _flying[person] <= 0:
                del _flying[person]


def _flying_total() -> int:
    with _flying_lock:
        return _flying.total()


def _mark_used(conn: Connection) -> None:
    """What Settings shows as last used, at most once a minute per connection."""
    if cache.add(f"connections:last_used:{conn.pk}", 1, timeout=LAST_USED_EVERY_SECONDS):
        Connection.objects.filter(pk=conn.pk).update(last_used_at=timezone.now())


def _lease_writes(user, surface: declarations.Surface) -> list[dict]:
    """What this screen can really write now: what it declares, less `as: shared` lines that
    `_shared_connection` would stop, whether by a missing approval, a new line elsewhere in the entry
    or a switch turned off. When that leaves nothing, says why rather than leasing nothing."""
    declared = surface.write_lines()
    if not declared:
        raise services.ConnectionError("not_declared", "This screen didn't declare any changes it can make.")
    stopped: dict[tuple[str, str], services.ConnectionError | None] = {}
    out: list[dict] = []
    for line in declared:
        if line["as"] == "shared":
            key = (line["provider"], line["agent"])
            if key not in stopped:
                try:
                    _shared_connection(user, key[0], surface, key[1])
                    stopped[key] = None
                except services.ConnectionError as exc:
                    stopped[key] = exc
            if stopped[key] is not None:
                continue
        shown = {"provider": line["provider"], "method": line["method"], "path": line["path"]}
        if shown not in out:
            out.append(shown)
    if not out:
        raise next(exc for exc in stopped.values() if exc is not None)
    return out


def _require_session(request) -> None:
    """A person at a browser, and nobody else: no token (`is_machine`), and no site's token riding
    along with the cookie, which leaves the request looking signed in and takes off its CSRF check."""
    if is_machine(request) or getattr(request, "delegated_app", None) is not None:
        raise services.ConnectionError("session_required", "Only a person signed in to canopy-web can make this call; "
                                                           "a token can't.")


def _allowed(provider: str, payload) -> _Planned:
    if payload.as_ == "shared" and provider in calls.VIEWER_ONLY:
        raise services.ConnectionError("not_allowed", f"A screen can only use your own {_title(provider)} account.")
    try:
        matched = calls.match(provider, payload.method, payload.path)
        query = calls.check_query(payload.query, provider, matched.path)
        if payload.body is not None and matched.rule.method in ("GET", "DELETE"):
            raise calls.NotAllowed(f"A {matched.rule.method} call can't carry a body.")
        headers = _duplicates_header(provider, matched, getattr(payload, "allow_duplicates", False))
        if not calls.is_composite(matched):
            return _Planned(matched, query, payload.body, headers=headers)
        composite = calls.expand(provider, matched, query, payload.body)
    except calls.NotSupported as exc:
        raise services.ConnectionError("provider_not_supported", str(exc)) from None
    except calls.NotAllowed as exc:
        raise services.ConnectionError("not_allowed", str(exc)) from None
    kind = "write" if composite.writes else "read"
    return _Planned(replace(matched, rule=replace(matched.rule, kind=kind)), composite.query, composite.body,
                    composite)


def _duplicates_header(provider: str, matched: calls.Match, asked: bool) -> tuple[tuple[str, str], ...]:
    """`allow_duplicates` as the one header it stands for, or a refusal: only Salesforce, and only one
    record's create or update (`_DUPLICATES_ON`). The header is canopy's own constant; nothing the page
    sends becomes a header."""
    if not asked:
        return ()
    if provider != "salesforce" or (matched.rule.method, matched.rule.pattern) not in _DUPLICATES_ON:
        raise calls.NotAllowed("Saving past duplicate rules works only when creating or updating one Salesforce "
                               "record (POST or PATCH sobjects/<type>).")
    return (DUPLICATE_RULE_HEADER,)


def _check_declared(surface: declarations.Surface, provider: str, payload, plan: _Planned) -> None:
    """Every call, and every call inside a composite one, is one the screen declared."""
    for i, part in enumerate(plan.parts):
        if surface.allows(provider, payload.as_, payload.agent, part, part.rule.method):
            continue
        if plan.composite is None:
            raise services.ConnectionError("not_declared", f"This screen didn't declare that {_title(provider)} "
                                                           "call, so it can't make it.")
        what = "Call" if plan.composite.kind == "batch" else "Record"
        raise services.ConnectionError("not_declared", f"{what} {i + 1} is {part.rule.method} {part.path[:80]}, "
                                                       "which this screen didn't declare, so it can't make any of "
                                                       "them.")


def _viewer_connection(user, provider: str, surface: declarations.Surface) -> Connection:
    """The caller's own connection, in the surface's own workspace and no other."""
    title = _title(provider)
    try:
        return services.connection_for_person(user, provider, workspace=surface.workspace)
    except services.NotConnected:
        raise services.NotConnected(f"Your {title} isn't connected in this workspace. Connect {title} in Settings → "
                                    "Connections.") from None
    except services.ConnectionError as exc:
        if exc.code != "ambiguous":
            raise
    labels = sorted(c.account_label for c in services.person_connections(user, provider, workspace=surface.workspace))
    raise services.ConnectionError("ambiguous", f"You have more than one {title} account connected in this workspace "
                                                 f"({', '.join(labels)}). Disconnect all but one in Settings → "
                                                 "Connections.")


def _shared_connection(user, provider: str, surface: declarations.Surface, agent: str | None) -> Connection:
    """The agent's connection shared with this screen, its project's or app's, when its admin has
    approved all this screen now declares of it. The agent and the connection's app are both of the
    surface's own workspace, or the share is no share. The surface's gate has said who may call."""
    title = _title(provider)
    key = surface.share_key
    if key is None:
        raise services.ConnectionError("needs_approval", f"This screen isn't in a project, so it can't use {agent}'s "
                                                         f"{title} account. Put it in a project, and ask an admin of "
                                                         f"{agent} to approve that project.")
    shares = list(ConnectionSurfaceShare.objects
                  .filter(kind=key[0], ref=key[1], connection__provider=provider, connection__agent__slug=agent,
                          connection__agent__workspace_id=surface.workspace,
                          connection__app__workspace_id=surface.workspace)
                  .select_related("connection__app__workspace", "connection__agent__workspace").order_by("pk"))
    if not shares:
        raise services.ConnectionError("needs_approval", f"An admin of {agent} hasn't approved this screen to use "
                                                         f"{agent}'s {title} account yet.")
    live = [s for s in shares if s.connection.state == Connection.ACTIVE and not s.connection.expired]
    if not live:
        raise services.NotConnected(f"The {title} account {agent} shared with this screen is no longer connected. An "
                                    f"admin of {agent} can connect it again.")
    usable = [s for s in live if s.connection.server_use and not s.connection.limited]
    if not usable:
        raise services.ConnectionError("server_use_off", _no_key_sentence(provider) if not server_key.available() else
                                       f"canopy-web isn't allowed to use the {title} account {agent} shared with this "
                                       f"screen. An admin of {agent} can turn that on in {agent}'s accounts.")
    if len(usable) > 1:  # no account names: which accounts an agent holds is for its admins, on its accounts tab
        raise services.ConnectionError("ambiguous", f"{agent} has shared more than one {title} account with this "
                                                    f"screen. An admin of {agent} can stop all but one.")
    share = usable[0]
    reads, writes = declarations.shared_lines(surface.current_declared, provider, agent)
    if (declarations.not_covered(reads, share.approved_reads)
            or declarations.not_covered(writes, share.approved_writes)):
        raise services.ConnectionError("needs_approval", f"This screen now asks more of {agent}'s {title} account than "
                                                         f"was approved. An admin of {agent} can approve the changes.")
    return share.connection


def _no_key_sentence(provider: str) -> str:
    """With no key there is no switch to turn on anywhere (`api._switch_shown`), for anyone."""
    return f"This workspace hasn't turned on {_title(provider)} for screens yet."


def _said_to_this_caller(exc: services.ConnectionError, provider: str, as_: str,
                         agent: str | None) -> services.ConnectionError:
    """`server_tokens` says what is wrong with a connection, not who can put it right, because that
    depends on who is looking: on `as: viewer` the caller is its owner, on `as: shared` one of an
    agent's admins can. Anything else is already said to the person at the screen."""
    title = _title(provider)
    connect = f"Connect {title} in Settings → Connections." if as_ == "viewer" else (
        f"An admin of {agent} can connect it again.")
    if isinstance(exc, server_tokens.ServerUseOff):
        if exc.why == "no_key":
            sentence = _no_key_sentence(provider)
        elif exc.why == "not_sealed":
            sentence = f"What is stored for this connection isn't sealed so that canopy-web can open it. {connect}"
        elif as_ != "viewer":
            sentence = (f"canopy-web isn't allowed to use the {title} account {agent} shared with this screen. "
                        f"An admin of {agent} can turn that on in {agent}'s accounts.")
        elif exc.why == "limited":  # no switch on a lend with limits (`api._switch_shown`)
            sentence = (f"Your {title} account was lent with limits, so screens can't use it. Disconnect it and "
                        "connect it again in Settings → Connections.")
        else:
            sentence = (f"canopy-web isn't allowed to use your {title} account. You can turn this on in Settings → "
                        "Connections.")
        return services.ConnectionError(exc.code, sentence)
    what = getattr(exc, "what", "")
    if not what:
        return exc
    said = services.ConnectionError(exc.code, f"{what} {connect}")
    said.connect_again = True
    return said


def _check_operation(user, conn: Connection, surface: declarations.Surface, matched: calls.Match,
                     operation_id: str | None, writes: int = 1) -> None:
    """A write spends one place on this person's lease for this screen at this revision; a composite
    call one for each write inside it."""
    _spend_write(user, operation_id, surface, writes)


def _spend_write(user, operation_id: str | None, surface: declarations.Surface, writes: int = 1) -> None:
    """One conditional update, so two callers can't both take the last places, and it slides the lease
    in the same breath, never past its hard limit. All `writes` places are spent or none: a composite
    call that would go past the lease's limit is refused whole, before it is sent. A place is spent
    before the call and not given back if the call then fails: the count is an upper limit on what
    was sent."""
    pk = _operation_pk(operation_id)
    now = timezone.now()
    lease = ConnectionOperation.objects.none() if pk is None else ConnectionOperation.objects.filter(
        pk=pk, user=user, surface_kind=surface.kind, surface_ref=surface.full_ref, revision=surface.revision,
        expires_at__gt=now)
    window = _window(surface)
    slid = Value(now + timedelta(seconds=window.idle), output_field=DateTimeField())
    if lease.filter(writes_used__lte=window.max_writes - writes).update(
            writes_used=F("writes_used") + writes, expires_at=Least(F("hard_limit_at"), slid)):
        return
    if lease.exists():
        many = "changes" if writes == 1 else f"changes, and this call would make {writes}"
        raise services.ConnectionError("needs_operation", f"One click can make at most {window.max_writes} "
                                                          f"{many}; click again to make more.")
    raise services.ConnectionError("needs_operation", "Making a change from this screen needs a click on it first.")


def _operation_pk(operation_id: str | None) -> UUID | None:
    try:
        return UUID(operation_id) if operation_id else None
    except ValueError:
        return None


def _token(conn: Connection) -> server_tokens.Access:
    try:
        return server_tokens.access(conn)
    except server_key.Unavailable:
        raise services.ConnectionError("try_again", "canopy-web can't open this connection right now; try again in a "
                                                    "moment.") from None


def _exchange(conn: Connection, provider: str, matched: calls.Match, query: dict, body, sent: _Sent,
              extra: tuple[tuple[str, str], ...] = ()) -> dict:
    """Ask, and on a 401 once more: with whatever newer token is stored, or after a forced refresh if
    this minute's is unspent (`server_tokens.forget`). A 401 means the provider refused the call, so
    it did not land, whatever the method. Nothing else is ever asked twice."""
    deadline = _monotonic() + TOTAL_SECONDS
    got = _token(conn)
    status, raw = _ask(provider, matched, query, body, got, deadline, sent, extra)
    if status == 401:
        if server_tokens.forget(conn, got.digest):
            got = _token(conn)
            status, raw = _ask(provider, matched, query, body, got, deadline, sent, extra)
        if status == 401:
            what = f"{_title(provider)} ended this connection's session."
            ended = services.ConnectionError("session_ended", what)
            ended.what = what
            raise ended
    return _answer(status, raw, provider, matched, sent)


def _ask(provider: str, matched: calls.Match, query: dict, body, got: server_tokens.Access, deadline: float,
         sent: _Sent, extra: tuple[tuple[str, str], ...] = ()) -> tuple[int, bytes]:
    """One request: `(status, what came back, without the token)`."""
    try:
        url = calls.build_url(provider, got.instance_url, matched.path, query, method=matched.rule.method)
    except calls.NotAllowed as exc:
        raise services.ConnectionError("not_allowed", str(exc)) from None
    kwargs = {} if body is None else {"json": body}
    sent.sent, sent.status = True, None
    too_large, no_answer = False, False
    status, raw = 0, b""
    # Identity: a decoder can sit on bytes across many socket reads, and the deadline is checked per read.
    headers = {**dict(extra), "Authorization": f"Bearer {got.token}", "Accept": "application/json",
               "Accept-Encoding": "identity"}
    try:
        resp = requests.request(matched.rule.method, url, allow_redirects=False, stream=True,
                                timeout=(CONNECT_SECONDS, READ_SECONDS), headers=headers, **kwargs)
        try:
            status = sent.status = resp.status_code
            _note_headers(provider, resp, sent)
            raw, too_large, no_answer = _read(resp, deadline)
        finally:
            resp.close()
    except (requests.RequestException, urllib3.exceptions.HTTPError, OSError):
        no_answer = True
    if no_answer:
        sent.outcome = "no_answer"
        raise _no_answer(provider, matched)
    if too_large:
        sent.outcome = "too_large"
        raise _too_large(provider, matched)
    if 300 <= status < 400:
        sent.outcome = "redirected"
        raise services.ConnectionError("provider_unavailable", f"{_title(provider)} could not be reached; try again.")
    return status, _without(raw, got.token)


def _note_headers(provider: str, resp, sent: _Sent) -> None:
    """What the page may see of the provider's headers: Salesforce's own count of the org's API use,
    and how long a provider that is limiting calls asks to be left. Nothing else is passed on."""
    headers = getattr(resp, "headers", None) or {}
    limits = headers.get(LIMIT_INFO_HEADER) if provider == "salesforce" else None
    sent.limits = limits if isinstance(limits, str) and _LIMIT_INFO.fullmatch(limits) else None
    wait = headers.get("Retry-After")
    sent.retry_after = (min(int(wait), MAX_RETRY_AFTER)
                        if isinstance(wait, str) and wait.isascii() and wait.isdecimal() else None)


def _read(resp, deadline: float) -> tuple[bytes, bool, bool]:
    """`(what came, too large, ran out of time)`. `read1` returns after one socket read, where
    `iter_content` waits to fill its chunk, so a drip can't keep it from the deadline; and no wait
    for bytes outlasts the time left, so a stall can't either."""
    body = resp.raw
    raw = bytearray()
    while True:
        left = deadline - _monotonic()
        if left <= 0:
            return b"", False, True
        _limit_wait(body, min(READ_SECONDS, left))
        chunk = body.read1(_CHUNK_BYTES, decode_content=True)
        if not chunk:
            return bytes(raw), False, False
        raw += chunk
        if len(raw) > MAX_RESPONSE_BYTES:
            return b"", True, False


def _limit_wait(body, seconds: float) -> None:
    """Set how long the next read may wait. The connection gives up its socket to the response when
    the provider says it will close, so look in both places; without either, `READ_SECONDS` stands."""
    sock = (getattr(getattr(body, "connection", None), "sock", None)
            or getattr(getattr(getattr(getattr(body, "_fp", None), "fp", None), "raw", None), "_sock", None))
    if sock is not None:
        sock.settimeout(seconds)


def _too_large(provider: str, matched: calls.Match) -> services.ConnectionError:
    if matched.rule.kind == "write":  # it landed or may have, so this must not invite a repeat
        return services.ConnectionError("response_too_large", "The change may have gone through, but the answer was "
                                                              "too large to read.")
    return services.ConnectionError("response_too_large", f"{_title(provider)}'s answer is too large for a screen; "
                                                          "ask for less of it.")


def _unreadable(provider: str, matched: calls.Match) -> services.ConnectionError:
    if matched.rule.kind == "write":
        return services.ConnectionError("response_unreadable", "The change may have gone through, but the answer "
                                                               "could not be read. Check before trying again.")
    return services.ConnectionError("response_unreadable", f"{_title(provider)} sent an answer that can't be read "
                                                           "here.")


def _no_answer(provider: str, matched: calls.Match) -> services.ConnectionError:
    title = _title(provider)
    if matched.rule.kind == "write":  # it may have landed, so this is never tried again
        return services.ConnectionError("provider_unavailable", f"{title} didn't answer. Check whether the change was "
                                                                "made before trying again.")
    return services.ConnectionError("provider_unavailable", f"{title} could not be reached; try again.")


def _without(raw: bytes, token: str) -> bytes:
    for spelled in (token, quote(token, safe=""), quote_plus(token)):
        raw = raw.replace(spelled.encode(), _REDACTED)
    return raw


def _answer(status: int, raw: bytes, provider: str, matched: calls.Match, sent: _Sent) -> dict:
    """What goes back, with Salesforce's `limits` when it sent them. JSON orjson can't write (a number
    over 64 bits, nesting too deep) is refused here, where a sentence can still be said: the renderer's
    slow fallback is for stored data, not a provider's answer. A provider limiting calls is refused as
    `provider_rate_limited` (`_limited`)."""
    extra = {"limits": sent.limits} if sent.limits else {}
    if not raw:
        _limited(status, None, provider, sent)
        return {"status": status, "body": None, **extra}
    try:
        out = {"status": status, "body": json.loads(raw), **extra}
        orjson_bytes(out)
    except (RecursionError, orjson.JSONEncodeError):
        sent.outcome = "unreadable"
        raise _unreadable(provider, matched) from None
    except ValueError:
        _limited(status, None, provider, sent)
        return {"status": status, "body": None, "text": raw.decode("utf-8", "replace")[:MAX_TEXT_CHARS], **extra}
    _limited(status, out["body"], provider, sent)
    sent.answer = out["body"]
    return out


def _limited(status: int, body, provider: str, sent: _Sent) -> None:
    """`provider_rate_limited` when Salesforce says it is limiting calls or too busy to take one: a
    429 or 503, or its `REQUEST_LIMIT_EXCEEDED` (the org's daily or concurrent API limit, a 403). It
    did not do what was asked. `retry_after` is the provider's own wait when it gave one. A
    composite call's part refused this way is in the answer, not here: the rest of it ran."""
    if provider != "salesforce":
        return
    exceeded = isinstance(body, list) and any(isinstance(e, dict) and e.get("errorCode") == "REQUEST_LIMIT_EXCEEDED"
                                              for e in body)
    if status not in _LIMITED_STATUSES and not exceeded:
        return
    sent.outcome = "rate_limited"
    limited = services.ConnectionError(
        "provider_rate_limited", "Salesforce is limiting calls from this org right now"
                                 + (" (its API limit is used up)" if exceeded else "") + "; try again later.")
    limited.members = {k: v for k, v in (("retry_after", sent.retry_after), ("limits", sent.limits)) if v}
    raise limited


def _audit(conn: Connection, user, surface: declarations.Surface, plan: _Planned, operation_id: str | None,
           as_: str, sent: _Sent) -> None:
    """A write as an Event in the connection's workspace, a person's connection too: `Subject.of` has
    no workspace for one, and who changed what from which screen is the workspace's history. `by` is
    who was looking and `connection` whose account it was, which differ on a shared one.

    A composite call's writes are an Event each, the same Event each would be if made alone (its
    method and path, and its own status where Salesforce gave one), plus where it sat in the call: a
    workspace's history reads the same however a page grouped its changes. Its reads are one log
    line for the call, saying how many it held."""
    _audit_plan(replace(services.Subject.of(conn), workspace=conn.app.workspace), conn.provider, user, surface,
                plan, operation_id, as_, sent)


def _audit_plan(subject: services.Subject, provider: str, user, surface: declarations.Surface, plan: _Planned,
                operation_id: str | None, as_: str, sent: _Sent) -> None:
    """`_audit` for whatever account `subject` names: a stored connection, or a grant for screens."""
    if plan.composite is None:
        extra = {"allow_duplicates": True} if plan.headers else {}
        _audit_subject(subject, provider, user, surface, plan.matched, operation_id, as_, sent, **extra)
        return
    total = len(plan.parts)
    results = _part_results(plan.composite, sent)
    for i, part in enumerate(plan.parts):
        if part.rule.kind != "write":
            continue
        own = dict(results[i]) if results else {}
        each = replace(sent, status=own.pop("status", sent.status))
        _audit_subject(subject, provider, user, surface, part, operation_id, as_, each,
                       composite=plan.composite.kind, part=i + 1, parts=total, **own)
    if plan.composite.writes < total:
        _audit_subject(subject, provider, user, surface, replace(plan.matched, rule=replace(
            plan.matched.rule, kind="read")), operation_id, as_, sent, composite=plan.composite.kind,
            parts=total, reads=total - plan.composite.writes)


def _part_results(composite: calls.Composite, sent: _Sent) -> list[dict] | None:
    """What Salesforce's answer says of each part, when it says it of every one: a batch call's own
    `status` (`results[i].statusCode`), a collection record's `ok` (its `success`). None otherwise:
    then each part's Event carries the call's status alone."""
    body, n = sent.answer, len(composite.parts)
    if composite.kind == "batch":
        results = body.get("results") if isinstance(body, dict) else None
        if not (isinstance(results, list) and len(results) == n):
            return None
        return [{"status": r["statusCode"]} if isinstance(r, dict) and isinstance(r.get("statusCode"), int) else {}
                for r in results]
    if not (isinstance(body, list) and len(body) == n):
        return None
    return [{"ok": r["success"]} if isinstance(r, dict) and isinstance(r.get("success"), bool) else {} for r in body]


def _audit_subject(subject: services.Subject, provider: str, user, surface: declarations.Surface,
                   matched: calls.Match, operation_id: str | None, as_: str, sent: _Sent, **composite) -> None:
    kind = "connection_call" if matched.rule.kind == "write" else "connection_read"
    method, path = matched.rule.method, matched.path
    services.record(subject, kind, by=user, surface=f"{surface.kind}:{surface.ref}", revision=surface.revision,
                    operation_id=operation_id, method=method, path=path, status=sent.status, outcome=sent.outcome,
                    **{"as": as_}, **composite,
                    summary=f"{method} {path} on {provider} from {surface.kind} {surface.ref}: "
                            f"{sent.status or sent.outcome}")

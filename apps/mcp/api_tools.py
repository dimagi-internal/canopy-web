"""The REST API, served as MCP tools — one tool per route, generated.

The MCP surface does not re-implement anything. Every tool here is a route of
the single `NinjaAPI` (`apps/api/api.py`): its name is the route's operationId,
its parameters are the route's path/query/body schema, its description is the
route's docstring, and calling it is an HTTP request to that route. So anything
the web app can do — the web app calls the same REST API — an MCP client can do,
through the same middleware, tenancy, ACL, validation and errors, and a new
route is on MCP the moment it exists.

**In-process, and as the caller.** The request never leaves the process: the
httpx client's transport is Django's own ASGI handler, called directly (no
socket, no loopback URL to configure). Who is asking travels in the ASGI SCOPE
(`MCP_PRINCIPAL_SCOPE_KEY`), which `BearerTokenAuthMiddleware` resolves to
`request.user` — a key no network request can carry, because only this
transport builds the scope. A loopback over HTTP with one shared bearer
would run every tool as the same identity, which is why this transport exists.

**Exposure is the default.** A tool is exactly as powerful as the caller's
token already is against REST, so leaving a route out is never a security
decision — the list below is of routes whose CALLER is not a person (a runner,
a browser tab, an embedding host, an anonymous reader), where a tool would only
be noise. `tests/test_mcp_api_tools.py` fails when an entry names a route that
no longer exists, so the list cannot rot.

**Workspace.** Every generated tool takes an optional `workspace`: the call is
sent to `/api/w/{workspace}/…`, the canonical tenant URL, where
`WorkspaceResolveMiddleware` checks membership. A list or search pinned that
way covers the named workspace and the ones below it you belong to; a write
lands in exactly the named workspace. Omitted, the call goes to the flat route
exactly as a PAT caller's would (a list spans your workspaces when they sit in
one tenant tree, and is refused otherwise).
"""
from __future__ import annotations

import contextvars
import functools
import json
import logging
import re
import threading
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlsplit

import httpx2
from asgiref.sync import sync_to_async
from fastmcp.server.dependencies import get_access_token, get_http_headers
from fastmcp.server.providers.base import Provider
from fastmcp.server.providers.openapi import OpenAPIProvider
from fastmcp.server.providers.openapi.components import OpenAPITool
from fastmcp.server.providers.wrapped_provider import _WrappedProvider
from fastmcp.tools.base import ToolResult
from fastmcp.utilities.openapi.director import RequestDirector
from mcp.types import ToolAnnotations

from apps.common.request_context import mint_request_id

from . import list_answers
from .audit import credential_of, write_audit
from .rate_limit import BRAIN_RUN_BUCKET, RateLimitError, check_write_limit
from .refusals import Refusal, as_tool_error

logger = logging.getLogger(__name__)

#: The ASGI scope key carrying the MCP caller into Django. Read by
#: `apps.tokens.middleware.BearerTokenAuthMiddleware`.
MCP_PRINCIPAL_SCOPE_KEY = "canopy.mcp_principal"

WORKSPACE_ARG = "workspace"

# -- what is not a tool, and why -------------------------------------------

_RUNNER = "runner protocol: a runner calls this on its own tick, not a person"
_SEALED_FOR_A_MACHINE = "sealed credentials and an app secret for a machine, never a model's context"
_BROWSER = "a browser tab's own plumbing (page state, live viewer, push subscription)"
_HOST = "an embedding host's or a contact's surface — a different principal"
_ANON = "anonymous public read; nothing to do as a signed-in person"
_BRAIN = ("a person's own agreement to canopy learning: an agent or an MCP client with their token "
          "must never be able to give or withdraw it (apps/brain)")
_REPORTING = ("who manages whom decides who reads a person's learning outputs: a workspace owner's own act, "
              "never an agent's or an MCP client's (apps/brain)")
_BYTES = "returns raw bytes, which a tool result cannot carry"

#: Path prefixes whose every route belongs to another principal.
EXCLUDED_PREFIXES: dict[str, str] = {
    "/api/contact/": _HOST,
    "/api/embed/": _HOST,
    "/api/a2a/": "A2A discovery, served to other agents over A2A itself",
    "/api/share/": _ANON,
    "/api/product/": "a product's own API: its ProductKey only, never a person's or an agent's login",
}

#: operationId → why it is not a tool.
EXCLUDED: dict[str, str] = {
    "_auth_smoke": "internal smoke route",
    "get_agent_definition_archive": "a stored agent's revision as a gzip'd tar, for a runner or `canopy agent "
                                    "materialize`; a tool reads one file with get_agent_definition_file",
    "health": "health check",
    "mint_product_key": "returns a secret once, to go straight into the product's own secrets; a tool result "
                        "would put it in a model's transcript (REST with a session or PAT instead)",
    "request_connection_call": "a screen's call, on a person's session; a token is refused, and an agent "
                               "uses its own connection in its turn",
    "open_connection_operation": "a lease for a screen's write, on a person's session; a token is refused",
    "approve_surface_share": "an admin's approval that lets a screen's code act as an agent; a model that wrote "
                             "the screen must not be the one approving it",
    # HCP v1 Appendix B: the MCP tool set is the preference operations only;
    # grants, the audit log and export are the PERSON's, reached over REST and
    # the /people/me page. The full-HCPEntry POST is REST's; MCP adds through
    # hcp_addPreference.
    "hcp_configuration": "HCP discovery document, for HTTP clients",
    "hcp_createEntry": "REST form of add; MCP clients use hcp_addPreference (HCP 3.2.2)",
    "hcp_listAudit": "the person's audit log — never an agent's (HCP 4.3.3)",
    "hcp_listGrants": "grant management is the person's, not an MCP tool (HCP Appendix B)",
    "hcp_revokeGrant": "grant management is the person's, not an MCP tool (HCP Appendix B)",
    "hcp_export": "the person's own export — not accessible to agents (HCP 3.3.5)",
    **{op: "HCP v2 is the HTTP binding; MCP clients use the hcp_* tools, which are an adapter over the "
                                                 "same model (governance is the person's, HTTP only: HCP v2 1.6)" for op in (
        "hcp_v2_queryContext", "hcp_v2_getEntry", "hcp_v2_createEntry", "hcp_v2_reviseEntry",
        "hcp_v2_withdrawEntry", "hcp_v2_listGrants", "hcp_v2_revokeGrant", "hcp_v2_listAudit", "hcp_v2_export",
        "hcp_v2_disclosures",
        "hcp_v2_listRules", "hcp_v2_setRule", "hcp_v2_removeRule", "hcp_v2_listDirectives",
        "hcp_v2_setDirective", "hcp_v2_removeDirective")},
    "hcp_v2_confirmEntry": "HCP v2 governance is the person's, over HTTP only (HCP v2 1.6)",
    "hcp_v2_restrictPurposes": "HCP v2 governance is the person's, over HTTP only (HCP v2 1.6)",
    "hcp_listClients": "the HCP service's client registry — superusers, by hand, never an agent",
    "hcp_registerClient": "registering an app that may ask people for their context is never an "
                          "agent's act",
    "hcp_updateClient": "the HCP service's client registry — superusers, by hand, never an agent",
    "set_my_agent_memory": "the person's own agent-memory switch — an agent must never be able "
                           "to turn it, and an MCP client acting with the person's token is one",
    "get_my_session_memory": "the person's own per-session agent-memory choice — the person's, "
                             "read in their own chat UI, not an agent's",
    "set_my_session_memory": "the person's own per-session agent-memory choice — an agent must "
                             "never be able to turn it, and an MCP client with their token is one",
    "grant_my_session_agent": "the person's own grant to an agent (HCP 4.1.6) — an agent granting "
                              "itself access would be authorization inferred from its own request",
    "get_my_learning": _BRAIN, "set_my_learning": _BRAIN, "revoke_my_learning": _BRAIN,
    "exclude_my_session": _BRAIN, "include_my_session": _BRAIN, "get_my_session_learning": _BRAIN,
    "get_my_disclosure": _BRAIN, "list_my_removed_sessions": _BRAIN,
    "declare_my_session_project": _BRAIN, "undeclare_my_session_project": _BRAIN,
    "list_reporting": _REPORTING, "set_reporting": _REPORTING, "end_reporting": _REPORTING,
    "contact_token": _HOST,
    "public_stats": _ANON,
    "recipes_run_shared": _ANON,
    "submit_beta_request": _ANON,
    "google_callback": "OAuth redirect target; Google's browser redirect calls it",
    "create_token": "minting credentials from a credential; mint a PAT in the web app",
    "agent_aws_credentials": "returns AWS keys for a credential_process cache; a tool result "
                             "would put the keys in a model's context",
    # Runner protocol.
    "pair_runner": _RUNNER,
    "answer_computer_task": _RUNNER,
    "list_runner_local_apps": _RUNNER,
    "get_runner_local_app_package": _RUNNER,
    "start_runner_local_app": _RUNNER,
    "beat_runner_local_app": _RUNNER,
    "finish_runner_local_app": _RUNNER,
    "call_canopy_for_local_app": _RUNNER,
    "get_runner_credential": _RUNNER,
    "resolve_runner_credential": _RUNNER,
    "put_runner_vault_values": _RUNNER,
    "turn_github_token": _RUNNER,
    "turn_temporary_token": _RUNNER,
    "turn_attachment_content": _RUNNER,
    "runner_github_readiness": _RUNNER,
    "runner_agents": _RUNNER,
    "runner_deleted_agents": _RUNNER,
    "put_fleet_vouch": _RUNNER,
    "claim_runner_mint": _RUNNER,
    "take_model_call": _RUNNER,
    "post_model_call_part": _RUNNER,
    "post_runner_mint_url": _RUNNER,
    "post_runner_mint_entry": _RUNNER,
    "post_runner_mint_result": _RUNNER,
    "runner_heartbeat": _RUNNER,
    "post_runner_errors": _RUNNER,
    "claim_turn": _RUNNER,
    "claim_rider": _RUNNER,
    "post_machine_samples": _RUNNER,
    "resolve_session": _RUNNER,
    "record_session": _RUNNER,
    "report_sessions": _RUNNER,
    "list_streams": _RUNNER,
    "post_session_stream": _RUNNER,
    "list_backfills": _RUNNER,
    "list_closes": _RUNNER,
    "post_close_results": _RUNNER,
    "list_menu_answers": _RUNNER,
    "post_menu_answer_result": _RUNNER,
    "list_session_interrupts": _RUNNER,
    "post_session_interrupt_result": _RUNNER,
    "claim_admission_notices": _RUNNER,
    "report_admission_notice": _RUNNER,
    "post_session_backfill": _RUNNER,
    "append_turn_events": _RUNNER,
    "append_turn_transcript": _RUNNER,
    "start_turn": _RUNNER,
    "finish_turn": _RUNNER,
    "sync_schedules": _RUNNER,
    "fire_schedule_route": _RUNNER,
    "report_drill": _RUNNER,
    "resolve_agent_credentials": _RUNNER,
    "post_bootstrap_report": _RUNNER,
    "runner_mailboxes": _RUNNER,
    "report_watch": _RUNNER,
    "gmail_push": "Google Pub/Sub push webhook",
    "list_for_key": "read with a chat's session key, from inside that session",
    "value_for_key": "read with a chat's session key, from inside that session",
    # Browser plumbing.
    "attach_session": _BROWSER,
    "detach_session": _BROWSER,
    "canopy_sessions_declare_page_state": _BROWSER,
    "canopy_sessions_declare_page_actions": _BROWSER,
    "canopy_sessions_resolve_page_action": _BROWSER,
    "declare_run_input": _BROWSER,
    "vapid_public_key": _BROWSER,
    "subscribe": _BROWSER,
    "record_page_views": _BROWSER,
    "unsubscribe": _BROWSER,
    "attachment_content": _BYTES,
    # MCP Apps: a rendered View's plumbing. NOT noise here —
    # a security line: as tools, the agent could call app-only tools as its own
    # user, exactly what `visibility: ["app"]` forbids. The routes also refuse a PAT.
    "app_view_resource": _BROWSER,
    "app_view_call": _BROWSER,
    "app_view_read": _BROWSER,
    "app_view_context": _BROWSER,
    "app_view_message": _BROWSER,
    "app_view_subscribe": _BROWSER,
    "app_view_unsubscribe": _BROWSER,
    # A host site telling canopy its resources changed: signed by the site's own
    # key, a host's route, never a person's or an agent's.
    "resources_updated": _HOST,
    # The same for the rest of the site's calls, and two cloud services' webhooks. The
    # signature IS the credential, so as a tool each could only be refused, and that refusal
    # reads as the agent's own login failing: a turn that called get_site_agents would get
    # 401 no_assertion, and credential_guard would abort it.
    "get_site_agents": _HOST,
    "create_site_sign_off": _HOST,
    "get_site_sign_off": _HOST,
    "attest_runner": _HOST,
    "ses_inbound": "Amazon SNS push webhook",
    "ses_events": "Amazon SNS push webhook",
    # A box proving its own key or instance role: refused for any tool call, the same false
    # abort as above. Left over from investigation 29, and removed before one happened.
    "create_runner_session": _RUNNER,
    "create_runner_pairing": _RUNNER,
    "claim_runner_pairing": _RUNNER,
    "pair_runner_by_role": _RUNNER,
    "box_egress": _RUNNER,
    # A turn's connections (apps/connections): the runner's own question.
    "turn_connections": _RUNNER,
    # A connection's material, lease and write-back (routes 7-12): sealed credentials
    # and an app secret for a machine, never a model's context. The person's routes
    # refuse an MCP call too (`_plain_pat`); the runner's take only a box's token.
    "my_connection_material": _SEALED_FOR_A_MACHINE,
    # Sharing happens in the owner's browser, which opens the envelope and signs with their
    # vault key. No tool could do either, and the read is sealed envelopes for that browser.
    "get_share_state": "what the owner's browser opens and signs with their vault key, which no tool holds",
    "share_connection": "signed and sealed in the owner's browser with their vault key, which no tool holds",
    "take_my_refresh_lease": _SEALED_FOR_A_MACHINE,
    "release_my_refresh_lease": _SEALED_FOR_A_MACHINE,
    "write_back_my_connection": _SEALED_FOR_A_MACHINE,
    "my_connection_reconnect_required": _SEALED_FOR_A_MACHINE,
    "turn_connection_material": _SEALED_FOR_A_MACHINE,
    "take_refresh_lease": _SEALED_FOR_A_MACHINE,
    "release_refresh_lease": _SEALED_FOR_A_MACHINE,
    "write_back_connection": _SEALED_FOR_A_MACHINE,
    "connection_reconnect_required": _SEALED_FOR_A_MACHINE,
    "get_connection_keeper_work": _SEALED_FOR_A_MACHINE,
    "put_connection_reseal": _SEALED_FOR_A_MACHINE,
    "post_connection_revoked": _SEALED_FOR_A_MACHINE,
    # A workspace's OAuth client for connections: the body carries the client
    # secret, which a tool call would put in a model's context; removing it
    # disconnects a whole workspace. Reading it (never the secret) stays a tool.
    "configure_connection_app": "carries an OAuth client secret — set it in the web app, never through a model",
    "remove_connection_app": "disconnects every person's and agent's connection made with the workspace's "
                             "app, and an MCP call skips the passkey step-up — remove it in Settings",
    # A login as a turn's agent: only the box's own runner token is accepted (a
    # person's token, and so any MCP call, is refused), so as a tool it could only fail.
    "turn_agent_token": _RUNNER,
    # AWS keys for an approved app job: only the box's own runner token is accepted.
    "turn_app_job": _RUNNER,
    # A running app job's own way to its record: only that job's signed token is accepted.
    "get_app_job_record": _RUNNER,
    "act_app_job_record": _RUNNER,
    # A plain job's limited login, and the routes only that login opens (harness/job_access.py).
    "turn_job_login": _RUNNER,
    "job_run_now": _RUNNER,
    "job_mail_threads": _RUNNER,
    "job_mail_thread": _RUNNER,
    # Needs the machine's signature on the request itself, which a tool call cannot carry,
    # and answers with a login.
    "post_pack_check": "a runner's own word that a session's files can be moved: only its code can look",
    "create_machine_login": "needs a device proof signed for this URL and returns a login; the canopy CLI calls it",
}

def excluded_reason(path: str, method: str, operation: dict) -> str | None:
    """Why this operation is not a tool, or None when it is one."""
    op_id = operation.get("operationId", "")
    if op_id in EXCLUDED:
        return EXCLUDED[op_id]
    for prefix, reason in EXCLUDED_PREFIXES.items():
        if path.startswith(prefix):
            return reason
    content = (operation.get("requestBody") or {}).get("content") or {}
    if content and "application/json" not in content:
        return "file upload (multipart); a tool call carries JSON"
    return None


def tool_spec(schema: dict) -> dict:
    """The OpenAPI document restricted to the operations that become tools."""
    paths: dict[str, dict] = {}
    for path, item in schema.get("paths", {}).items():
        kept = {
            method: op for method, op in item.items()
            if isinstance(op, dict) and excluded_reason(path, method, op) is None
        }
        if kept:
            paths[path] = kept
    return {**schema, "paths": paths}


# -- the same line, drawn for REST -----------------------------------------

#: The canonical tenant prefix (`/api/w/{ws}/…`), which `WorkspaceResolveMiddleware`
#: strips only AFTER the bearer middleware has asked `is_tool_route`.
_TENANT_PATH = re.compile(r"^/api/w/[^/]+(?P<rest>/.*)$")
_PATH_PARAM = re.compile(r"\{[^}]+\}")

@functools.cache
def _tool_routes() -> tuple[tuple[str, re.Pattern], ...]:
    """Every operation `tool_spec` keeps, as (METHOD, path pattern). Built once,
    from the schema `build_provider` builds the tool list from."""
    routes = []
    for path, item in tool_spec(api_schema())["paths"].items():
        pattern = re.compile(
            "^" + "[^/]+".join(re.escape(part) for part in _PATH_PARAM.split(path)) + "$")
        routes.extend((method.upper(), pattern) for method in item)
    return tuple(routes)


@functools.cache
def _tool_operations() -> tuple[tuple[str, re.Pattern, str], ...]:
    """(METHOD, path pattern, operationId) for every operation `tool_spec` keeps."""
    out = []
    for path, item in tool_spec(api_schema())["paths"].items():
        pattern = re.compile(
            "^" + "[^/]+".join(re.escape(part) for part in _PATH_PARAM.split(path)) + "$")
        out.extend((method.upper(), pattern, op.get("operationId", "")) for method, op in item.items())
    return tuple(out)


def tool_operation(method: str, path: str) -> str | None:
    """The operationId (the tool's name) `method path` reaches, or None when it is not
    a tool route — for the call-log row of a REST request an act-as token made."""
    tenant = _TENANT_PATH.match(path)
    flat = "/api" + tenant.group("rest") if tenant else path
    method = method.upper()
    return next((op for m, pattern, op in _tool_operations() if m == method and pattern.match(flat)), None)


@functools.cache
def _tool_reads() -> tuple[tuple[re.Pattern, tuple[str, ...], frozenset[str], str], ...]:
    """(path pattern, path argument names, query argument names, operationId) for every GET tool."""
    out = []
    for path, item in tool_spec(api_schema())["paths"].items():
        op = item.get("get")
        if op is None:
            continue
        pattern = re.compile("^" + "([^/]+)".join(re.escape(part) for part in _PATH_PARAM.split(path)) + "$")
        query = frozenset(p["name"] for p in [*item.get("parameters", ()), *op.get("parameters", ())]
                          if p.get("in") == "query")
        names = tuple(m.group(0).strip("{}") for m in _PATH_PARAM.finditer(path))
        out.append((pattern, names, query, op.get("operationId", "")))
    return tuple(out)


def tool_call_for(address: str) -> dict | None:
    """The tool call that reads what a GET of `address` (`/api/…?…`) read: `{tool, args}`, or None when no
    tool does. Only arguments the operation declares are kept, so a share token in the address never is."""
    parts = urlsplit(address)
    tenant = _TENANT_PATH.match(parts.path)
    flat = "/api" + tenant.group("rest") if tenant else parts.path
    for pattern, names, query, tool in _tool_reads():
        if m := pattern.match(flat):
            args = dict(zip(names, (unquote(v) for v in m.groups()), strict=True))
            for name, values in parse_qs(parts.query).items():
                if name in query:
                    args[name] = values if len(values) > 1 else values[0]
            if tenant:
                args["workspace"] = unquote(parts.path.split("/")[3])
            return {"tool": tool, "args": args}
    return None


@functools.cache
def _tool_methods() -> dict[str, str]:
    return {name: method for method, _, name in _tool_operations()}


#: Tools that only read, though their method is POST (they take a body) or they are not REST routes.
_READS = frozenset({"kb_objects_have", "kb_objects_links", "check_scaffold_repo", "preview_cron",
                    "preview_my_memory_search", "app_query", "app_tasks_query", "current_page", "site_read",
                    "site_tools", "who_is_asking"})


def changes_something(tool: str) -> bool:
    """Whether a call to `tool` can change something, by the method it is served with. A name served no more is judged
    by its first word."""
    if tool in _READS:
        return False
    method = _tool_methods().get(tool)
    return method != "GET" if method else not tool.startswith(("get_", "list_", "read_", "search_"))


def is_tool_route(method: str, path: str) -> bool:
    """Whether `method path` is a REST operation this server serves as a tool.

    A conversation's caller token reaches REST through exactly these
    (`BearerTokenAuthMiddleware`), so the two routes cannot
    drift: what is left out above — minting a PAT, the person's own memory
    switches and grants, the runner protocol — is as unreachable for that
    session over REST as it is over MCP. A path that is not an API operation at
    all matches nothing, so the answer fails closed."""
    tenant = _TENANT_PATH.match(path)
    flat = "/api" + tenant.group("rest") if tenant else path
    method = method.upper()
    return any(m == method and pattern.match(flat) for m, pattern in _tool_routes())


# -- the in-process transport ---------------------------------------------

#: The caller + workspace of the tool call in flight, read by `_django_app`.
#: Same task as the tool's `run`, so the value is exactly this call's.
_current_call: contextvars.ContextVar[dict | None] = contextvars.ContextVar(
    "canopy_mcp_current_call", default=None,
)

_django_handler = None


async def _django_app(scope, receive, send):
    """Django's ASGI handler, with the tool call's caller in the scope."""
    global _django_handler
    if _django_handler is None:
        from django.core.asgi import get_asgi_application

        _django_handler = get_asgi_application()
    call = _current_call.get()
    if scope["type"] == "http" and call is not None:
        refused = _smuggled(scope, call.get("file_path"))
        if refused:
            await _refuse(send, refused)
            return
        scope = dict(scope)
        scope[MCP_PRINCIPAL_SCOPE_KEY] = call["principal"]
        ws = call.get("workspace")
        if ws and not valid_workspace(ws):
            await _refuse(send, f"not a workspace slug: {ws!r}")
            return
        if ws and scope["path"].startswith("/api/"):
            path = f"/api/w/{ws}/{scope['path'][len('/api/'):]}"
            scope["path"] = path
            scope["raw_path"] = path.encode()
        forwarded = call.get("headers") or {}
        if forwarded:
            # The MCP CLIENT's own user agent, client name, request id and parent
            # headers, so the turn this call creates records the program and the
            # session behind it rather than httpx's in-process defaults.
            names = {k.encode() for k in forwarded}
            scope["headers"] = [(k, v) for k, v in scope.get("headers", [])
                                if k.lower() not in names]
            scope["headers"] += [(k.encode(), v.encode("latin-1", "replace"))
                                 for k, v in forwarded.items()]
        if call.get("json_body"):
            scope, receive = await _ensure_json_body(scope, receive)
        send = _noting(send, call["beside"])
    await _django_handler(scope, receive, send)


#: What a route says beside its body, in a header, that a tool's caller must see too: a list that was cut, and
#: where its next page starts (`apps/workspace_apps/paging.py`). Header to the key it gets in the answer.
BESIDE = {b"x-canopy-more": ("more", lambda v: v == "true"), b"x-canopy-next": ("next", str),
          b"x-canopy-count": ("count", int)}


def _noting(send, beside: dict):
    """`send`, keeping the `BESIDE` headers of the answer in `beside`."""
    async def noting(event):
        if event["type"] == "http.response.start":
            for name, value in event.get("headers", []):
                if (known := BESIDE.get(name.lower())) is not None:
                    beside[known[0]] = known[1](value.decode("latin-1"))
        await send(event)

    return noting


#: Encoded separators that must never arrive inside a path parameter.
_SMUGGLED = (b"%2f", b"%3f", b"%23", b"%5c")

_WORKSPACE_SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")


def valid_workspace(value) -> bool:
    """The workspace slug charset (`apps.workspaces.models.SLUG_PATTERN`)."""
    return isinstance(value, str) and _WORKSPACE_SLUG.fullmatch(value) is not None


#: The tools whose route ends in a file path (`{path:path}`), and that argument. Its value may hold
#: '/', and nothing else a path argument may not: the route takes everything after its prefix, so
#: no value of it can reach another one. `test_file_path_args_are_the_routes_that_take_one` keeps
#: this in step with the routes.
FILE_PATH_ARGS = {"get_agent_definition_file": "path"}


#: How many layers of percent-encoding a path argument may have; one with more is refused.
_MAX_DECODINGS = 5


def bad_path_arg(value) -> bool:
    """A path parameter that would change WHICH route the call reaches.

    A separator or dot part is looked for under percent-encoding too, as FastMCP does: what it
    refuses first is logged as canopy's own failure (`apps/mcp/refusals.py`), and this is the
    caller's mistake."""
    text = str(value)
    if any(c in text for c in "?#"):
        return True
    for _ in range(_MAX_DECODINGS):
        if any(c in text for c in "/\\") or text in (".", ".."):
            return True
        decoded = unquote(text)
        if decoded == text:
            return False
        text = decoded
    return True


def bad_file_path_arg(value) -> bool:
    """A file path that is not a plain relative one: every part of it must pass on its own, so
    `..` (which would climb out of the route), an empty part, '?', '#' and '\\' are refused."""
    return any(not part or bad_path_arg(part) for part in str(value).split("/"))


def _smuggled(scope, file_path: str | None = None) -> str | None:
    """Why this in-process request names a different route than its tool, or None.

    FastMCP percent-encodes a path parameter, but the ASGI transport hands
    Django the DECODED path, so `turn_id="<id>/transcript"` would reach
    `/turns/<id>/transcript` from a tool named for `/turns/<id>` — past the
    tool-name confinement of a confined or delegated caller
    (`TurnScopeMiddleware`, `DelegatedScopeMiddleware`). Only a route that ends
    in a file path takes a separator (`FILE_PATH_ARGS`); `file_path` is that
    argument's value, and only the end of the path that spells it is let through."""
    raw = (scope.get("raw_path") or b"").lower()
    if file_path and not bad_file_path_arg(file_path):
        # FastMCP writes '.' as %2E too.
        raw = raw.replace(b"%2e", b".").removesuffix(quote(file_path, safe="").lower().encode())
    if any(s in raw for s in _SMUGGLED):
        return "a path argument may not contain '/', '?', '#' or '\\'"
    path = scope.get("path") or ""
    if "?" in path or "#" in path:
        return "a path argument may not contain '?' or '#'"
    return None


async def _refuse(send, detail: str) -> None:
    body = json.dumps({"type": "about:blank", "title": "Bad tool argument",
                       "status": 400, "detail": detail}).encode()
    await send({"type": "http.response.start", "status": 400,
                "headers": [(b"content-type", b"application/problem+json"),
                            (b"content-length", str(len(body)).encode())]})
    await send({"type": "http.response.body", "body": body})


async def _ensure_json_body(scope, receive):
    """A route with a JSON body whose fields are all optional (`clear_shareouts`)
    still needs a body: called with no arguments, the request carries none, and
    Ninja answers 422 "payload: Field required". Send `{}` — what the web app
    sends for the same "no filters" call."""
    # Drain the request body (an empty one can arrive as several empty chunks).
    messages, body = [], b""
    while True:
        message = await receive()
        messages.append(message)
        if message.get("type") != "http.request":
            break
        body += message.get("body", b"")
        if not message.get("more_body"):
            break
    if body or messages[-1].get("type") != "http.request":
        async def replay():
            return messages.pop(0) if messages else await receive()

        return scope, replay
    headers = [(k, v) for k, v in scope.get("headers", [])
               if k.lower() not in (b"content-type", b"content-length")]
    headers += [(b"content-type", b"application/json"), (b"content-length", b"2")]
    sent = [{"type": "http.request", "body": b"{}", "more_body": False}]

    async def with_body():
        return sent.pop() if sent else await receive()

    return {**scope, "headers": headers}, with_body


def _internal_host() -> str:
    """A host Django accepts (`ALLOWED_HOSTS`) — the request never touches it."""
    from django.conf import settings

    for host in getattr(settings, "ALLOWED_HOSTS", []) or []:
        host = host.lstrip(".")
        if host and host != "*" and "*" not in host:
            return host
    return "localhost"


def _client() -> httpx2.AsyncClient:
    # https so a deployment with SECURE_SSL_REDIRECT does not answer 301.
    return httpx2.AsyncClient(
        transport=httpx2.ASGITransport(app=_django_app),
        base_url=f"https://{_internal_host()}",
        timeout=120.0,
    )


# -- the tool --------------------------------------------------------------

#: Headers of the MCP client's HTTP request carried into the in-process call:
#: provenance (apps/common/request_context.py) and the acting cap the client put
#: itself in (`x-canopy-acts-as`, `x-canopy-turn-id` — apps/workspaces/role_cap.py,
#: which only ever lowers) — never a credential.
FORWARDED_HEADERS = (
    "user-agent", "x-canopy-client", "x-request-id", "x-forwarded-for",
    "x-canopy-parent-turn", "x-canopy-parent-session", "x-canopy-parent-task",
    "x-canopy-parent-host", "x-canopy-claude-session",
    "x-canopy-acts-as", "x-canopy-turn-id",
    # Why a client used an agent's stored login (`apps/tokens/stored_login.py`); a code.
    "x-canopy-login-fallback",
)


def _principal() -> dict:
    """The caller, from the MCP access token — or a Refusal saying why not.

    Carries the CREDENTIAL too (type, token id, label; a caller token's turn), so
    a turn created through MCP names the token behind it exactly as a REST call
    does (`BearerTokenAuthMiddleware._authenticate_mcp_call` reads it)."""
    token = get_access_token()
    claims = (token.claims or {}) if token is not None else {}
    user_id = claims.get("user_id")
    if user_id is None:
        raise Refusal("This tool acts as a canopy user; sign in with a personal access token.")
    method = claims.get("auth_method") or "pat"
    credential = credential_of(claims)
    if claims.get("act_as_grant"):
        # An act-as-you token: the person, and the agent acting as them under this grant
        # — re-checked by the in-process request (`_act_as_mcp_refusal`) and logged.
        credential["act_as_grant"] = str(claims["act_as_grant"])
        credential["acting_agent"] = str(claims.get("acting_agent") or "")
    return {"user_id": int(user_id), "auth_method": method, "credential": credential}


#: Tools whose writes are a machine run's own, budgeted per run turn rather than against the person it answers to.
BRAIN_RUN_TOOLS = frozenset({"brain_emit", "brain_link_fix", "brain_mark_prediction", "brain_places", "brain_report"})


def _write_bucket(tool: str, principal: dict) -> str:
    """Which write budget a call spends: a brain run's emits spend that run turn's own (`rate_limit.BRAIN_RUN`),
    never the canopy admin the run is accountable to; everything else the user's."""
    if tool not in BRAIN_RUN_TOOLS:
        return ""
    cred = principal.get("credential") or {}
    turn_id = cred.get("turn_id")
    if not turn_id and cred.get("id"):
        # A full-profile run turn reaches canopy with the per-turn agent login: its turn is the token's own.
        from apps.harness.models import TurnAgentToken  # noqa: PLC0415 — only a brain run's emit pays for it

        turn_id = TurnAgentToken.objects.filter(token_id=cred["id"]).values_list("turn_id", flat=True).first()
    return f"{BRAIN_RUN_BUCKET}{turn_id}" if turn_id else ""


def acting(principal: dict) -> dict:
    """The audit row's "<agent> as <person>" fields for a call (empty for anything but
    an act-as-you token)."""
    cred = principal.get("credential") or {}
    if not cred.get("act_as_grant"):
        return {}
    return {"acting_agent": cred.get("acting_agent") or "", "act_as_grant": cred["act_as_grant"]}


def _forwarded_headers() -> dict[str, str]:
    try:
        headers = get_http_headers(include_all=True)
    except Exception:  # noqa: BLE001 — provenance never fails a tool call
        return {}
    return {k.lower(): v for k, v in headers.items() if k.lower() in FORWARDED_HEADERS and v}


class CanopyAPITool(OpenAPITool):
    """An OpenAPI tool that runs as the MCP caller, audited and rate-limited
    like every canopy MCP write."""

    adds_workspace: bool = False

    async def run(self, arguments: dict[str, Any]):
        args = dict(arguments)
        workspace = args.pop(WORKSPACE_ARG, None) if self.adds_workspace else None
        # Refused before anything is sent: `..` is collapsed by URL
        # normalisation before the transport sees it, so `_smuggled` alone
        # could not catch it. `_django_app` checks the encoded path again.
        if workspace and not valid_workspace(workspace):
            raise Refusal(f"not a workspace slug: {workspace!r}")
        file_arg = FILE_PATH_ARGS.get(self.name)
        for key, value in args.items():
            if key == file_arg:
                if bad_file_path_arg(value):
                    raise Refusal(f"{key} must be a relative file path like 'skills/turn/SKILL.md': no '..', "
                                  "'.' or empty part, no '?', '#' or backslash")
            elif "{" + key + "}" in self._route.path and bad_path_arg(value):
                raise Refusal(f"{key} may not contain '/', '?', '#' or a backslash, "
                              "nor be '.' or '..'")
        principal = _principal()
        principal["mcp_tool"] = self.name
        # One id for the in-process request, its log lines and its audit row.
        headers = _forwarded_headers()
        headers["x-request-id"] = mint_request_id(headers.get("x-request-id", ""))
        logged = {**acting(principal), "request_id": headers["x-request-id"]}
        method = self._route.method.upper()
        # The path with its ids filled in, so the audit row names WHICH agent or
        # schedule a write touched; body values stay out (they can hold secrets).
        path = self._route.path
        for key, value in args.items():
            path = path.replace("{" + key + "}", str(value))
        summary = f"{method} {path} {sorted(k for k in args if '{' + k + '}' not in self._route.path)}"
        if workspace:
            summary = f"[{workspace}] {summary}"
        if method != "GET":
            try:
                bucket = await sync_to_async(_write_bucket, thread_sensitive=True)(self.name, principal)
                await sync_to_async(check_write_limit, thread_sensitive=True)(principal["user_id"], bucket=bucket)
            except RateLimitError as exc:
                await write_audit(user_id=principal["user_id"], tool=self.name, workspace=workspace,
                                  args_summary=summary, ok=False, error=str(exc), **logged)
                raise Refusal(str(exc)) from exc
        beside: dict[str, Any] = {}
        token = _current_call.set({
            "beside": beside, "principal": principal, "workspace": workspace,
            "json_body": self._route.request_body is not None,
            "headers": headers,
            "file_path": str(args[file_arg]) if file_arg in args else None,
        })
        try:
            result = await super().run(args)
        except Exception as exc:
            await write_audit(user_id=principal["user_id"], tool=self.name, workspace=workspace,
                              args_summary=summary, ok=False, error=str(exc), **logged)
            raise as_tool_error(exc) from exc
        finally:
            _current_call.reset(token)
        await write_audit(user_id=principal["user_id"], tool=self.name, workspace=workspace,
                          args_summary=summary, ok=True, **logged)
        if self.name == list_answers.RAW_TOOL and result.content:
            raw = list_answers.shorten_raw("".join(getattr(part, "text", "") for part in result.content))
            return result if raw is None else ToolResult(content=raw, meta=result.meta)
        if isinstance(result.structured_content, dict):
            short = None
            if self.name in list_answers.ONE_THING:
                short = list_answers.ONE_THING[self.name](result.structured_content)
            elif self.name == list_answers.SESSION_TOOL:
                short = list_answers.shorten_session(result.structured_content, args.get("view") or "")
            elif self.name == list_answers.APP_TOOL:
                short = list_answers.shorten_app(result.structured_content, args.get("code"))
            elif list_answers.is_list_tool(self.name, method):
                short = list_answers.shorten(result.structured_content, self.name)
            if short is not None:
                return ToolResult(structured_content=short, meta=result.meta)
            if beside:
                return ToolResult(structured_content={**result.structured_content, **beside}, meta=result.meta)
        return result


def _annotations(method: str) -> ToolAnnotations:
    method = method.upper()
    return ToolAnnotations(
        read_only_hint=method == "GET",
        destructive_hint=method == "DELETE",
        idempotent_hint=method in ("GET", "PUT", "DELETE"),
        open_world_hint=False,
    )


#: What the added `workspace` argument says. The read rule
#: (`apps.workspaces.services.read_scope`): a pinned list covers the pin and the
#: caller's workspaces below it; an unpinned one by a caller whose workspaces span
#: more than one tenant tree is refused.
WORKSPACE_ARG_DESCRIPTION = (
    "Workspace slug to act in. Naming a workspace covers it AND the workspaces "
    "below it that you belong to (e.g. `dimagi` also returns `connect`'s rows), "
    "so one call per organisation is enough; a write lands in exactly the named "
    "workspace. Omitting it works only when all your workspaces are in one tenant "
    "tree: a list or search then spans them. If they span more than one "
    "organisation, a list or search without `workspace` is refused (422) — name one."
)


class NullKeepingDirector(RequestDirector):
    """FastMCP's director, except an explicit `null` for a JSON body field is SENT.

    FastMCP skips every `None` argument (`_unflatten_arguments`: "Skip None
    values for optional parameters"), which is right for a path or query
    parameter but erases the one way a PATCH clears a field. So a tool call
    `patch_task(waiting_on_email=null)` reached the route with no
    `waiting_on_email` key at all, the route left the field alone, and the call
    answered 200 with the old value still set — while the same body sent to
    REST cleared it. A body field the caller passed as
    `null` is put back, so the route sees exactly what REST would."""

    def _unflatten_arguments(self, route, flat_args):
        path, query, header, cookie, body = super()._unflatten_arguments(route, flat_args)
        mapping = getattr(route, "parameter_map", None) or {}
        nulls = {
            mapping[name]["openapi_name"]: None
            for name, value in flat_args.items()
            if value is None and mapping.get(name, {}).get("location") == "body"
        }
        if nulls and (body is None or isinstance(body, dict)):
            body = {**(body or {}), **nulls}
        return path, query, header, cookie, body


class CanopyAPIProvider(OpenAPIProvider):
    """`OpenAPIProvider` over canopy's own schema, building `CanopyAPITool`s."""

    def _director_for(self, name: str) -> NullKeepingDirector:
        # Tools are built inside `OpenAPIProvider.__init__`, after it sets
        # `_spec` — so the directors are made here, on first use, not in ours.
        # FastMCP's own director refuses a slash in any path argument; only a tool
        # whose route takes a file path gets one that lets it through.
        slashes = name in FILE_PATH_ARGS
        directors = self.__dict__.setdefault("_canopy_directors", {})
        if slashes not in directors:
            directors[slashes] = NullKeepingDirector(self._spec, allow_path_slashes=slashes)
        return directors[slashes]

    def _create_openapi_tool(self, route, name, tags) -> None:
        super()._create_openapi_tool(route, name, tags)
        generic = self._tools.pop(name)
        params = dict(generic.parameters or {})
        props = dict(params.get("properties") or {})
        adds_workspace = WORKSPACE_ARG not in props
        if adds_workspace:
            props[WORKSPACE_ARG] = {
                "type": "string",
                "description": WORKSPACE_ARG_DESCRIPTION,
            }
            params["properties"] = props
        output_schema = generic.output_schema
        if output_schema and output_schema.get("x-fastmcp-wrap-result"):
            # A list (or scalar) response is wrapped as {"result": …}; a client
            # unwraps it and validates the inner value against
            # `properties.result`, which the permissive schema lacks — so it
            # read a list against "object" and logged a parse error per call.
            output_schema = {**output_schema, "properties": {"result": {}}}
        description = f"`{route.method.upper()} {route.path}`\n\n{generic.description or ''}".strip()
        tool = CanopyAPITool(
            client=self._client, route=route, director=self._director_for(generic.name),
            name=generic.name, description=description, parameters=params,
            output_schema=output_schema, tags=generic.tags,
            annotations=_annotations(route.method),
        )
        tool.adds_workspace = adds_workspace
        self._tools[tool.name] = tool


def api_schema() -> dict:
    """The API's OpenAPI document with paths as Django routes them (`/api/…`).

    Two corrections to what Ninja returns. Through JSON, exactly as
    `/api/openapi.json` serves it: Ninja keys responses by int status, which
    the OpenAPI parser rejects. And WITHOUT the deployment's script prefix:
    under `FORCE_SCRIPT_NAME=/canopy` (labs) Ninja writes every path as
    `/canopy/api/…`, and everything here — the exclusions, the `workspace`
    rewrite, the in-process request — speaks the unprefixed path Django's
    handler resolves. Left prefixed, on labs the `workspace` argument would be
    silently ignored and the excluded surfaces would become tools."""
    from django.urls import get_script_prefix

    from apps.api.api import api

    # Through JSON is already a copy, so the shared (read-only) document is enough.
    schema = json.loads(json.dumps(api.shared_openapi_schema(), default=str))
    prefix = get_script_prefix().rstrip("/")
    if prefix:
        schema["paths"] = {
            (path[len(prefix):] if path.startswith(prefix + "/") else path): item
            for path, item in schema.get("paths", {}).items()
        }
    return schema


def build_provider() -> CanopyAPIProvider:
    spec = tool_spec(api_schema())
    # Output schemas are not enforced: a route's response model already is, and
    # a mismatch between the two would fail a call the API answered correctly.
    return CanopyAPIProvider(openapi_spec=spec, client=_client(), validate_output=False)


class LazyAPIProvider(_WrappedProvider):
    """`build_provider()`'s provider, built the first time the server asks it for anything.

    Building it is the OpenAPI document plus ~1,000 tools: seconds. Importing
    `apps.mcp.server` no longer pays that (a test module, a management command, a
    worker that never lists tools); `config/asgi.py` still builds it before the
    process serves (`warm()`), so the first `tools/list` does not wait on it. What it
    serves is exactly what `build_provider()` returns — every call is delegated to it
    (`_WrappedProvider` with no transform) — and `tests/test_mcp_api_tools.py` holds
    the two equal.

    The three hooks below answer without building, because the built provider's
    answers are the base `Provider`'s: it bundles no extension, and it is handed its
    client (`_client()`), so its lifespan has nothing to open or close."""

    def __init__(self) -> None:
        Provider.__init__(self)  # not _WrappedProvider's: it takes the inner provider and a transform
        self._built: CanopyAPIProvider | None = None
        self._lock = threading.Lock()

    @property
    def _inner(self) -> CanopyAPIProvider:
        if self._built is None:
            with self._lock:
                if self._built is None:
                    self._built = build_provider()
        return self._built

    @property
    def built(self) -> bool:
        return self._built is not None

    def warm(self) -> CanopyAPIProvider:
        """Build now (once per process); the provider that serves."""
        return self._inner

    def __repr__(self) -> str:
        return f"LazyAPIProvider(built={self.built})"

    def required_extensions(self):
        return Provider.required_extensions(self)

    def _extension_runtime(self, available, *, root):
        return Provider._extension_runtime(self, available, root=root)

    def lifespan(self):
        return Provider.lifespan(self)

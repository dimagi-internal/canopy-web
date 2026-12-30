"""An agent acting AS the person who started its turn, on canopy-web itself — the second
form of an act-as-you permission (the first is a host site's host grant).

docs/architecture/access.md § Whose authority an agent acts with. The rules, each pinned
by `tests/test_act_as_you_on_canopy.py`:

* **Asked by the turn, for the turn's own person.** Only the login canopy-web issued for a
  turn (`TurnAgentToken`) may ask, and canopy-web works out WHO from that login alone
  (`turn_asker.check`): the turn is executing, unconfined, runs for this agent and was
  started by a verified, active human who is not an agent (or by a chain on their
  behalf). Nothing the agent sends names the person, so it can never ask to act as anyone
  else. A contact is never anyone's asker here, and has no passkey anyway.
* **Or by a chat with no agent in it** (a repo or project chat), with its own caller token
  (`_chat_ask`): the conversation's current turn is executing, unconfined, has no agent, is
  a message the person typed in the canopy-web chat, and the person is present in it now
  (`attended_by`). The grant then names no agent (`ActAsGrant.agent` is None) and is
  attributed "chat as <person>" (`actor`); the same caller token, or a later one of the
  same conversation for the same person, collects and stops it (`agent_may`).
* **Approved only with a fresh passkey touch.** Asking files a personal approval of kind
  `agent.act_as` (`apps/approvals/kinds/agent_act_as.py`), addressed to the person alone and
  delivered like every approval; `approve` runs only from its handler, after a WebAuthn
  assertion made for THAT request on its page (`apps/approvals/api.py::finish_approve_approval`),
  in the person's own browser; a session cookie, a step-up window or any token is not enough.
  The person picks the scope: `read` (GET routes and read-only tools) or `write`.
* **Never write for an unattended, unreviewed turn.** A turn in `auto` mode may ask only to
  read (`unreviewed_write_refusal`): an unreviewed turn holding the person's write authority
  is the one combination with no human anywhere in it. A reviewed (`manual`) turn is
  unaffected, since each action is already the person's call. So is an `auto` turn the
  person is attending (`attended_by`): their message typed in the canopy-web chat, verified,
  unconfined, with them present in that chat when it asks. They are in the conversation and
  their passkey approval of the exact reason and scope is the review. A schedule, an inbound
  email, Slack, a dispatch, another agent, a chain on their behalf, a confined turn or an
  absent person stays read-only.
* **30 minutes from the touch, never extended** (`LIFETIME`; `expires_at` is written
  once). A new approval needs a new request and a new touch.
* **Dies with its turn, or its conversation.** Every use re-checks `held`: the turn it was
  asked from still executing — or, when it was asked in a conversation (a chat session, or
  a laptop's session-scoped login), that conversation still active with its newest turn
  still the person's. A chat reply carrying the approve link reaches the person only when
  the asking turn ends, and each later message is a new turn with a new login, so a
  request waits 4 hours (`REQUEST_TTL`) for the person whatever its turn does, and any later turn
  login of the same agent in that conversation for that person reads it, collects the
  token (once) and stops it (`agent_may`).
* **Returned once, by its own call.** After the approval the agent collects the token with
  `POST …/{id}/collect` (`collect_token`); only its hash is kept. Reading the status hands out
  nothing, so a poll never uses it up; the one exception is the canopy command line, whose
  releases before that call store what the read returns (`collects_by_reading`).
* **One list of what it never reaches** (`EXCLUDED_PREFIXES`, `EXCLUDED_PATTERNS`,
  `PERSON_ONLY`, `EXCLUDED_TOOLS`), said in plain words before anyone is asked
  (`NEVER_REACHES`: the ask's tool text, its answer, the approval page): minting or rotating tokens, the person's memory switches and grants,
  passkeys, vaults, keys and secrets, act-as and host-grant approvals, agent-login
  acceptance, and the runner protocol.
* **One exception: a vault's STRUCTURE** (`VAULT_STRUCTURE`). Under `write` it may list a
  workspace's vaults, make one (it starts with no key and no value), read one, and attach or
  detach an agent, workspace or project — so an agent can set up a project's vault as its
  person, who approved exactly that with their passkey. Never a vault's values, key, key
  copies, pins, direct members or log, and never a runner attachment (a runner's Claude
  credentials; `api_vaults.attach_workspace_vault` refuses it under act-as). The person still
  types every value in their own browser: the vault is zero-knowledge. `route_refusal` is the one check both routes ask —
  REST (`tokens.middleware._authenticate_act_as_token`) and MCP (`mcp.act_as_scope`, and
  again inside the in-process request, `tokens.middleware._authenticate_mcp_call`).
* **Or bound to named actions** (`bound_actions`, `bound_refusal`). A grant asked for exactly some
  actions shows the person exactly those and does nothing else. Empty is a general grant, unchanged.
  A `route` that refuses every permission by its own checks is refused at the ask (`never_as_someone`).
  A `route` action unlocks no exclusion; `agent_credentials_add` is the one that does, and only to
  ADD keys it names to the asking agent's own vault — never one already set, never a value kept.
* **Attributed "<agent> as <person>".** Every request it makes is a row in the MCP call log
  (`MCPAuditLog.acting_agent` / `act_as_grant`), its credential's label names the agent,
  and each transition is an event (`act_as.requested|approved|declined|stopped|expired`)
  on the agent's workspace — agent, person, turn and scope; the reason stays the person's.

A turn the token starts is not a verified asker's (`act_as` is not a verified assurance,
`caller_context._VERIFIED_USER`), so it never chains into another act-as permission.
"""
from __future__ import annotations

import datetime as dt
import json
import logging
import re
import secrets

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.api import nearest, never_act_as
from apps.common.token_hash import hash_token
from apps.events import services as events
from apps.tokens import kinds

from . import initiator as who
from . import repeat, turn_asker
from .caller_context import is_verified
from .models import ActAsGrant, Turn
from .routing import EXECUTING
from .turn_mode import AUTO, MANUAL

logger = logging.getLogger(__name__)

PREFIX = "cact_"
#: How long an approval lasts, from the passkey touch. Never extended.
LIFETIME = dt.timedelta(minutes=30)
#: How long a request waits for the person before it lapses (the owner's choice): they are often in a
#: meeting or away when it is asked. Waiting gives nothing: `LIFETIME` starts at their touch.
REQUEST_TTL = dt.timedelta(hours=4)
REASON_MAX = 500

_RUNNER = "pairing or enrolling a machine, and the calls a machine makes for itself"

# --- what an act-as token never reaches -------------------------------------------------
# ONE list, for both routes. Paths are FLAT (`/api/…`, the tenant prefix `/api/w/<ws>`
# stripped first); a route MCP does not serve as a tool is refused before these are asked.

#: Path prefixes: every route under them, every method, every scope.
EXCLUDED_PREFIXES: dict[str, str] = {
    "/api/tokens/": "minting, listing or revoking the person's tokens and authorized apps",
    "/api/passkeys/": "the person's passkeys and passkey step-up",
    "/api/vault/": "the person's vault key",
    "/api/vaults/": "workspace vaults: their values, members and keys",
    "/api/me/act-as-requests/": "act-as-you permissions themselves",
    "/api/approvals/": "approval requests: a yes or no is the person's own, never an agent's as them",
    "/api/me/host-grants/": "act-as-you permissions on host sites (host grants)",
    "/api/embed/": "a host site's panel, where host grants are confirmed",
    "/api/me/agent-login-requests/": "accepting an agent's use of the person's account",
    "/api/me/delegated-credentials/": "credentials the person delegated to agents",
    "/api/people/me/": "the person's own memory switches, collections and grants",
    "/api/runner-sessions/": _RUNNER,
    "/api/runner-device-keys/": _RUNNER,
    "/api/runner-device-key-requests/": _RUNNER,
    "/api/harness/runner-pairings/": _RUNNER,
    "/api/harness/runner-invitations/": _RUNNER,
    "/api/harness/runner-account-lists/": "runner credentials",
    "/api/workspaces/invites/": "accepting an invitation into a workspace",
}

#: Path patterns (over the flat path) for the families that sit inside other prefixes.
EXCLUDED_PATTERNS: dict[str, str] = {
    r"^/api/agents/[^/]+/(canopy-token|canopy-login|pat-rotation)(/|$)":
        "minting or rotating an agent's canopy token",
    r"^/api/agents/[^/]+/(vault|test-vault-key|credentials|credential-source|credential-requests|google)(/|$)":
        "an agent's vault, credentials and keys",
    r"^/api/agents/[^/]+/secret-requests/[^/]+/value$": "filling an agent's secret",
    r"^/api/workspaces/[^/]+/test-people(/|$)": "making a test person (it mints a login into a vault)",
    r"^/api/canopy-sessions/(my-keys|my-vault-key)$": "the person's conversation keys",
    r"^/api/canopy-sessions/[^/]+/(key-copies|secrets|sealed-attachments)(/|$)":
        "a conversation's key copies and secrets",
    r"^/api/canopy-sessions/attachments/[^/]+/sealed$": "sealed attachments",
    r"^/api/canopy-sessions/[^/]+/content$": "permanently deleting a session's content",
    r"^/api/harness/runners/[^/]+/(vault|vault-keeper|mint|credential|credentials|logins|google-mint"
    r"|delegated-checks|tasks/[^/]+/answer|turns/[^/]+/(agent-token|github-token|connections))(/|$)": "the runner protocol and runner credentials",
    r"^/api/(sessions|sessions/arcs|storyboards|walkthroughs)/[^/]+/rotate-token$": "rotating a share token",
    r"^/api/storyboards/[^/]+/share$": "minting a share token",
    r"^/api/slack-config/[^/]+/config-token$": "a Slack configuration token",
    r"^/api/workspaces/[^/]+/vaults(/|$)": "workspace vaults: their values, members and keys",
    r"^/api/workspace-apps/[^/]+/[^/]+/vault(/|$)": "the key of an app's encrypted data",
    r"^/api/workspaces/[^/]+/host-sites(/|$)": "host sites and the keys they sign visitors with",
    r"^/api/brain/(learning-reads|learners|targets|flags|why|state)(/|$)|^/api/brain/outputs/[^/]+/status$":
        "managing canopy learning: a person as themselves or an admin agent in its own turn (apps/brain/actor.py)",
}
_PATTERNS = tuple((re.compile(p), why) for p, why in EXCLUDED_PATTERNS.items())

#: The routes that refuse anyone but the person inside the view (`_the_person_themself`), as
#: `METHOD /flat/path`: their neighbours at the same path stay reachable. Listed here so an
#: ask for one is refused before the person is asked for a passkey
#: (`tests/test_act_as_you_on_canopy.py` finds any that is missing).
PERSON_ONLY: dict[str, str] = {
    r"^POST /api/listen/sessions(/[^/]+/end)?$": "opening or ending a recording",
    r"^DELETE /api/meetings/[^/]+$": "deleting a meeting",
    r"^POST /api/meetings/[^/]+/follow-up$": "asking an agent for help with a meeting",
    r"^POST /api/local-apps/store/apps/[^/]+/install$": "installing an app on the person's computer",
    r"^PUT /api/account-menu/local/[^/]+/[^/]+/agents$": "the agents the person's apps may reach",
    r"^(PUT /api/account-menu/order|(PUT|DELETE) /api/account-menu/entries/[^/]+)$":
        "what the person's own account menu holds",
    r"^(PATCH /api/local-apps/installations/[^/]+|POST /api/local-apps/installations/[^/]+/accept)$":
        "what the person agreed to for an app on their computer",
}
_PERSON_ONLY = tuple((re.compile(p), why) for p, why in PERSON_ONLY.items())

#: A vault's STRUCTURE, which a `write` grant MAY reach despite the vault exclusions above:
#: list a workspace's vaults and make one, read one, attach or detach what it serves. Matched
#: whole (`$`), so `/zk/…`, `/members…`, `/secrets/…` and `/log` stay excluded.
VAULT_STRUCTURE: tuple[re.Pattern[str], ...] = tuple(re.compile(p) for p in (
    r"^/api/workspaces/[^/]+/vaults$",
    r"^/api/vaults/[^/]+$",
    r"^/api/vaults/[^/]+/attachments(/[^/]+)?$",
))


def vault_structure(path: str) -> bool:
    """Whether `path` is a vault-structure route (`VAULT_STRUCTURE`)."""
    flat = flat_path(path).rstrip("/") or "/"
    return any(p.match(flat) for p in VAULT_STRUCTURE)

#: canopy's hand-written MCP tools (not routes) an act-as token never calls. Any other
#: hand-written tool it may call only if it only reads (`mcp.act_as_scope`): what the
#: permission covers is the routes MCP serves as tools.
EXCLUDED_TOOLS: dict[str, str] = {
    "site_tools": "a host site is reached only under that site's own act-as-you permission",
    "site_call": "a host site is reached only under that site's own act-as-you permission",
    "site_read": "a host site is reached only under that site's own act-as-you permission",
}

#: All of the above in plain words, short enough for a tool's text: what the agent reads before it asks
#: and the person before they approve. A new exclusion belongs under one of these or adds one
#: (`tests/test_act_as_you_on_canopy.py::test_every_reason_a_permission_refuses_is_in_the_plain_list`).
NEVER_REACHES: tuple[str, ...] = (
    "pairing a machine (a runner) or inviting one to pair, its logins and credentials",
    "vault values, members and keys, an agent's credentials, an app's encryption key",
    "making, rotating or listing tokens (a storyboard's share link included), authorized apps, or making a test person",
    "passkeys",
    "approvals, and permissions to act as someone or to use their accounts",
    "memory settings, collections and grants",
    "accepting an invitation to a workspace",
    "a conversation's keys, secrets and sealed files, or deleting its words for good",
    "a workspace's host sites and their keys, or acting on a host site",
    "managing canopy learning",
    "starting or ending a recording, deleting a meeting, asking for its follow-up",
    "apps on the person's computer, and their account menu",
    "anything canopy's own tools do not offer",
)

_TENANT_PATH = re.compile(r"^/api/w/(?P<ws>[^/]+)(?P<rest>/.*)$")
_SAFE = frozenset({"GET", "HEAD", "OPTIONS"})


def flat_path(path: str) -> str:
    tenant = _TENANT_PATH.match(path or "")
    return "/api" + tenant.group("rest") if tenant else (path or "")


def path_workspace(path: str) -> str:
    """The workspace `path` names (`/api/w/<workspace>/…`), or ""."""
    tenant = _TENANT_PATH.match(path or "")
    return tenant.group("ws") if tenant else ""


def excluded(path: str, method: str) -> str | None:
    """Why an act-as token never reaches `method path`, whatever its scope, or None."""
    if vault_structure(path):
        return None
    flat = flat_path(path)
    for prefix, why in EXCLUDED_PREFIXES.items():
        if flat.startswith(prefix) or flat == prefix.rstrip("/"):
            return why
    for pattern, why in _PATTERNS:
        if pattern.search(flat):
            return why
    for pattern, why in _PERSON_ONLY:
        if pattern.match(f"{method.upper()} {flat.rstrip('/')}"):
            return f"only the person may do this: {why}"
    return None


def route_refusal(method: str, path: str, scope: str, *, is_tool: bool, bound=(),
                  body: bytes | None = None, query=None, precheck: bool = False) -> str | None:
    """Why a request under an act-as-you permission of `scope` may not make `method path`,
    or None when it may. `is_tool`: the route is one canopy's MCP server serves as a tool
    (`mcp.api_tools.is_tool_route`) — the permission covers those and nothing else.

    `bound`: the grant's `bound_actions`. Empty (a general grant), nothing below the
    `is_tool` check changes. Otherwise the request must be one of them (`bound_refusal`),
    which reads `body` and `query` (the request's `GET`) for an action that depends on them; `precheck` is the MCP tool filter,
    which sees a route's template and no body, and leaves those to the in-process request."""
    method = (method or "").upper()
    if not is_tool:
        return ("an act-as-you permission reaches only the routes canopy's MCP server serves "
                "as tools, and this is not one")
    if bound:
        return bound_refusal(bound, method, path, scope, body=body, query=query, precheck=precheck)
    why = excluded(path, method)
    if why is not None:
        return f"an act-as-you permission never reaches this ({why})"
    if scope != ActAsGrant.WRITE and method not in _SAFE:
        return ("this act-as-you permission is read-only: the agent may read as the person but "
                "change nothing. Ask them for read + write, or do it as the agent's own login.")
    return None


# --- bound grants -----------------------------------------------------------------------------
# A grant may be BOUND to named actions: the approval page shows exactly those, and the grant
# can do those and nothing else. Empty `bound_actions` is a general grant, unchanged. A bound
# action unlocks NO exclusion, with one narrow exception: `agent_credentials_add` adds NEW keys
# to the asking agent's OWN vault — never an existing key, never another agent's, never a value
# canopy-web keeps anywhere but the sealed entry.

#: Adds new named credentials to the asking agent's own vault: PUT `/api/agents/<agent>/credentials`
#: with `{"values": {...}, "kv": N}` (each value `zk1` under the vault key at `kv`), the keys a
#: non-empty subset of `keys`, none of them already set.
CREDENTIALS_ADD = "agent_credentials_add"
#: One exact route: its method, and its path with the workspace it was asked for (`/api/w/<workspace>/…`), if any. A
#: call runs in that workspace, named or not (`pin_bound`), and never in another. Unlocks nothing an exclusion refuses.
ROUTE = "route"
#: Beside a bound route's path: the workspace the path names, noted when it was asked. A stored path that names one
#: without this note is from before the workspace was kept, when only an address naming TWO workspaces was stored so. No
#: call could use it then, and none can now.
_KEPT = "workspace"
BOUND_KINDS = (CREDENTIALS_ADD, ROUTE)
BOUND_MAX = 10
BOUND_KEYS_MAX = 20
#: What a bound credential name looks like: an environment variable's (as `session-secrets`).
KEY_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_METHODS = frozenset({"GET", "POST", "PUT", "PATCH", "DELETE"})
_CREDENTIALS = re.compile(r"^/api/agents/(?P<slug>[^/]+)/credentials$")
_CREDENTIALS_METHOD = "PUT"
_PATH_OK = re.compile(r"^/api/[A-Za-z0-9._~/@:-]+\Z")


def _refuse(msg: str):
    raise Refused(msg, status=422)


def normalize_bound(actions, *, agent) -> list[dict]:
    """The bound actions an ask may carry, normalized, or Refused (422) saying what is wrong.
    `agent`: the asking turn's agent (None for a chat with no agent)."""
    if not actions:
        return []
    if not isinstance(actions, list | tuple):
        _refuse("bound_actions is a list")
    if len(actions) > BOUND_MAX:
        _refuse(f"at most {BOUND_MAX} bound actions")
    out: list[dict] = []
    for raw in actions:
        a = raw.model_dump() if hasattr(raw, "model_dump") else raw
        if not isinstance(a, dict):
            _refuse("each bound action is an object with a `kind`")
        kind = a.get("kind")
        if kind == CREDENTIALS_ADD:
            out.append(_normalize_credentials_add(a, agent))
        elif kind == ROUTE:
            out.append(_normalize_route(a))
        else:
            _refuse(f"unknown bound action kind {kind!r}; one of {', '.join(BOUND_KINDS)}")
    if len({repr(sorted(a.items())) for a in out}) != len(out):
        _refuse("the same bound action twice")
    return out


def _normalize_credentials_add(a: dict, agent) -> dict:
    if set(a) - {"kind", "agent", "keys"}:
        _refuse(f"{CREDENTIALS_ADD} takes only agent and keys")
    if agent is None:
        _refuse(f"{CREDENTIALS_ADD}: a chat with no agent has no vault of its own to add to")
    slug = a.get("agent")
    if slug != agent.slug:
        _refuse(f"{CREDENTIALS_ADD}: an agent adds credentials only to its OWN vault "
                f"({agent.slug}), not {slug!r}")
    keys = a.get("keys")
    if not isinstance(keys, list | tuple) or not keys:
        _refuse(f"{CREDENTIALS_ADD}: name the keys to add (keys, at least one)")
    if len(keys) > BOUND_KEYS_MAX:
        _refuse(f"{CREDENTIALS_ADD}: at most {BOUND_KEYS_MAX} keys")
    bad = [k for k in keys if not isinstance(k, str) or not KEY_RE.match(k)]
    if bad:
        _refuse(f"{CREDENTIALS_ADD}: a key is an environment variable's name (A-Z, 0-9, _; starting "
                f"with a letter; at most 64): {', '.join(map(repr, bad))}")
    if len(set(keys)) != len(keys):
        _refuse(f"{CREDENTIALS_ADD}: a key named twice")
    return {"kind": CREDENTIALS_ADD, "agent": agent.slug, "keys": sorted(keys)}


def _normalize_route(a: dict) -> dict:
    if set(a) - {"kind", "method", "path"}:
        _refuse("route takes only method and path")
    method = str(a.get("method") or "").upper()
    if method not in _METHODS:
        _refuse(f"route: method is one of {', '.join(sorted(_METHODS))}")
    path = a.get("path")
    if not isinstance(path, str) or not _PATH_OK.match(path) or "//" in path \
            or any(seg in (".", "..") for seg in path.split("/")):
        _refuse("route: path is one exact canopy API path (/api/…), with no query, wildcard or '..'")
    flat, ws = flat_path(path).rstrip("/") or "/", path_workspace(path)
    if path_workspace(f"{flat}/"):
        _refuse("route: path names at most one workspace, as /api/w/<workspace>/…")
    if (why := excluded(flat, method)) is not None or (why := excluded(flat + "/", method)) is not None:
        _refuse(f"route: a bound route never reaches what an act-as-you permission never reaches ({why}); "
                f"the only bound exception is {CREDENTIALS_ADD}")
    from apps.tokens import middleware  # noqa: PLC0415 — the MCP app registers the tool routes there

    routes = middleware.caller_token_routes
    if routes is None or not (routes(method, flat) or routes(method, flat + "/")):
        _refuse(f"route: {method} {path} is not a route canopy's MCP server serves as a tool")
    exact = _as_the_route_has_it(flat, [p for p in (flat_path(path), flat, f"{flat}/") if routes(method, p)])
    if why := never_as_someone(method, exact):
        _refuse(f"route: no permission makes {method} {path} possible ({why})")
    view = nearest.view_at(method, exact)
    if view is not None and never_act_as.body_may_name_any_workspace(view):
        _refuse(f"route: {method} {path} acts for the whole server and its body may name any workspace, which the "
                "address the person approves does not show. Ask for a general permission instead (no bound_actions)")
    if not ws and spans_workspaces(flat, method):
        _refuse(f"route: {method} {path} names no workspace, and canopy may refuse that call for it, after the "
                "person's approval. Name the workspace: bind it, and then make it, as "
                f"{method} /api/w/<workspace>{path[len('/api'):]}")
    # Kept as it must be called: with its workspace, and with the last slash if the route has one (`exact`).
    if not ws:
        return {"kind": ROUTE, "method": method, "path": exact}
    return {"kind": ROUTE, "method": method, "path": f"/api/w/{ws}{exact.removeprefix('/api')}", _KEPT: ws}


def _as_the_route_has_it(flat: str, served: list[str]) -> str:
    """The one of `served` (the address as asked, then without and with a last slash) to call: as asked, unless the
    other is a route spelled out where this one is a parameter (`…/guide/`, not the view whose id is "guide")."""
    from django.urls import Resolver404, resolve  # noqa: PLC0415 — only a bound ask pays

    def parameters(path: str) -> int:
        try:
            return len(resolve(path).kwargs)
        except Resolver404:
            return len(flat)
    return min(served, key=parameters)


def shown_actions(actions) -> list[dict]:
    """The bound actions as an answer shows them: what was asked, without what canopy notes beside it (`_KEPT`)."""
    return [{k: v for k, v in a.items() if k != _KEPT} for a in actions or ()]


def never_as_someone(method: str, path: str) -> str:
    """Why the route at `path` refuses every call made under a permission, whoever the person is, or "": what its own
    gate and checks declare (`apps/api/never_act_as.py`). No list: a new route is covered by the check it uses."""
    view = nearest.view_at(method, path)
    return never_act_as.why_never(view) if view is not None else ""


#: Calls about one thing that may still be refused for naming no workspace: it is looked up among the caller's lists
#: (`wsvc.request_workspace_slugs`), means something only inside a workspace (a person), or goes by a name two
#: workspaces may both use (a recipe). `tests/test_act_as_bound_actions.py` walks every route and names one missing here.
_LISTS_BY_KEY = re.compile(
    r"^/api/(?:ddd/.+|harness/machines/.+|vault-waits/(?!mine$)[^/]+|checkins/runs/[^/]+(?:/finished)?|brain/outputs/[^/]+"
    r"|people/[^/]+(?:/(?:projects|addresses|facts))?"
    r"|recipes/(?!runs(?:/|$))[^/]+(?:/(?:versions|runs))?"
    r"|slack-ingests/[^/]+(?:/(?:transcript|read-mark|revoke))?|canopy-sessions/[^/]+/settle)$")
#: Addresses with no id that are about the person, whatever workspace is named.
_ABOUT_THE_PERSON = re.compile(r"^/api/(?:me|people/me|workspaces|push|account-menu|local-apps|browser)(?:/|$)|/mine$")
#: But this files something for one workspace, and canopy cannot see at the ask whether its body will name one.
_FILED_FOR_ONE = ("POST", "/api/local-apps/submissions")


def spans_workspaces(flat: str, method: str) -> bool:
    """Whether `method` on `flat` is one canopy may refuse for naming no workspace (`wsvc.read_scope`,
    `creation_workspace`, or a refusal of the route's own): a list, a create, or one of `_LISTS_BY_KEY`. Told from the
    address alone, never from whose request it is, so the agent asking learns nothing about the person's workspaces."""
    from django.urls import Resolver404, resolve  # noqa: PLC0415 — only a bound ask pays

    if (method, flat) == _FILED_FOR_ONE or _LISTS_BY_KEY.search(flat):
        return True
    if _ABOUT_THE_PERSON.search(flat):
        return False
    for path in (flat, f"{flat}/"):
        try:
            return not resolve(path).kwargs
        except Resolver404:
            continue
    return False


def bound_writes(actions) -> bool:
    """Whether any bound action changes something (so the grant must be `write`)."""
    return any(a.get("kind") == CREDENTIALS_ADD or (a.get("kind") == ROUTE and a.get("method") not in _SAFE)
               for a in actions or ())


def describe_action(a: dict) -> str:
    """One bound action in plain words, for the person (names only, never a value)."""
    if a.get("kind") == CREDENTIALS_ADD:
        keys = ", ".join(a.get("keys") or ())
        return f"add new credentials {keys} to {a.get('agent')}'s vault (cannot change existing ones)"
    if a.get("kind") == ROUTE:
        return f"{a.get('method')} {a.get('path')}"
    return "an action canopy does not know (it is refused)"


def describe_bound(actions) -> str:
    return "; ".join(describe_action(a) for a in actions or ())


def _template_match(template: str, flat: str) -> bool:
    """`flat` matches a route TEMPLATE's segments, a `{param}` segment matching any one."""
    t, f = template.split("/"), flat.split("/")
    return len(t) == len(f) and all(
        (ts.startswith("{") and ts.endswith("}") and fs) or ts == fs for ts, fs in zip(t, f, strict=True))


def _route_target(a: dict) -> tuple[str, str]:
    """(method, flat path without its last slash) of a bound route; a path that names a workspace canopy did not note
    (`_KEPT`) stays as stored, and so matches no route."""
    path = a.get("path") or ""
    named = path_workspace(path)
    if named and a.get(_KEPT) != named:
        return a.get("method") or "", path
    return a.get("method") or "", flat_path(path).rstrip("/") or "/"


def _workspaces_named(method: str, flat: str, path: str, query, body: bytes | None) -> set | None:
    """Every workspace a request names as the one it is made in: in its address, its query, or, for a route that lists,
    creates or looks up by workspace (`spans_workspaces`), its body, which such a route puts before the address. Any
    other route's body names a workspace for another reason (where to move an agent). None: the body cannot be read."""
    named = [path_workspace(path)]
    if query is not None:
        named += [v.strip() for key in ("workspace", "ws") for v in query.getlist(key)]
    if method not in _SAFE and spans_workspaces(flat, method):
        if body is None:
            return None
        try:
            doc = json.loads(body or b"null")
        except (ValueError, UnicodeDecodeError):
            doc = None  # the route refuses it
        if isinstance(doc, dict):
            named.append(str(doc.get("workspace") or "").strip())
    return {ws for ws in named if ws}


def _bound_route_workspace(bound, method: str, path: str, *, query=None, body: bytes | None = None) -> tuple[str, str]:
    """(the workspace a request for a bound route is held to, "") or ("", why it is refused). No workspace for a route
    bound without one, a permission approved before the workspace was kept included: that call runs as it is made."""
    flat = flat_path(path).rstrip("/") or "/"
    approved = {path_workspace(a["path"]): a["path"] for a in bound
                if isinstance(a, dict) and a.get("kind") == ROUTE and _route_target(a) == (method, flat)}
    if "" in approved or not approved:
        return "", ""
    named = _workspaces_named(method, flat, path, query, body)
    if named is None:
        return "", "could not read this request's body to check which workspace it names, so it is refused"
    if not named and len(approved) == 1:
        return next(iter(approved)), ""
    if len(named) == 1 and named <= set(approved):
        return next(iter(named)), ""
    calls = " or ".join(f"{method} {p}" for p in approved.values())
    wrong = f"names the workspace {', '.join(sorted(named))}" if named else "names no workspace"
    return "", (f"this act-as-you permission is for {calls}, and this call {wrong}. Make it at the address approved, "
                "naming no other workspace, or ask again for the other one")


def pin_bound(request, bound, body: bytes | None) -> None:
    """Hold an allowed request for a bound route to the workspace the person approved: one that names none in its
    address is made at the approved one. Before `WorkspaceResolveMiddleware`, which checks the person is in it."""
    if not bound or path_workspace(request.path_info):
        return
    ws, _why = _bound_route_workspace(bound, request.method, request.path_info, query=request.GET, body=body)
    if ws:
        request.path_info = request.path = f"/api/w/{ws}{request.path_info.removeprefix('/api')}"


def bound_refusal(bound, method: str, path: str, scope: str, *, body: bytes | None = None,
                  query=None, precheck: bool = False) -> str | None:
    """Why a BOUND grant may not make `method path` (with `body`), or None when it is one of its
    actions. Fails closed: an unknown action, an unreadable body, a key not bound or already set
    is refused."""
    method = (method or "").upper()
    flat = flat_path(path).rstrip("/") or "/"
    for a in bound:
        kind = a.get("kind") if isinstance(a, dict) else None
        if kind == CREDENTIALS_ADD:
            m = _CREDENTIALS.match(flat)
            if method != _CREDENTIALS_METHOD or m is None:
                continue
            slug = m.group("slug")
            if precheck and slug.startswith("{") and slug.endswith("}"):
                pass  # the tool's template; the in-process request names the agent
            elif slug != a.get("agent"):
                continue
            if scope != ActAsGrant.WRITE:
                return "this act-as-you permission is read-only, so it adds no credentials"
            if precheck:
                return None
            return _credentials_add_refusal(a, body)
        if kind == ROUTE:
            verb, target = _route_target(a)
            if method != verb or not (flat == target or (precheck and _template_match(flat, target))):
                continue
            if (why := excluded(path, method)) is not None:
                return f"an act-as-you permission never reaches this ({why})"
            if scope != ActAsGrant.WRITE and method not in _SAFE:
                return "this act-as-you permission is read-only: it changes nothing"
            if precheck:
                return None
            return _bound_route_workspace(bound, method, path, query=query, body=body)[1] or None
        if kind not in BOUND_KINDS:
            return "this act-as-you permission is bound to an action canopy does not know, so it does nothing"
    return (f"this act-as-you permission is bound to: {describe_bound(bound)}. It may do only that, "
            f"and {method} {flat} is not it")


def _credentials_add_refusal(a: dict, body: bytes | None) -> str | None:
    """The body of an `agent_credentials_add` request: `{"values": {...}[, "kv": N]}` whose keys are a
    non-empty subset of the bound keys, none of them already set on the agent. Never echoes a
    value."""
    from apps.agents.models import AgentCredential  # noqa: PLC0415 — harness sits beside agents

    if body is None:
        return "could not read this request's body to check it against the permission, so it is refused"
    try:
        doc = json.loads(body or b"null")
    except (ValueError, UnicodeDecodeError):
        return "this request's body is not JSON, so it cannot be checked against the permission"
    if (not isinstance(doc, dict) or "values" not in doc or set(doc) - {"values", "kv"}
            or not isinstance(doc["values"], dict)):
        return 'a bound credentials permission takes exactly {"values": {...}} (and the vault key\'s "kv")'
    keys = list(doc["values"])
    if not keys:
        return "name at least one credential to add"
    allowed = set(a.get("keys") or ())
    if not all(isinstance(k, str) for k in keys):
        return "a credential's name is a string"
    extra = sorted(k for k in keys if k not in allowed)
    if extra:
        return (f"this act-as-you permission may add only {', '.join(sorted(allowed))}; "
                f"not {', '.join(extra)}")
    already = sorted(AgentCredential.objects.filter(agent__slug=a.get("agent"), name__in=keys)
                     .values_list("name", flat=True))
    if already:
        return (f"{', '.join(already)} {'is' if len(already) == 1 else 'are'} already set on "
                f"{a.get('agent')}'s vault; this permission only adds new credentials, never changes one")
    return None


# --- status ---------------------------------------------------------------------------------


def dead_reason(grant: ActAsGrant, *, now=None) -> str | None:
    """Why an APPROVED grant no longer signs in, or None while it does."""
    now = now or timezone.now()
    if grant.status != ActAsGrant.APPROVED:
        return f"it is {grant.status}"
    if grant.expires_at is None or grant.expires_at <= now:
        return "its 30 minutes are up"
    if not held(grant):
        return "the turn it was approved for has ended"
    if not grant.person.is_active:
        return "the person's account is not active"
    return None


def held(grant: ActAsGrant) -> bool:
    """What keeps a request or a permission alive besides its clock: the turn it was asked
    from still runs — or, when it was asked in a conversation (a chat session, or a
    laptop's session-scoped login), that conversation is still active and its newest turn
    is still this person's, canopy's own news of a session it started aside
    (`turn_asker.CHILD_NEWS_VIAS`). A chat reply carrying the approve link reaches the person only
    when the asking turn ends, and every message after is a new turn, so the conversation —
    not the one turn — is what the request belongs to."""
    if grant.turn.status in EXECUTING:
        return True
    if not grant.login_session_id:
        return False
    if not turn_asker.session_active(grant.login_session_id):
        return False
    person = turn_asker.session_person(grant.login_session_id)
    return person is not None and person.pk == grant.person_id


def session_of(turn, login=None):
    """The conversation a turn (or the session-scoped login serving it) belongs to, or None."""
    if login is not None and login.session_id:
        return login.session_id
    return turn_asker.named_conversation(turn)


def agent_turn(user, credential: dict | None):
    """The OnBehalf of a turn login now (session-scoped logins count while their session
    is held), or None."""
    try:
        return turn_asker.check(user, credential, session_login_live=True)
    except turn_asker.Refused:
        return None


def agent_may(user, credential: dict | None, grant: ActAsGrant) -> bool:
    """May this agent request read, collect or stop `grant`? The login that asked, or ANY
    turn login of the same agent now working in the same conversation for the same person
    — a later chat message is a new turn with a new login, and it is the one that sees the
    approval (exactly once: `collect_token`)."""
    cred = credential or {}
    if grant.agent_id is None:
        return _chat_may(user, cred, grant)
    if kinds.kind_of(cred) is not kinds.KINDS[kinds.PAT] or cred.get("id") is None:
        return False
    if user.pk != grant.agent.user_id:
        return False
    if int(cred["id"]) == grant.login_token_id:
        return True
    if not grant.login_session_id:
        return False
    ob = agent_turn(user, cred)
    return bool(ob is not None and ob.agent.pk == grant.agent_id and ob.user.pk == grant.person_id
                and session_of(ob.turn, ob.login) == grant.login_session_id)


def _chat_may(user, cred: dict, grant: ActAsGrant) -> bool:
    """For a chat with no agent: the caller token that asked, or a caller token now serving a
    later turn of the same conversation for the same person (each message is a new turn)."""
    if kinds.kind_of(cred) is not kinds.KINDS[kinds.CALLER_TOKEN] or cred.get("id") is None:
        return False
    if user.pk != grant.person_id:
        return False
    if int(cred["id"]) == grant.login_token_id:
        return True
    if not grant.login_session_id or not cred.get("turn_id"):
        return False
    return Turn.objects.filter(pk=cred["turn_id"], chat_session_id=grant.login_session_id,
                               agent__isnull=True, initiator_user_id=grant.person_id).exists()


def status_of(grant: ActAsGrant, *, now=None) -> str:
    """The status as of now: a lapsed request or a dead approval reads `expired` before
    `settle` has written it."""
    now = now or timezone.now()
    if grant.status == ActAsGrant.PENDING and (grant.request_expires_at <= now or not held(grant)):
        return ActAsGrant.EXPIRED
    if grant.status == ActAsGrant.APPROVED and dead_reason(grant, now=now) is not None:
        return ActAsGrant.EXPIRED
    return grant.status


def settle(grant: ActAsGrant) -> ActAsGrant:
    """Write `expired` for a request or approval that has run out, recording it once."""
    if grant.status not in (ActAsGrant.PENDING, ActAsGrant.APPROVED):
        return grant
    if status_of(grant) != ActAsGrant.EXPIRED:
        return grant
    changed = ActAsGrant.objects.filter(pk=grant.pk, status=grant.status).update(status=ActAsGrant.EXPIRED)
    grant.status = ActAsGrant.EXPIRED
    if changed:
        _event(grant, "act_as.expired")
    return grant


def expire_due() -> int:
    """The off-request clock's sweep: settle every request or approval that ran out."""
    now = timezone.now()
    due = (ActAsGrant.objects.select_related("person", "agent", "turn")
           .filter(Q(status=ActAsGrant.PENDING, request_expires_at__lte=now)
                   | Q(status=ActAsGrant.PENDING) & ~Q(turn__status__in=EXECUTING)
                   | Q(status=ActAsGrant.APPROVED, expires_at__lte=now)
                   | Q(status=ActAsGrant.APPROVED) & ~Q(turn__status__in=EXECUTING)))
    n = 0
    for grant in due[:500]:
        if settle(grant).status == ActAsGrant.EXPIRED:
            n += 1
    return n


# --- the lifecycle ---------------------------------------------------------------------------


class Refused(Exception):
    """The request or decision may not happen; the message says why."""

    def __init__(self, message: str, *, status: int = 403):
        super().__init__(message)
        self.status = status


def attended_by(turn, person, *, live: bool) -> bool:
    """True when `person` is sitting in the canopy-web chat this turn answers, so their
    passkey approval of a write IS the review an `auto` turn lacks.

    All of: the turn is a message the person typed in the canopy-web chat
    (`origin=canopy_web_chat`, asker kind `user` and that very person — not a chain on their
    behalf, a schedule, an inbound email, Slack, a dispatch, another agent, an agent's
    report or canopy's own words), it is not
    a confined turn (read mode or a host site), the asker is verified, and it belongs to a chat
    session. `live` (asking) also needs the person present in that session right now
    (`presence.is_present`); approving does not, since the approval page is where they
    go — the permission still dies with the conversation (`held`)."""
    if person is None or turn is None:
        return False
    if (turn.origin != Turn.ORIGIN_CANOPY_WEB_CHAT or turn.initiator_kind != who.USER
            or turn.initiator_user_id != person.pk or turn.capability or who.written_by(turn) is not None
            or not is_verified(turn) or not turn.chat_session_id):
        return False
    if live:
        from apps.canopy_sessions import presence  # noqa: PLC0415 — only an ask pays

        return presence.is_present(turn.chat_session_id, person.pk)
    return True


def unreviewed_write_refusal(turn, scope: str, *, person=None, live: bool = False) -> str | None:
    """Why `turn` may not hold `scope` as the person, or None: an `auto` turn is read-only
    unless the person who started it is attending it (`attended_by`)."""
    if scope in (ActAsGrant.WRITE, ActAsGrant.EITHER) and getattr(turn, "turn_mode", "") == AUTO:
        if attended_by(turn, person, live=live):
            return None
        return ("this turn runs unreviewed (auto), so it may act as you to read only; ask for read, "
                "or have the person run it manual")
    return None


def _bound_scope(bound: list[dict], scope: str) -> str:
    """The scope a bound ask holds: what its actions need, or Refused when it asked for less."""
    if not bound:
        return scope
    if bound_writes(bound):
        if scope == ActAsGrant.READ:
            _refuse("these bound actions change something, so ask for write")
        return ActAsGrant.WRITE
    return ActAsGrant.READ if scope == ActAsGrant.EITHER else scope


def ask(user, credential: dict | None, *, reason: str, scope: str, bound_actions=None) -> ActAsGrant:
    """The agent's turn login asks to act as the person who started its turn. Raises Refused.
    `bound_actions`: bind the grant to just these (`normalize_bound`); none, a general grant."""
    from apps.passkeys.models import Passkey  # noqa: PLC0415 — passkeys sits beside harness; only an ask pays

    reason = " ".join((reason or "").split())
    if not reason:
        raise Refused("say why the agent needs to act as them (reason)", status=422)
    if len(reason) > REASON_MAX:
        raise Refused(f"the reason is at most {REASON_MAX} characters", status=422)
    if scope not in ActAsGrant.REQUESTABLE:
        raise Refused(f"scope is one of {', '.join(ActAsGrant.REQUESTABLE)}", status=422)
    if kinds.kind_of(credential or {}) is kinds.KINDS[kinds.CALLER_TOKEN]:
        return _chat_ask(user, credential, reason=reason, scope=scope, bound_actions=bound_actions)
    try:
        ob = turn_asker.check(user, credential, session_login_live=True)
    except turn_asker.Refused as exc:
        raise Refused(f"no one to act as: {exc}") from exc
    bound = normalize_bound(bound_actions, agent=ob.agent)
    scope = _bound_scope(bound, scope)
    if (why := unreviewed_write_refusal(ob.turn, scope, person=ob.user, live=True)):
        raise Refused(why)
    if not Passkey.objects.filter(user=ob.user).exists():
        raise Refused(f"{ob.user.email} has no passkey, so they cannot approve an act-as-you "
                      "permission; they register one in canopy Settings → Passkeys")
    now = timezone.now()
    session_id = session_of(ob.turn, ob.login)
    with transaction.atomic():
        same = (dict(agent=ob.agent, person=ob.user, login_session_id=session_id) if session_id
                else dict(turn=ob.turn))
        waiting = [g for g in ActAsGrant.objects.select_for_update(of=("self",))
                   .select_related("turn", "person", "agent")
                   .filter(status=ActAsGrant.PENDING, **same)
                   if status_of(g, now=now) == ActAsGrant.PENDING]
        if waiting:
            raise Refused(f"a request is already waiting for {ob.user.email} ({waiting[0].pk}); "
                          "wait for it, or stop it first", status=409)
        grant = ActAsGrant.objects.create(
            person=ob.user, agent=ob.agent, turn=ob.turn, login_token_id=int(credential["id"]),
            login_session_id=session_id,
            login_runner_id=ob.login.runner_id if ob.login is not None and ob.login.session_id else None,
            reason=reason, requested_scope=scope, request_expires_at=now + REQUEST_TTL,
            bound_actions=bound, asked_in_mode=ob.turn.turn_mode)
    _requested(grant)
    return grant


def _requested(grant: ActAsGrant) -> None:
    """The `act_as.requested` event: a bound grant's actions by name (never a value)."""
    extra = {"bound": describe_bound(grant.bound_actions)} if grant.bound_actions else {}
    _event(grant, "act_as.requested", requested_scope=grant.requested_scope, **extra)


def _chat_turn(user, credential: dict | None):
    """The turn a chat with no agent asks from, with its own caller token: the conversation's
    current turn, which must be executing, unconfined, agentless, a message `user` typed in
    the canopy-web chat, verified, and attended by them now. Raises Refused saying why not."""
    from apps.workspaces import role_cap  # noqa: PLC0415 — only a chat's ask pays

    cred = credential or {}
    turn = (Turn.objects.select_related("agent", "chat_session", "chat_session__agent", "initiator_user")
            .filter(pk=cred.get("turn_id")).first()) if cred.get("turn_id") else None
    if turn is None:
        raise Refused("no one to act as: this caller token names no turn")
    if turn.acting_agent is not None:
        raise Refused("no one to act as: an agent's turn asks with the login canopy-web issued for it, "
                      "not with its conversation's caller token")
    if turn.status not in EXECUTING:
        raise Refused("no one to act as: the turn this caller token serves has ended")
    if role_cap.cap_of(user):
        raise Refused("no one to act as: a request in a lower role (acts_as) cannot act as the person")
    if not attended_by(turn, user, live=True):
        raise Refused("no one to act as: a chat acts as its person only while they typed this turn in the "
                      "canopy-web chat and are present in it, verified and unconfined")
    return turn


def _chat_ask(user, credential: dict | None, *, reason: str, scope: str, bound_actions=None) -> ActAsGrant:
    """A chat with no agent asks, with its caller token, to act as the person attending it."""
    from apps.passkeys.models import Passkey  # noqa: PLC0415 — passkeys sits beside harness; only an ask pays

    turn = _chat_turn(user, credential)
    bound = normalize_bound(bound_actions, agent=None)
    scope = _bound_scope(bound, scope)
    if not Passkey.objects.filter(user=user).exists():
        raise Refused(f"{user.email} has no passkey, so they cannot approve an act-as-you "
                      "permission; they register one in canopy Settings → Passkeys")
    now = timezone.now()
    with transaction.atomic():
        waiting = [g for g in ActAsGrant.objects.select_for_update(of=("self",))
                   .select_related("turn", "person", "agent")
                   .filter(status=ActAsGrant.PENDING, agent__isnull=True, person=user,
                           login_session_id=turn.chat_session_id)
                   if status_of(g, now=now) == ActAsGrant.PENDING]
        if waiting:
            raise Refused(f"a request is already waiting for {user.email} ({waiting[0].pk}); "
                          "wait for it, or stop it first", status=409)
        grant = ActAsGrant.objects.create(
            person=user, agent=None, turn=turn, login_token_id=int(credential["id"]),
            login_session_id=turn.chat_session_id, reason=reason, requested_scope=scope,
            request_expires_at=now + REQUEST_TTL, bound_actions=bound, asked_in_mode=turn.turn_mode)
    _requested(grant)
    return grant


def actor(grant: ActAsGrant) -> str:
    """Who acts, for every record: the agent's slug, or "chat" for a chat with no agent."""
    return grant.agent.slug if grant.agent_id else "chat"


def actor_name(grant: ActAsGrant) -> str:
    """Who acts, for the person to read."""
    if grant.agent_id:
        return grant.agent.display_name
    return "this canopy chat (no agent)"


def workspace_of(grant: ActAsGrant):
    """Where the grant's events and links live: the agent's workspace, else its conversation's."""
    if grant.agent_id:
        return grant.agent.workspace
    session = grant.login_session or getattr(grant.turn, "chat_session", None)
    return session.workspace if session is not None else None


def approve(grant: ActAsGrant, person, scope: str) -> ActAsGrant:
    """The person approved, AFTER the passkey assertion made for this request (the caller
    verifies it). Starts the 30 minutes. Raises Refused."""
    if scope not in ActAsGrant.GRANTABLE:
        raise Refused("grant read or write", status=422)
    if scope == ActAsGrant.WRITE and grant.requested_scope == ActAsGrant.READ:
        raise Refused("the agent asked only to read; it cannot be given write", status=422)
    now = timezone.now()
    with transaction.atomic():
        row = ActAsGrant.objects.select_for_update(of=("self",)).select_related("turn", "person", "agent").get(pk=grant.pk)
        if row.person_id != person.pk:
            raise Refused("this request is not yours to approve", status=404)
        if status_of(row, now=now) != ActAsGrant.PENDING:
            raise Refused(f"this request is {status_of(row, now=now)}; the agent has to ask again",
                          status=409)
        if (why := unreviewed_write_refusal(row.turn, scope, person=row.person)):
            raise Refused(why, status=422)
        row.status, row.scope = ActAsGrant.APPROVED, scope
        row.approved_at = row.decided_at = now
        row.expires_at = now + LIFETIME
        row.save(update_fields=["status", "scope", "approved_at", "decided_at", "expires_at"])
    _event(row, "act_as.approved", scope=scope)
    return row


def decline(grant: ActAsGrant, person) -> ActAsGrant:
    if grant.person_id != person.pk:
        raise Refused("this request is not yours to decline", status=404)
    now = timezone.now()
    changed = ActAsGrant.objects.filter(pk=grant.pk, status=ActAsGrant.PENDING).update(
        status=ActAsGrant.DECLINED, decided_at=now)
    grant.refresh_from_db()
    if changed:
        _event(grant, "act_as.declined")
    return grant


def lapse(grant: ActAsGrant) -> ActAsGrant:
    """A waiting request nobody can approve any more (its approval expired): expired now."""
    changed = ActAsGrant.objects.filter(pk=grant.pk, status=ActAsGrant.PENDING).update(status=ActAsGrant.EXPIRED)
    grant.refresh_from_db()
    if changed:
        _event(grant, "act_as.expired")
    return grant


def stop(grant: ActAsGrant, *, by: str) -> ActAsGrant:
    """End it now — a waiting request or a live approval. `by`: "agent" | "person"."""
    now = timezone.now()
    changed = (ActAsGrant.objects.filter(pk=grant.pk, status__in=(ActAsGrant.PENDING, ActAsGrant.APPROVED))
               .update(status=ActAsGrant.STOPPED, stopped_at=now, stopped_by=by))
    grant.refresh_from_db()
    if changed:
        _event(grant, "act_as.stopped", stopped_by=by)
    return grant


def token_ready(grant: ActAsGrant) -> bool:
    """A live approval whose token nobody has collected yet."""
    return not grant.token_hash and status_of(grant) == ActAsGrant.APPROVED


#: `Turn.origin_ref` key: the requests an approval's message names (`approvals.act_as_news`), and only that message's
#: own turn carries it: one that carries on after a cut does not.
NEWS_OF = "act_as_requests"


def news_is_over(turn) -> str | None:
    """Why `turn`, queued to say an act-as request was approved, is not worth running any more: the permission was
    stopped, ran out or was collected before it started. None while one it names still waits, and for any other turn."""
    # Only a message canopy wrote (the server's own mark): a caller's copy of the key says nothing.
    if who.written_by(turn) != who.BY_CANOPY or not (named := turn.origin_ref.get(NEWS_OF)):
        return None
    grants = list(ActAsGrant.objects.select_related("person", "turn").filter(pk__in=named))
    if any(token_ready(g) for g in grants):
        return None
    how = "; ".join(f"{g.pk}: {'its token was collected' if g.token_hash else status_of(g)}" for g in grants)
    return f"not run: the act-as permission it was about no longer waits to be collected ({how or 'deleted'})"


#: What `canopy act-as` sends on every call, since its first release: the command line's `X-Canopy-Client` AND this
#: exact `Accept`. `canopy api <address>`, the same program with the same client header, sends no `Accept`.
_CANOPY_CLI, _ACT_AS_ACCEPT = "canopy-cli/", "application/json"


def collects_by_reading(request) -> bool:
    """Whether a status read still hands this caller the token: only the canopy command line's own `act-as` command,
    over REST. Its releases before `POST …/{id}/collect` store the token the read returns, so none is lost there;
    `canopy api` only prints what it reads. It decides nothing about access (the caller already may collect). Goes
    away once the releases in use collect."""
    if getattr(request, "via_mcp", False):
        return False
    return ((request.META.get("HTTP_X_CANOPY_CLIENT") or "").startswith(_CANOPY_CLI)
            and request.META.get("HTTP_ACCEPT") == _ACT_AS_ACCEPT)


def _working_turn(user, credential: dict | None) -> list[Turn]:
    """Every turn a request may be made in, whoever started it (`agent_turn` knows only one that does a person's
    work), with the messages typed into it while it ran. A laptop's login is its session's: a message only queued
    there is not what the agent is working on, so what runs, and the newest that ever started, count too."""
    cred = credential or {}
    session_id = None
    if kinds.kind_of(cred) is kinds.KINDS[kinds.CALLER_TOKEN]:  # a chat with no agent
        found = [Turn.objects.filter(pk=cred.get("turn_id")).first()]
    else:
        turn, session_id = turn_asker.serving(user, credential) or (None, None)
        found = [turn]
    if session_id is not None:
        found += [turn_asker.newest_turn(session_id, besides=Q(status=Turn.QUEUED)),
                  *Turn.objects.filter(chat_session_id=session_id, status__in=EXECUTING)]
    hosts = {t.rides_turn_id or t.pk for t in found if t is not None}
    return list(Turn.objects.filter(Q(pk__in=hosts) | Q(rides_turn_id__in=hosts)))


def _news_of(turn: Turn, grant: ActAsGrant) -> bool:
    """Canopy's own message that `grant`, asked for by a chat with no agent, was approved."""
    return (grant.agent_id is None and who.written_by(turn) == who.BY_CANOPY
            and str(grant.pk) in (turn.origin_ref.get(NEWS_OF) or ()))


def asked_under_review(grant: ActAsGrant) -> bool:
    """Whether the turn that asked was reviewed: as it was when it asked, or as it is now (a turn put back in the
    queue is given its mode again). Only one that was unreviewed throughout is not."""
    return (grant.asked_in_mode or AUTO) != AUTO or grant.turn.turn_mode != AUTO


def person_wrote(turn: Turn, person) -> bool:
    """Whether `person` themselves, verified, wrote the message `turn` answers: not another agent, a colleague, a
    schedule, an agent's report, canopy moving the conversation or carrying on after a cut, or mail that others'
    messages were folded into (`mail_coalesce`)."""
    ref = turn.origin_ref if isinstance(turn.origin_ref, dict) else {}
    return (turn.initiator_kind == who.USER and turn.initiator_user_id == person.pk and is_verified(turn)
            and who.written_by(turn) is None and turn.origin != Turn.ORIGIN_CANOPY_SCHEDULER
            and not repeat.canopy_carried(turn) and not ref.get("coalesced_messages"))


def collect_refusal(user, credential: dict | None, grant: ActAsGrant) -> str | None:
    """Why the turn collecting now may not have `grant`'s token, or None: a write asked for by a reviewed turn is
    handed only to a reviewed one, or to one whose every message the grant's own person wrote. A chat with no agent
    has no review, so there canopy's own message about this request does as well."""
    if grant.scope != ActAsGrant.WRITE or not asked_under_review(grant):
        return None
    turns = _working_turn(user, credential)
    if turns and (all(t.turn_mode == MANUAL for t in turns)
                  or all(person_wrote(t, grant.person) or _news_of(t, grant) for t in turns)):
        return None
    return ("this turn runs unreviewed (auto) and is not only that person's own message, so it may not collect a write "
            "permission a reviewed turn asked for. The token still waits: collect it in the turn their next message "
            "starts")


def collect_token(grant: ActAsGrant) -> str | None:
    """The token, the FIRST time the agent collects a live approval's; None ever after. Only
    its hash is stored."""
    with transaction.atomic():
        row = (ActAsGrant.objects.select_for_update(of=("self",)).select_related("turn", "person")
               .get(pk=grant.pk))
        if row.token_hash or dead_reason(row) is not None:
            return None
        raw = PREFIX + secrets.token_urlsafe(32)
        row.token_hash, row.token_issued_at = hash_token(raw), timezone.now()
        row.save(update_fields=["token_hash", "token_issued_at"])
    grant.token_hash, grant.token_issued_at = row.token_hash, row.token_issued_at
    return raw


# --- the token ---------------------------------------------------------------------------------


def resolve(raw: str) -> tuple[ActAsGrant | None, str]:
    """The live grant behind a raw token, or (None, why not). Re-checked on every request."""
    if not raw or not raw.startswith(PREFIX):
        return None, "not an act-as-you token"
    grant = (ActAsGrant.objects.select_related("person", "agent", "turn")
             .filter(token_hash=hash_token(raw)).first())
    if grant is None:
        return None, "no such act-as-you permission"
    return _live(grant)


def live_by_id(grant_id) -> tuple[ActAsGrant | None, str]:
    """The same check, for the grant an in-process MCP request names (its token was
    resolved by the MCP server a moment earlier)."""
    grant = (ActAsGrant.objects.select_related("person", "agent", "turn")
             .filter(pk=grant_id, token_hash__isnull=False).first()) if grant_id else None
    if grant is None:
        return None, "no such act-as-you permission"
    return _live(grant)


def _live(grant: ActAsGrant) -> tuple[ActAsGrant | None, str]:
    why = dead_reason(grant)
    if why is not None:
        settle(grant)
        return None, why
    return grant, ""


def credential(grant: ActAsGrant) -> dict:
    """What a request made with the token records as its credential — every audit trail
    that names a credential (settings changes, turn provenance) then reads "<agent> as
    <person>"."""
    return {"type": kinds.ACT_AS, "id": str(grant.pk), "label": attribution(grant),
            "turn_id": str(grant.turn_id), "act_as_grant": str(grant.pk),
            "acting_agent": grant.agent.slug if grant.agent_id else "", "act_as_scope": grant.scope}


def attribution(grant: ActAsGrant) -> str:
    return f"{actor(grant)} as {grant.person.email}"


def touch(grant: ActAsGrant) -> None:
    now = timezone.now()
    if grant.last_used_at is None or now - grant.last_used_at > dt.timedelta(seconds=60):
        ActAsGrant.objects.filter(pk=grant.pk).update(last_used_at=now)


# --- the record ---------------------------------------------------------------------------------


def _event(grant: ActAsGrant, kind: str, **extra) -> None:
    """One event per transition on the agent's workspace, for its admins: agent, person,
    turn and scope — never the reason, which is the person's. Never raises."""
    verb = {"act_as.requested": "asked to act as", "act_as.approved": "may act as",
            "act_as.declined": "was declined acting as", "act_as.stopped": "stopped acting as",
            "act_as.expired": "no longer acts as"}[kind]
    scope = extra.get("scope") or grant.scope or extra.get("requested_scope") or ""
    try:
        events.record([{
            "source": "harness.act_as",
            "kind": kind,
            "level": "info",
            "key": f"{grant.pk}:{kind}",
            "summary": f"{actor(grant)} {verb} {grant.person.email} on canopy"
                       + (f" ({scope})" if scope else ""),
            "payload": {"agent": actor(grant), "person": grant.person.email,
                        "turn": str(grant.turn_id), "grant": str(grant.pk),
                        "scope": grant.scope, "requested_scope": grant.requested_scope, **extra},
        }], workspace=workspace_of(grant))
    except Exception:  # noqa: BLE001 — the record must not undo the transition
        logger.exception("act-as: could not record %s for %s", kind, grant.pk)

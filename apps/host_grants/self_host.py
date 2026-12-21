"""canopy-web as a HOST: agents on canopy's own pages call canopy's own MCP as the visitor.

Host grant contract v1 (`docs/architecture/host-grant-contract.md`) has two
sides, and canopy-web already plays the consumer: it redeems a host's ID-JAG
(`host_grants.py`) and calls the host's MCP through its gateway
(`host_gateway.py`). Nothing in the contract assumes the host is not canopy, so
canopy-web plays the HOST as well, for exactly one client — itself — and one
resource — its own `/api/mcp/`. The pieces are the SDK's (`canopy_sdk.host`,
`canopy_sdk.django` stores), configured here:

* **An authorization server for the jwt-bearer grant only.** `GrantHandler` at
  `{base}/oauth/token`, accepting ONLY canopy's own client id, authenticated by
  `private_key_jwt` against canopy's own published client keys, DPoP-bound.
  RFC 8414 / RFC 9728 documents from `authorization_server_metadata` /
  `protected_resource_metadata`; the signing key's public half at
  `{base}/oauth/host/jwks.json`.
* **The resource side.** `ResourceVerifier` behind the SDK's `DPoPGate` in front
  of `/api/mcp/` (`apps/mcp/delegation.py`). A delegated token is an ADDITIONAL
  credential there: PATs and caller tokens are untouched. It runs tools AS the
  visitor (their own ACL, the same service functions a PAT reaches) and only the
  tools its scopes map to (`SCOPE_TOOLS`).
* **The issuer side.** When canopy's own widget mints its token
  (`POST /api/embed/token`), and the page it is on is registered in
  `PAGE_SCOPES`, canopy signs an ID-JAG for that page's scopes and redeems it
  through the NORMAL consumer path (`host_grants.redeem`): the ID-JAG is checked
  against the host site's registered keys, the token endpoint is
  discovered from metadata, the grant is POSTed with a real client assertion
  and DPoP proof, and the host half verifies all of it — no step skipped.

**In-process, not over the network.** The documents and the token endpoint a
request to canopy's OWN URLs would reach are answered by `loopback_get` /
`loopback_post`, which `outbound.py` and `jwks.py` consult before going out. The
same functions serve the public views, so this is not a second implementation
of anything — it is the same handler without the round trip through the load
balancer. The gateway's MCP
call is still real HTTP to `{base}/api/mcp/`, through the real gate.

**Pages, and why the browser names one.** canopy's pages are a single-page app:
the server never renders a route, so it cannot observe which one is on screen,
and a server-signed page token (the SDK's SIGNED mode, `PageTokens`) would only
sign whatever the browser asked for. So canopy uses the SDK's KEY mode
(`canopy_sdk.host.PageRegistry`): the widget names a page KEY, and everything
that matters is decided here: an unregistered key gets
no grant; a registered one gets the scopes this registry says, never scopes the
browser sent; every scope is read-only; the tools run as the visitor, so they
reach no more than the visitor's own ACL already does. A browser that names the
wrong page picks among read-only views of its own data, nothing more. Don't
narrow each call to the page's declared `backing_tool`: page state is written by
that same browser, so it cannot bound a page that lies — the read-only scopes do.

**Probed like any other host.** `/oauth/probe` is the SDK's `ProbeHandler` for
canopy's own client only: a real ID-JAG for the dedicated `canopy-probe` user
(`CANOPY_HOST_PROBE_USERNAME`; no membership, so `list_fleet_tasks` reads nothing),
which `live_probe.py` redeems and uses exactly as it does for a host site.

**Off until configured.** Needs `CANOPY_HOST_SIGNING_KEY` (RSA-4096, or legacy Ed25519 or P-256, PEM;
"PLACEHOLDER" reads as unset; dev and tests generate one per process) AND
canopy's client keys (`client_identity.configured()`), and a grant is issued only
for the host site whose `host_issuer` / `host_mcp_resource` name THIS
deployment and that shows its panel on canopy's own pages.
"""
from __future__ import annotations

import logging
import threading

from canopy_sdk import contract, fetch
from canopy_sdk import site as wire
from canopy_sdk.host import (
    ClientKeyResolver,
    GrantHandler,
    GrantRefused,
    HostConfig,
    HostNotConfigured,
    PageRegistry,
    ProbeDisabled,
    ProbeHandler,
    ProbeIdentity,
    ResourceVerifier,
    authorization_server_metadata,
    issue_id_jag,
    protected_resource_metadata,
)
from canopy_sdk.keys import generate_private_key
from cryptography.hazmat.primitives import serialization
from django.conf import settings

from . import client_identity

log = logging.getLogger(__name__)

#: What each scope unlocks at canopy's own MCP — THE only place a delegated
#: token's reach is decided. Read-only, except the scopes in `WRITABLE_SCOPES`.
SCOPE_TOOLS: dict[str, tuple[str, ...]] = {
    "tasks:read": ("list_fleet_tasks",),
    "skills:read": ("skill_history", "skill_revision_diff"),
    # /supervisor's Waiting on you and alerts: the person's own lists, across every
    # workspace they are in. Reads only; deciding a task or an alert stays theirs.
    "supervisor:read": ("list_my_tasks", "list_alerts"),
    # The close review (/ide, /supervisor). The one
    # write, `close_proposed_sessions`, is app-only: the agent proposes, and only
    # the review View's button — the person's click — closes.
    "sessions:close": ("propose_session_closes", "close_proposed_sessions"),
}

#: The scopes that may write, each one decided on purpose. `sessions:close`:
#: the panel on /ide and /supervisor may close sessions the person confirms in the review View.
WRITABLE_SCOPES: frozenset[str] = frozenset({"sessions:close"})

#: Page key → the scopes a visitor on that page grants. Keys are what the
#: widget sends (`frontend/src/widget/grantPage.ts` derives them from the
#: route); every page here declares its selection with `usePageState` and a
#: `backing_tool` among its scope's tools — a hint that tells the agent where to
#: read the rows on screen. What a grant reaches is its scopes' tools, here.
PAGE_SCOPES: dict[str, tuple[str, ...]] = {
    "agent.tasks": ("tasks:read",),               # /w/:ws/agents/:slug/tasks — list_fleet_tasks
    "agent.skill_history": ("skills:read",),      # /w/:ws/agents/:slug/skills/history — skill_history
    "ide": ("sessions:close",),                   # /ide, /ide/:id — page_reviewCloseCandidates
    # /supervisor — the feed (page_reviewCloseCandidates), Waiting on you, the Runners screen's alerts
    "supervisor": ("sessions:close", "supervisor:read"),
}

#: The SDK's key-mode registry over the two maps above. Built at import, so a
#: page naming a scope canopy does not offer — or a write scope not declared in
#: `WRITABLE_SCOPES` — fails at startup rather than as a grant that silently carries nothing.
PAGES = PageRegistry(PAGE_SCOPES, scope_tools=SCOPE_TOOLS, writable_scopes=WRITABLE_SCOPES)

_lock = threading.Lock()
_ephemeral: dict[str, object] = {}


# --- identity ---------------------------------------------------------------------


def issuer() -> str:
    """This deployment's issuer: its public base URL."""
    return client_identity.public_base()


def resource() -> str:
    """canopy's own MCP server, as its RFC 9728 `resource`."""
    return f"{issuer()}/api/mcp/"


def token_endpoint() -> str:
    return f"{issuer()}/oauth/token"


def probe_endpoint() -> str:
    """canopy's live probe of its OWN host half (`canopy_sdk.host.ProbeHandler`)."""
    return f"{issuer()}/oauth/probe"


#: canopy-web's own probe: the one read-only call the live probe makes as the
#: dedicated probe user, and a tool outside that scope the MCP must refuse.
#:
#: `list_fleet_tasks` (tasks across the fleet, `tasks:read`, page `agent.tasks`):
#: cheap, every argument is optional (it passes `limit: 1`), and it is
#: scoped by the caller's workspace memberships (`apps.agents.gates.listed_agent_workspaces`),
#: so for the membershipless probe user it is a real query that returns
#: nothing. It was `list_items` until items became tasks (2026-10), and
#: `list_insights` before the Insights feed was retired.
#: The denied tool is `skill_history`: a real, read-only tool in ANOTHER page's
#: scope (`skills:read`), so the refusal proves scope separation between two
#: granted scopes, not merely that an unknown name is unknown.
PROBE_SCOPE = "tasks:read"
PROBE_TOOL = "list_fleet_tasks"
PROBE_DENIED_TOOL = "skill_history"
PROBE_PAGE = "agent.tasks"


def probe_user():
    """The dedicated probe user (`CANOPY_HOST_PROBE_USERNAME`, created by
    `tokens/0026_probe_user`), or None — which turns the probe off. It must be
    active, and it holds no membership, so `list_fleet_tasks` runs as a real user
    and returns nothing: the call is meaningful (the whole chain ran, as that
    user, within its scope) without the probe reading anyone's data."""
    from django.contrib.auth import get_user_model

    username = (getattr(settings, "CANOPY_HOST_PROBE_USERNAME", "") or "").strip()
    if not username:
        return None
    return get_user_model().objects.filter(username=username, is_active=True).first()


def probe_identity() -> ProbeIdentity | None:
    user = probe_user()
    if user is None:
        return None
    return ProbeIdentity(endpoint=probe_endpoint(), subject=str(user.pk), scope=PROBE_SCOPE,
                         tool=PROBE_TOOL, arguments={"limit": 1}, denied_tool=PROBE_DENIED_TOOL,
                         page=PROBE_PAGE)


def jwks_url() -> str:
    """Where the HOST signing key's public half is published — what the
    `canopy-web` host site's `jwks_url` names. Distinct from
    `/oauth/jwks.json`, which is canopy's CLIENT key."""
    return f"{issuer()}/oauth/host/jwks.json"


def _signing_key():
    pem = (getattr(settings, "CANOPY_HOST_SIGNING_KEY", "") or "").strip()
    if pem and pem != "PLACEHOLDER":
        return client_identity.parse_pem(pem)  # cached: an RSA-4096 parse is ~200 ms
    if not getattr(settings, "CANOPY_OAUTH_EPHEMERAL_KEYS", False):
        return None
    with _lock:
        if "host" not in _ephemeral:
            _ephemeral["host"] = generate_private_key()  # RSA-4096, PS256
        return _ephemeral["host"]


def configured() -> bool:
    """Whether canopy-web can act as a host at all: its host signing key AND its
    client keys (the only client it grants to is itself)."""
    try:
        return _signing_key() is not None and client_identity.configured()
    except Exception:  # noqa: BLE001 - a malformed key is "not configured", loudly in config()
        log.warning("CANOPY_HOST_SIGNING_KEY could not be read", exc_info=True)
        return False


def config(*, with_probe: bool = False) -> HostConfig:
    """The SDK's `HostConfig` for canopy-web-as-host. Raises `HostNotConfigured`.

    `with_probe` looks the probe user up (a database read), so only the probe
    endpoint and the metadata ask for it: the DPoP gate builds its verifier
    from here in ASYNC context, where a query is not allowed."""
    key = _signing_key()
    if key is None:
        raise HostNotConfigured("CANOPY_HOST_SIGNING_KEY is not set")
    if not client_identity.configured():
        raise HostNotConfigured("canopy has no OAuth client keys, and it is the only client")
    return HostConfig(
        signing_key=key,
        canopy_base_url=issuer(),
        app_name="canopy-web",
        issuer=issuer(),
        resource=resource(),
        token_endpoint=token_endpoint(),
        canopy_client_id=client_identity.client_id(),
        scope_tools=SCOPE_TOOLS,
        probe=probe_identity() if with_probe else None,
        retired_keys=_retired_public(),
        accepted_algorithms=getattr(settings, "CANOPY_ACCEPTED_JWS_ALGORITHMS", None) or None,
    )


def _retired_public() -> tuple[str, ...]:
    """`CANOPY_HOST_RETIRED_PUBLIC_KEYS`: the public halves a rotation retired, kept
    verifiable (and published) for the ID-JAGs signed just before it."""
    raw = getattr(settings, "CANOPY_HOST_RETIRED_PUBLIC_KEYS", "") or ""
    out = []
    for pem in (p.strip() for p in raw.split("|")):
        if not pem or pem == "PLACEHOLDER":
            continue
        try:
            serialization.load_pem_public_key(pem.encode())
        except ValueError:
            # An unreadable retired key must not take the live key's JWKS down with it:
            # the SDK raises on one, which would make /oauth/host/jwks.json a 500.
            log.warning("CANOPY_HOST_RETIRED_PUBLIC_KEYS: skipping an entry that is not a PEM public key")
            continue
        out.append(pem)
    return tuple(out)


def site_document() -> str:
    """canopy-web's own signed `site.json` — the document every host publishes
    beside its keys (`canopy_sdk.site`), so the `canopy-web` host site is
    filled and refreshed the one way any site is: "Fill from the site's own
    documents". Its facts come from this deployment's own address, so a move to
    a new domain is a re-fill, not four URLs retyped. Raises `HostNotConfigured`."""
    cfg = config()
    pages = [{"key": key, "title": "", "scopes": list(scopes)}
             for key, scopes in PAGE_SCOPES.items()]
    return wire.sign_site_document(cfg.signing_key, wire.site_document(
        cfg.app_name, pages=pages,
        site={"origins": [issuer()], "jwks_url": jwks_url(), "issuer": issuer(),
              "mcp_resource": resource()}))


def is_self_site(app) -> bool:
    """Whether this host site's grant settings name THIS deployment."""
    return bool(app is not None and app.issues_host_grants()
                and contract.normalize_url(app.host_issuer) == contract.normalize_url(issuer())
                and contract.normalize_url(app.host_mcp_resource) == contract.normalize_url(resource()))


# --- the host half ------------------------------------------------------------------


def subject_active(subject: str) -> bool:
    """A grant's subject is the visitor's canopy user id; it must still be an
    active account. (What they may SEE is their own ACL, applied by each tool.)"""
    from django.contrib.auth import get_user_model

    try:
        return get_user_model().objects.filter(pk=int(subject), is_active=True).exists()
    except (TypeError, ValueError):
        return False


def _own_client_document(url: str) -> dict:
    """canopy's client metadata and JWKS, as the host half fetches them to
    authenticate the client — answered from the same functions the public
    `/oauth/client.json` and `/oauth/jwks.json` views serve."""
    if url == client_identity.client_id():
        return client_identity.client_metadata()
    if url == client_identity.jwks_uri():
        return client_identity.published_jwks()
    raise fetch.FetchError("canopy-web grants only to canopy's own client")


def grant_handler() -> GrantHandler:
    from canopy_sdk.django.stores import DjangoJtiStore, DjangoTokenStore

    return GrantHandler(
        config(), jti_store=DjangoJtiStore(), token_store=DjangoTokenStore(),
        client_keys=ClientKeyResolver(fetch_json=_own_client_document),
        subject_active=subject_active,
    )


def resource_verifier() -> ResourceVerifier:
    from canopy_sdk.django.stores import DjangoJtiStore, DjangoTokenStore

    return ResourceVerifier(config(), token_store=DjangoTokenStore(), replay_store=DjangoJtiStore(),
                            subject_active=subject_active)


def handle_token_request(form, dpop: str | None) -> tuple[int, dict, dict]:
    """The token endpoint: `(status, body, headers)`. Never logs the form."""
    try:
        handler = grant_handler()
    except HostNotConfigured:
        refused = GrantRefused("unsupported_grant_type", "This server does not accept the jwt-bearer grant.")
        return refused.status, refused.body(), refused.headers()
    try:
        result = handler.handle(form, dpop)
    except GrantRefused as refused:
        return refused.status, refused.body(), refused.headers()
    return 200, result.body(), result.headers()


def probe_handler() -> ProbeHandler:
    from canopy_sdk.django.stores import DjangoJtiStore

    return ProbeHandler(config(with_probe=True), jti_store=DjangoJtiStore(),
                        client_keys=ClientKeyResolver(fetch_json=_own_client_document),
                        subject_active=subject_active)


def handle_probe_request(form, dpop: str | None) -> tuple[int, dict, dict]:
    """The probe endpoint: `(status, body, headers)`. 404 while no probe user
    exists (or canopy is not a host). Never logs the form."""
    no_store = {"Cache-Control": "no-store", "Pragma": "no-cache"}
    try:
        result = probe_handler().handle(form, dpop)
    except (ProbeDisabled, HostNotConfigured):
        return 404, {"error": "not_found", "error_description": "No probe is configured here."}, no_store
    except GrantRefused as refused:
        return refused.status, refused.body(), refused.headers()
    return 200, result.body(), result.headers()


def as_metadata() -> dict:
    return authorization_server_metadata(config(with_probe=True))


def pr_metadata() -> dict:
    return protected_resource_metadata(config())


# --- loopback: a request to canopy's own URLs, answered by canopy ------------------


def _loopback_urls() -> set[str]:
    return {contract.normalize_url(u) for u in (
        contract.metadata_url(issuer()), contract.protected_resource_metadata_url(resource()),
        jwks_url(), token_endpoint(), probe_endpoint())}


def is_loopback_url(url: str) -> bool:
    """Whether a request to `url` is answered in-process. The MCP resource is
    deliberately NOT one: the gateway's call to it is real HTTP."""
    return configured() and contract.normalize_url(url) in _loopback_urls()


def loopback_get(url: str) -> dict | None:
    """The document at `url` if it is one of canopy-web's own host documents,
    else None (go out as usual)."""
    if not configured():
        return None
    target = contract.normalize_url(url)
    if target == contract.normalize_url(contract.metadata_url(issuer())):
        return as_metadata()
    if target == contract.normalize_url(contract.protected_resource_metadata_url(resource())):
        return pr_metadata()
    if target == contract.normalize_url(jwks_url()):
        return config().jwks()
    return None


def site_document_urls() -> set[str]:
    """Where canopy's own `site.json` is served: beside its host keys, and at the
    root's `/.well-known/canopy-site.json`."""
    return {contract.normalize_url(u) for u in (
        wire.site_document_url(jwks_url()), f"{issuer()}{wire.WELL_KNOWN_PATH}")}


def loopback_site_document(url: str) -> str | None:
    """canopy's own signed `site.json` if `url` is where it is served, else None
    (go out as usual) — the `loopback_get` of a document that is a token, not JSON."""
    if not configured() or contract.normalize_url(url) not in site_document_urls():
        return None
    return site_document()


def loopback_post(url: str, data, headers) -> tuple[int, dict, dict] | None:
    """The token (or probe) endpoint's answer if `url` is canopy-web's own, else None."""
    if not configured():
        return None
    target = contract.normalize_url(url)
    dpop = (headers or {}).get(contract.DPOP_HEADER)
    if target == contract.normalize_url(token_endpoint()):
        return handle_token_request(dict(data), dpop)
    if target == contract.normalize_url(probe_endpoint()):
        return handle_probe_request(dict(data), dpop)
    return None


# --- the issuer side: a grant for a visitor on one of canopy's pages ----------------


def scopes_for_page(page: str) -> tuple[str, ...]:
    return PAGES.scopes_for(page)


def grant_for_visitor(app, user, page: str):
    """Issue and redeem a grant for `user` on `page`, if this site and page get
    one. Returns the `HostGrant`, or None. Never raises: no grant is a working
    panel (the agent simply cannot act as the visitor on canopy). The panel asks
    for one only once the person has sent from it (`POST /api/embed/token`'s
    `grant`), never on load."""
    from . import host_grants

    scopes = scopes_for_page(page)
    if not scopes or user is None or not getattr(user, "is_authenticated", False):
        return None
    if not is_self_site(app) or not configured():
        return None
    subject = str(user.pk)
    try:
        id_jag = issue_id_jag(config(), subject, scopes)
        grant = host_grants.redeem(app, id_jag, subject=subject, user=user)
    except host_grants.HostGrantError as exc:
        host_grants.record_outcome(app, ok=False, subject=subject, code=exc.code, detail=exc.message)
        return None
    except Exception as exc:  # noqa: BLE001 - never fail the mint; the type only, never a token
        log.warning("canopy-web could not grant itself access for user %s: %s", user.pk, type(exc).__name__)
        host_grants.record_outcome(app, ok=False, subject=subject, code="error", detail=type(exc).__name__)
        return None
    host_grants.record_outcome(app, ok=True, subject=subject, scope=grant.scope)
    _index_views(app, scopes)
    return grant


def _index_views(app, scopes) -> None:
    """Put this page's MCP Apps Views in the site's UI index now.

    The index otherwise fills only from a gateway listing, and an owner's turn
    never lists: it calls canopy's MCP on the agent's own login (path D). Its
    first `propose_session_closes` would then render as a plain tool result.
    The tools are canopy's own, so their `_meta` is known here without a call."""
    from apps.mcp_apps_host import mcp_apps
    from apps.mcp_apps_host.mcp_apps import VIEW_TOOL_META

    tools = [(name, meta) for scope in scopes for name in SCOPE_TOOLS.get(scope, ())
             if (meta := VIEW_TOOL_META.get(name))]
    if tools:
        mcp_apps.record_tools(app.pk, tools)


def _reset_for_tests() -> None:
    with _lock:
        _ephemeral.clear()

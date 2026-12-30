"""`/api/workspaces/{slug}/host-sites` — connecting a site to canopy.

Mounted on the workspaces prefix rather than under `/api/tokens` because this
is a tenant-admin surface and shares its shape with the others there (members,
invites, the shared vault): `{slug}` in the path, owner-only, 404 before 403 so
a non-member cannot probe which workspaces exist.

The domain rules live in `embed_apps.py`, not here. This module is the HTTP
edge — statuses and serialisation.
"""

from __future__ import annotations

from typing import Literal

from django.http import HttpRequest
from ninja import Field, Router, Schema, Status
from ninja.errors import HttpError

from apps.api.auth import session_auth
from apps.api.route_gates import gate
from apps.passkeys import stepup
from apps.tokens.models import AppCredential, EmbedAuditLog

from . import embed_apps
from .audit import record as audit
from .site_fields import described

host_sites_router = Router(auth=session_auth, tags=["host sites"])

#: `bad_*` is the caller's input; `not_owner` is authorisation; a name clash is
#: a conflict. Mapped once so a new refusal cannot pick its own status.
_STATUS = {
    "not_found": 404,
    "not_owner": 403,
    "not_configured": 409,
    "duplicate_name": 409,
    "bad_name": 422,
    "bad_origin": 422,
    "bad_key": 422,
    "bad_jwks_url": 422,
    "bad_host_url": 422,
    "bad_reply_mode": 422,
    "already_shown": 409,
    "unknown_agent": 422,
}


class ConnectedAgentOut(Schema):
    slug: str
    name: str


class LiveProbeOut(Schema):
    """canopy's last live probe of this site: a real grant for the site's
    dedicated probe user, redeemed and used the way a visitor's turn uses one."""

    #: When it last ran; null if it never has.
    at: str | None
    #: true = every step passed; false = a step failed; null = no verdict (the
    #: site offers no probe, or it has not run yet).
    ok: bool | None
    #: The first step that failed, or why there was no verdict. Blank on a pass.
    step: str
    step_label: str
    #: Why, in words. Never contains a credential.
    reason: str


class TrafficHealthOut(Schema):
    """What real visitors' traffic says about this site."""

    #: The last time canopy redeemed a visitor's grant from this site.
    last_redeemed_at: str | None
    #: The last time an agent's call into this site, as a visitor, succeeded.
    last_site_call_at: str | None
    #: Refusals seen in the last 24 hours: refused redemptions (one per reason)
    #: plus refused calls.
    refusals_24h: int


class HostSiteOut(Schema):
    """A site connected to canopy.

    A site has no secret: it proves itself by signing (`jwks_url` or
    `public_keys`), so there is nothing here to protect or rotate.
    """

    id: int
    name: str
    origins: list[str]
    agents: list[ConnectedAgentOut]
    #: The agent the site's panel opens on when neither the page nor the visitor
    #: chose one; blank when it has none. Always one of `agents`.
    default_agent: str = ""
    #: Registered PEM public keys. Returned in full — they are public by
    #: definition, and showing only a count would leave an operator unable to
    #: tell which key they are about to retire.
    public_keys: list[str]
    signs_assertions: bool
    #: Where the site publishes its keys, if it does. `signs_assertions` is
    #: true for either way — a published JWKS or a pasted key.
    jwks_url: str
    #: The site's OAuth issuer (RFC 8414) and MCP resource (RFC 9728), when it
    #: grants canopy access to its tools as the visitor (host grant contract
    #: v1). Both blank = it does not, and an agent cannot act for a visitor there.
    host_issuer: str
    host_mcp_resource: str
    #: Both are set, so arrivals carrying an `id_jag` are redeemed.
    issues_host_grants: bool
    # What the host last required of its visitors' runners — display only; the
    # signed claim is the authority.
    runner_requirements: list[str]
    shows_on_canopy_pages: bool
    #: canopy trusts this site's signed `email_verified: true` as a contact's HCP
    #: identity. Only a canopy superuser sets it; changing the site's keys clears it.
    asserts_verified_email: bool = False
    #: How many contact tokens the site may mint a minute; null = the deployment's
    #: default. Only a canopy superuser sets it.
    contact_token_issuer_limit: int | None = None
    #: The site may call Claude on canopy's subscriptions (`/api/sites/anthropic`). Only a
    #: canopy superuser sets it; changing the site's keys clears it.
    may_call_claude: bool = False
    #: The caller is a canopy superuser, so may change `may_call_claude`.
    can_set_may_call_claude: bool = False
    #: Where canopy POSTs the agent's replies in this site's contacts' conversations
    #: (reply push, for a site that relays them over its own channel); null = none.
    reply_webhook_url: str | None = None
    #: Who set `reply_webhook_url` (their email); null when no one has, or the account is gone.
    #: With none set, canopy uses the webhook the site declares in its `site.json`, when it
    #: adopts it (`SiteNeedsOut.reply_push`).
    reply_webhook_set_by: str | None = None
    #: `final`: one post when a turn ends; `stream`: each piece of prose as it lands.
    reply_mode: str = "final"
    created_at: str
    last_used_at: str | None
    revoked: bool
    live_probe: LiveProbeOut
    traffic: TrafficHealthOut


#: What each field is for, said once for connecting and for changing a site. `described` leads with the page's label.
_KEYS_URL = described("jwks_url", "The public https address where the site publishes its public signing keys (a JWKS). "
                                  "Every site needs this or a Public key.")
_PUBLIC_KEYS = described("public_keys", "PEM public keys, for a site with no Signing keys URL. Never a private key.")
_SITE_URLS = described("origins", "Addresses whose pages may show the agent panel: scheme, host and port, no path. "
                                  "Only for a site that shows agents.")
_AGENTS = described("agents", "Agents of this workspace the panel may offer, by slug. Only for a site that shows agents.")
_ISSUER = described("host_issuer", "The site's OAuth issuer (RFC 8414). Only for a site that lets agents use its tools "
                                   "as the visitor; needs the MCP server too.")
_MCP_SERVER = described("host_mcp_resource", "The address of the site's MCP server (RFC 9728 `resource`). Needs the "
                                             "Sign-in issuer too.")
_SHOW_HERE = described("show_on_canopy_pages", "Adds canopy's own address to the Site URLs. One site at a time.")
_DEFAULT_AGENT = described("default_agent", "The agent the panel opens on: one of the agents it may offer, or blank.")


class ConnectIn(Schema):
    """In the page's order. A site that only reports for a product needs a name and its signing keys, nothing else."""

    name: str = Field(description=described(
        "name", "Letters, digits, hyphens and underscores. The site signs with it and passes it to `canopy.init`."))
    jwks_url: str = Field("", description=_KEYS_URL)
    public_keys: list[str] = Field([], description=_PUBLIC_KEYS)
    origins: list[str] = Field([], description=_SITE_URLS)
    agents: list[str] = Field([], description=_AGENTS)
    show_on_canopy_pages: bool = Field(False, description=_SHOW_HERE)
    host_issuer: str = Field("", description=_ISSUER)
    host_mcp_resource: str = Field("", description=_MCP_SERVER)
    default_agent: str = Field("", description=_DEFAULT_AGENT)


class UpdateIn(Schema):
    jwks_url: str | None = Field(None, description=_KEYS_URL)
    public_keys: list[str] | None = Field(None, description=_PUBLIC_KEYS)
    origins: list[str] | None = Field(None, description=_SITE_URLS)
    agents: list[str] | None = Field(None, description=_AGENTS)
    show_on_canopy_pages: bool | None = Field(None, description=_SHOW_HERE)
    host_issuer: str | None = Field(None, description=_ISSUER)
    host_mcp_resource: str | None = Field(None, description=_MCP_SERVER)
    #: Checked after any `agents` change in the same request.
    default_agent: str | None = Field(None, description=_DEFAULT_AGENT)
    #: Superusers only (403 otherwise): trust this site's verified email as a
    #: contact's HCP identity. See `AppCredential.asserts_verified_email`.
    asserts_verified_email: bool | None = None
    #: Superusers only (403 otherwise): how many contact tokens the site may mint a
    #: minute, for a relay site that carries many people's conversations; 0 puts it
    #: back to the deployment's default.
    contact_token_issuer_limit: int | None = Field(None, ge=0, le=100_000)
    #: Superusers only (403 otherwise): let this site call Claude on canopy's subscriptions.
    may_call_claude: bool | None = None
    #: Where canopy POSTs the agent's replies to this site's contacts ("" to stop). It
    #: receives their conversations, so changing it needs a person at a browser who just
    #: confirmed with their passkey (403 `step_up_required` otherwise). It wins over a webhook
    #: the site declares in its `site.json`; "" goes back to that one.
    reply_webhook_url: str | None = Field(None, description=described(
        "reply_webhook_url", "Where canopy posts the agent's replies in the conversations this site relays; blank to "
                             "stop. Changing it needs a passkey."))
    reply_mode: Literal["final", "stream"] | None = Field(None, description=described(
        "reply_mode", "`final` posts once when a run ends, `stream` posts each reply as it lands."))


def _iso(value) -> str | None:
    return value.isoformat() if value else None


def _probe_out(app: AppCredential) -> LiveProbeOut:
    from apps.host_grants import live_probe

    return LiveProbeOut(at=_iso(app.last_probe_at), ok=app.last_probe_ok,
                        step=app.last_probe_step or "",
                        step_label=live_probe.STEPS.get(app.last_probe_step or "", app.last_probe_step or ""),
                        reason=app.last_probe_reason or "")


def _traffic_out(app: AppCredential) -> TrafficHealthOut:
    from apps.host_grants import live_probe

    health = live_probe.traffic_health(app)
    return TrafficHealthOut(last_redeemed_at=_iso(health.last_redeemed_at),
                            last_site_call_at=_iso(health.last_site_call_at),
                            refusals_24h=health.refusals_24h)


def _set_by(app: AppCredential) -> str | None:
    who = app.reply_webhook_set_by if app.reply_webhook_url else None
    return (who.email or who.get_username()) if who is not None else None


def _out(app: AppCredential, user) -> HostSiteOut:
    return HostSiteOut(
        id=app.pk,
        name=app.name,
        # The SANITISED list, matching what the browser will actually be sent.
        # Echoing the raw column would show a rejected origin as though it were
        # in force, which is the confusion `frame_origins()` exists to prevent.
        origins=app.frame_origins(),
        public_keys=list(app.public_keys or []),
        jwks_url=app.jwks_url or "",
        signs_assertions=bool(app.public_keys) or bool(app.jwks_url),
        host_issuer=app.host_issuer or "",
        host_mcp_resource=app.host_mcp_resource or "",
        issues_host_grants=app.issues_host_grants(),
        runner_requirements=list(app.last_runner_requirements or []),
        agents=[
            ConnectedAgentOut(slug=link.agent.slug, name=link.agent.name)
            for link in app.allowed_agents.all()
        ],
        default_agent=next((link.agent.slug for link in app.allowed_agents.all() if link.is_default), ""),
        shows_on_canopy_pages=app.show_on_canopy_pages,
        asserts_verified_email=app.asserts_verified_email,
        contact_token_issuer_limit=app.contact_token_issuer_limit,
        may_call_claude=app.may_call_claude,
        can_set_may_call_claude=user.is_superuser,
        reply_webhook_url=app.reply_webhook_url or None,
        reply_webhook_set_by=_set_by(app),
        reply_mode=app.reply_mode,
        created_at=app.created_at.isoformat(),
        last_used_at=app.last_used_at.isoformat() if app.last_used_at else None,
        revoked=app.revoked_at is not None,
        live_probe=_probe_out(app),
        traffic=_traffic_out(app),
    )


def _own_origin(request: HttpRequest) -> str:
    """canopy's own origin, as this request saw it.

    Scheme + host + port and no path, which is exactly what `frame-ancestors`
    takes. From the request rather than a form field because it is the address
    the person is looking at — the one value that cannot be typed wrong.
    """
    return f"{request.scheme}://{request.get_host()}"


def _refuse(exc: embed_apps.EmbedAppError):
    return HttpError(_STATUS.get(exc.code, 400), f"{exc.code}: {exc.message}")


# What a site may SIGN is who it may say a visitor is: a signed `email_verified`
# claim resolves to a canopy member (`contacts.services.resolve_arrival`), whose
# delegated token reads that member's own conversations, sensitive ones included.
# So naming a site's signer — registering it, or changing its keys, key URL or
# issuer — takes a person at a browser who just touched their passkey; a token
# (a PAT, an MCP call, a minted session) never steps up and is refused.


def _signer_fields(app: AppCredential) -> tuple:
    return (tuple(str(k).strip() for k in (app.public_keys or [])),
            (app.jwks_url or "").strip(), (app.host_issuer or "").strip())


def _changes_signer(app: AppCredential, payload: UpdateIn) -> bool:
    """Whether this PATCH changes what the site may sign. A form that sends the
    fields back unchanged does not. Compared as typed, never fetched or resolved:
    a spelling that only normalises to the same value asks for a passkey, which
    is the safe way to be wrong."""
    keys, jwks, issuer = _signer_fields(app)
    return ((payload.public_keys is not None
             and tuple(str(k).strip() for k in payload.public_keys) != keys)
            or (payload.jwks_url is not None and payload.jwks_url.strip() != jwks)
            or (payload.host_issuer is not None and payload.host_issuer.strip() != issuer))


def _changes_reply_url(app: AppCredential, payload: UpdateIn) -> bool:
    """Whether this PATCH changes where canopy sends the site's contacts' conversations."""
    return (payload.reply_webhook_url is not None
            and payload.reply_webhook_url.strip() != (app.reply_webhook_url or "").strip())


def _app_or_404(request: HttpRequest, slug: str, app_id: int) -> AppCredential:
    try:
        app = embed_apps.apps_for(request.user, slug).filter(pk=app_id).first()
    except embed_apps.EmbedAppError as exc:
        raise _refuse(exc)
    if app is None:
        raise HttpError(404, "no such host site in this workspace")
    return app


@host_sites_router.get("/{slug}/host-sites", response=list[HostSiteOut],
                           summary="Sites connected to this workspace")
@gate("integrations")
def list_host_sites(request: HttpRequest, slug: str) -> list[HostSiteOut]:
    """Every site this workspace has connected, with what each may do."""
    try:
        return [_out(a, request.user) for a in embed_apps.apps_for(request.user, slug)]
    except embed_apps.EmbedAppError as exc:
        raise _refuse(exc)


@host_sites_router.post("/{slug}/host-sites", response={201: HostSiteOut},
                            summary="Connect a site")
@gate("own", setting=True, step_up=True)
def register_host_site(request: HttpRequest, slug: str, payload: ConnectIn) -> Status:
    """Register a site in this workspace. Needs a person at a browser who just
    confirmed with their passkey (403 `step_up_required` otherwise); a token is
    refused. An agent fills it in for an owner to sign instead: `file_approval`,
    kind `workspace.host_site.connect`."""
    stepup.require_recent_step_up(request)
    try:
        app = embed_apps.register(
            user=request.user, workspace_slug=slug, name=payload.name,
            origins=payload.origins, agents=payload.agents,
            public_keys=payload.public_keys, jwks_url=payload.jwks_url,
            host_issuer=payload.host_issuer, host_mcp_resource=payload.host_mcp_resource,
            default_agent=payload.default_agent,
        )
        if payload.show_on_canopy_pages:
            embed_apps.set_show_on_canopy_pages(
                app=app, on=True, origin=_own_origin(request)
            )
    except embed_apps.EmbedAppError as exc:
        audit(event=EmbedAuditLog.CONNECT, request=request, app_name=payload.name,
              actor=request.user, ok=False, reason=exc.code)
        raise _refuse(exc)
    audit(event=EmbedAuditLog.CONNECT, request=request, app=app, actor=request.user,
          detail=f"origins={app.frame_origins()} agents={payload.agents}")
    return Status(201, _out(app, request.user))


@host_sites_router.patch("/{slug}/host-sites/{int:app_id}", response=HostSiteOut,
                             summary="Change what a host site may do")
@gate("own", setting=True, step_up=True)
def update_host_site(request: HttpRequest, slug: str, app_id: int,
                         payload: UpdateIn) -> HostSiteOut:
    """Change what a host site may do. A change to what it may sign — its
    Signing keys URL (`jwks_url`), Public key (`public_keys`) or Sign-in issuer
    (`host_issuer`) — or to its Reply webhook URL (`reply_webhook_url`) needs a person at a browser who just confirmed with their
    passkey (403 `step_up_required` otherwise); a token is refused it. Not an owner?
    To add Site URLs or agents, or set a first Default agent, file the approval
    `workspace.host_site.change` (`file_approval`) and an owner says yes."""
    app = _app_or_404(request, slug, app_id)
    if _changes_signer(app, payload) or _changes_reply_url(app, payload):
        stepup.require_recent_step_up(request)
    if payload.asserts_verified_email is not None and not request.user.is_superuser:
        # The email-keyed person a trusted site's contacts join is canopy-wide, so
        # trusting a site is canopy's decision, not this tenant's.
        raise HttpError(403, "only a canopy superuser decides which sites canopy trusts for email")
    if payload.contact_token_issuer_limit is not None and not request.user.is_superuser:
        # The budget bounds the contacts a leaked signing key can create, across canopy.
        raise HttpError(403, "only a canopy superuser sets a site's contact token budget")
    if payload.may_call_claude is not None and not request.user.is_superuser:
        # The calls spend the usage every agent runs on.
        raise HttpError(403, "only a canopy superuser decides which sites may call Claude")
    keys_before = (app.jwks_url, list(app.public_keys or []))
    try:
        embed_apps.update(
            user=request.user, app=app, workspace_slug=slug, origins=payload.origins,
            agents=payload.agents, public_keys=payload.public_keys,
            jwks_url=payload.jwks_url, host_issuer=payload.host_issuer,
            host_mcp_resource=payload.host_mcp_resource, default_agent=payload.default_agent,
            reply_webhook_url=payload.reply_webhook_url, reply_mode=payload.reply_mode,
        )
        if payload.show_on_canopy_pages is not None:
            embed_apps.set_show_on_canopy_pages(
                app=app, on=payload.show_on_canopy_pages, origin=_own_origin(request)
            )
    except embed_apps.EmbedAppError as exc:
        audit(event=EmbedAuditLog.UPDATE, request=request, app=app, actor=request.user,
              ok=False, reason=exc.code)
        raise _refuse(exc)
    app.refresh_from_db()
    new_signer = (app.jwks_url, list(app.public_keys or [])) != keys_before
    trust = payload.asserts_verified_email
    if trust is None and app.asserts_verified_email and new_signer:
        # Trust was in the KEYS that sign: new keys are a new signer, and whoever
        # holds them could claim any address. A superuser re-trusts deliberately.
        trust = False
    if trust is not None and trust != app.asserts_verified_email:
        type(app).objects.filter(pk=app.pk).update(asserts_verified_email=trust)
        app.asserts_verified_email = trust
    claude = payload.may_call_claude
    if claude is None and new_signer:
        claude = False  # the same: whoever holds the new keys would spend canopy's usage
    if claude is not None and claude != app.may_call_claude:
        type(app).objects.filter(pk=app.pk).update(may_call_claude=claude)
        app.may_call_claude = claude
    if payload.contact_token_issuer_limit is not None:
        budget = payload.contact_token_issuer_limit or None
        if budget != app.contact_token_issuer_limit:
            type(app).objects.filter(pk=app.pk).update(contact_token_issuer_limit=budget)
            app.contact_token_issuer_limit = budget
    # What it is NOW, not what was asked for: a partial payload leaves the rest
    # untouched, and the trail has to say what the app can actually do.
    audit(event=EmbedAuditLog.UPDATE, request=request, app=app, actor=request.user,
          detail=f"origins={app.frame_origins()} "
                 f"agents={[l.agent.slug for l in app.allowed_agents.all()]} "
                 f"default_agent={embed_apps.default_agent_slug(app)!r} "
                 f"trusted_email={app.asserts_verified_email} "
                 f"token_budget={app.contact_token_issuer_limit} "
                 f"claude={app.may_call_claude} "
                 f"reply_push={app.reply_webhook_url or ''}:{app.reply_mode}")
    return _out(app, request.user)


class ConnectionCheckOut(Schema):
    """One step of a connection test."""

    #: Stable id of the check (the SDK's name for it), e.g. `client_accepted`.
    name: str
    #: What it checks, in words.
    label: str
    status: Literal["pass", "fail", "skip"]
    #: Why it passed or failed. Never contains a credential.
    detail: str


class ConnectionTestOut(Schema):
    """What canopy found when it tried this site's settings, from its own server."""

    #: True when no check failed — the settings checks or the live probe
    #: (skipped checks do not count against it).
    ok: bool
    checks: list[ConnectionCheckOut]
    #: The live probe: a real grant for the site's dedicated probe user, issued,
    #: redeemed and used. Each step passes, fails or is skipped (a site with no
    #: probe identity skips it).
    live_probe: list[ConnectionCheckOut]
    #: true = the live probe passed; false = it failed; null = no verdict.
    live_probe_ok: bool | None


@host_sites_router.post("/{slug}/host-sites/{int:app_id}/test", response=ConnectionTestOut,
                            summary="Test a host site's settings")
@gate("integrations", kind="action")
def test_host_site(request: HttpRequest, slug: str, app_id: int) -> ConnectionTestOut:
    """Try this site's settings the way canopy uses them, from canopy's server.

    Reads the site's published keys, and — when it lets the agent act as the
    visitor — its sign-in and MCP discovery documents, then asks its token
    endpoint whether it accepts canopy as a client. That step sends a grant the
    site must refuse, so nothing is issued or used up there.

    Then the live probe, when the site offers one: canopy asks the site for a
    grant for its dedicated probe user, redeems it, calls the probe's tool with
    it, and checks that a tool outside its scope and a call without a valid
    proof are both refused. The result is recorded on the site, as it is when
    the probe runs on its schedule. Each step comes back as pass, fail or skip,
    with the reason.
    """
    # Rationale (not in the docstring — it is published): every URL here was
    # typed by a tenant, so every request goes through `outbound.py` (https,
    # no private address space, no redirects, bounded). The settings checks
    # cannot redeem a real grant (that needs an ID-JAG signed by the host's
    # key); the live probe can, because the HOST signs one for its own probe
    # principal. See apps/tokens/connection_test.py and live_probe.py.
    from apps.host_grants import live_probe

    from . import connection_test

    app = _app_or_404(request, slug, app_id)
    rows = connection_test.run(app)
    probe = live_probe.probe_and_record(app, trigger="test")
    if probe is None:
        probe_rows = [ConnectionCheckOut(name="probe_issued", label=live_probe.STEPS["probe_issued"],
                                         status="skip", detail="a probe of this site is already running")]
        probe_ok = None
    else:
        probe_rows = [ConnectionCheckOut(name=s.name, label=s.label, status=s.status, detail=s.detail)
                      for s in probe.steps]
        probe_ok = probe.ok
    return ConnectionTestOut(
        ok=not any(r.status == "fail" for r in rows) and probe_ok is not False,
        checks=[ConnectionCheckOut(name=r.name, label=r.label, status=r.status, detail=r.detail)
                for r in rows],
        live_probe=probe_rows,
        live_probe_ok=probe_ok,
    )


@host_sites_router.delete("/{slug}/host-sites/{int:app_id}", response={204: None},
                              summary="Disconnect a site")
@gate("own", setting=True)
def revoke_host_site(request: HttpRequest, slug: str, app_id: int) -> Status:
    """This workspace stops using the site. It stops verifying immediately.

    Retired rather than deleted: the row is what this workspace's visitors'
    records hang off, and the audit trail of what it once allowed.
    """
    app = _app_or_404(request, slug, app_id)
    try:
        embed_apps.disconnect(user=request.user, app=app, workspace_slug=slug)
    except embed_apps.EmbedAppError as exc:
        raise _refuse(exc)
    audit(event=EmbedAuditLog.DISCONNECT, request=request, app=app, actor=request.user,
          detail=f"disconnected by {slug}")
    return Status(204, None)

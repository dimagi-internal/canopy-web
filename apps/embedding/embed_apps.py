"""Registering a website that may host canopy's widget, as an ordinary product act.

**Why this exists.** Every fact the widget needs — which app, which URLs may
frame it, which agents it may offer — was reachable only through the Django
admin. That is the wrong way in twice over. Operationally it is staff-only and
looks nothing like the rest of canopy, so the person who wants to embed an
agent cannot do it; and conceptually "connect my site to canopy" is a thing a
user does, not a database row an administrator edits.

**Who administers an app.** Its owning workspace's owners, matching every other
tenant-admin surface here (members, invites, the shared vault). Registration is
therefore an act inside a tenant rather than a global one, which is what makes
"who may change this later" answerable at all — `created_by` alone would strand
an app the moment that person moved on.

**What the surface deliberately will not do.** It does not let a site speak for
canopy's users by email domain. A site vouches for a visitor with a signed
assertion, and canopy decides who that is: a member of this workspace, as the
account they already have, or a contact — never a new account, and never a
membership. There is no provisioning grant,
so an app registered here can only ever be embedded.
"""

from __future__ import annotations

from django.db import transaction
from django.db.models import QuerySet
from django.utils import timezone

from apps.workspaces import services as wsvc
from apps.workspaces import permissions as perms

from apps.tokens.models import AppCredential, AppCredentialAgent, is_valid_frame_origin

from . import site_fields


class EmbedAppError(Exception):
    """A refusal with a reason a person can act on.

    `code` is a closed set so the API can map it to a status without matching
    on prose: `not_found`, `not_owner`, `bad_origin`, `bad_domain`,
    `unknown_agent`, `duplicate_name`, `bad_name`.
    """

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def require(user, slug: str, capability: str) -> None:
    """404 for a non-member, 403 for a member whose role lacks `capability`.

    Two tiers (`apps/workspaces/permissions.py`): READING the host sites,
    their health, running Test connection and reading what a site publishes
    about itself is the workspace's INTEGRATIONS
    tier (admin); registering a site, changing its origins, agents or signing
    key, or disconnecting it is the OWNER's — a registered key lets that site
    vouch for visitors as members of this workspace, which is holding a key.

    The order matters: answering 403 to someone with no membership would
    confirm the workspace exists, so a stranger could enumerate tenants by
    probing slugs.
    """
    if not wsvc.is_member(user, slug):
        raise EmbedAppError("not_found", f"workspace {slug!r} not found")
    if not perms.can(user, slug, capability):
        raise EmbedAppError(
            "not_owner",
            f"host sites: this requires the {perms.MINIMUM_ROLE[capability]} role or above",
        )


def apps_for(user, slug: str) -> QuerySet[AppCredential]:
    """The sites this workspace has connected — its own rows, and only those.

    Each tenant registers a system itself, so there is no "site another
    workspace registered that we also use": what is listed here is exactly
    what an owner here may change, all of it. Retired rows are left out; a
    dishost site is gone from the tenant's point of view.
    """
    require(user, slug, perms.INTEGRATIONS)
    return (
        AppCredential.objects
        .filter(workspace_id=slug, revoked_at__isnull=True)
        .prefetch_related("allowed_agents__agent")
        .order_by("name")
    )


def resolve_site(name: str, agent_slug: str = "", workspace: str = "") -> AppCredential | None:
    """Which tenant's registration a host means by `name` — the ONE place a
    site name becomes a row.

    A name is only unique within a tenant, so it needs a tenant beside it. The
    host names it one of two ways:

    * `workspace` — the tenant's slug, directly (the signed `canopy_workspace`
      claim, `CANOPY_HOST["WORKSPACE"]`). Preferred: it does not depend on any
      one agent surviving.
    * `agent_slug` — an agent of the site, whose workspace is the tenant (an
      agent belongs to exactly one). This is how every host named it before
      `workspace` existed, and it breaks when that agent is deleted or moved.

    When both are named the workspace selects, and the agent must be one of
    that workspace's — otherwise `SiteTenantMismatch`, never a pick: the host
    believes two different things about where it is registered, and either
    guess could route a visitor into a tenant it never meant. A missing agent
    and another workspace's agent answer the same, so a prober learns nothing
    about agents elsewhere.

    Always the selected tenant's own row — never another tenant's row of the
    same name, whatever that row lists. With neither named, the name must be
    unambiguous among live sites; once a second tenant registers it, this
    refuses (`AmbiguousSite`) rather than pick one.

    Returns None when nothing matches. Callers answer "unknown" identically for
    a missing agent, workspace and site.
    """
    from apps.agents.models import Agent

    name = (name or "").strip()
    if not name:
        return None
    live = AppCredential.objects.filter(name=name, revoked_at__isnull=True)
    slug = (agent_slug or "").strip()
    tenant = (workspace or "").strip()
    if tenant:
        if slug and not Agent.objects.filter(slug=slug, workspace_id=tenant).exists():
            raise SiteTenantMismatch(slug, tenant)
        return live.filter(workspace_id=tenant).first()
    if slug:
        workspace_id = (Agent.objects.filter(slug=slug)
                        .values_list("workspace_id", flat=True).first())
        if workspace_id is None:
            return None
        return live.filter(workspace_id=workspace_id).first()
    rows = list(live[:2])
    if len(rows) > 1:
        raise AmbiguousSite(name)
    return rows[0] if rows else None


class AmbiguousSite(Exception):
    """More than one tenant has a live site by this name and the caller did not
    say which. Carries the fix, because the person who hits it is an
    integrator looking at a host that worked yesterday."""

    def __init__(self, name: str):
        self.name = name
        super().__init__(
            f"more than one workspace has a site named {name!r}; name the workspace "
            "(`CANOPY_HOST[\"WORKSPACE\"]`, the signed `canopy_workspace` claim) or an agent "
            "(`agent_slug`, or `agent` in canopy.init) so canopy knows which one"
        )


class SiteTenantMismatch(Exception):
    """The host named a workspace AND an agent, and the agent is not one of that
    workspace's. Refused rather than resolved either way; the message says what
    to change and reveals nothing about where the agent actually is."""

    code = "workspace_mismatch"

    def __init__(self, agent_slug: str, workspace: str):
        self.agent_slug = agent_slug
        self.workspace = workspace
        super().__init__(
            f"agent {agent_slug!r} is not an agent of workspace {workspace!r}; the site names "
            "both, and they must agree — fix CANOPY_HOST[\"WORKSPACE\"] or the agent it names "
            "(AGENT_SLUG, or the page's chosen agent)"
        )


def _clean_origins(origins) -> list[str]:
    """Validate the URLs, and say which one is wrong.

    `frame_origins()` filters on read, so a bad value can never produce a
    permissive header — but it would silently not apply, and someone who typed
    it would believe their site was connected. The failure they would actually
    see is the widget never appearing, with nothing to link it back to a typo.
    """
    if not isinstance(origins, list):
        raise EmbedAppError("bad_origin", f"{site_fields.SITE_URLS}: expected a list of URLs")
    cleaned: list[str] = []
    for raw in origins:
        value = (raw or "").strip().rstrip("/").strip() if isinstance(raw, str) else raw
        if not value:
            continue
        if not is_valid_frame_origin(value):
            raise EmbedAppError(
                "bad_origin",
                f"{site_fields.SITE_URLS}: canopy cannot use {raw!r}. Give scheme, host and "
                "optional port only — https://www.example.org or "
                "http://localhost:8000 — with no path and no wildcard. A wildcard "
                "is refused on purpose: this list is what stops any other site "
                "framing your agent.",
            )
        if value not in cleaned:
            cleaned.append(value)
    return cleaned


def _clean_keys(keys) -> list[str]:
    """Accept only PEM PUBLIC keys, and say so when something else is pasted.

    Two mistakes are worth catching on the way in rather than at the next
    assertion. Pasting a PRIVATE key is the dangerous one — it would work, and
    the site's signing key would then be sitting in canopy's database, undoing
    the entire reason for using signatures. Pasting something unparseable is
    merely useless, but it fails at a moment far from the paste: assertions
    stop verifying and nothing points back here.
    """
    from cryptography.hazmat.primitives import serialization

    if not isinstance(keys, list):
        raise EmbedAppError("bad_key", "expected a list of PEM public keys")
    cleaned: list[str] = []
    for raw in keys:
        pem = (raw or "").strip() if isinstance(raw, str) else ""
        if not pem:
            continue
        if "PRIVATE KEY" in pem:
            raise EmbedAppError(
                "bad_key",
                "that is a PRIVATE key. Keep it on your own server and paste the "
                "PUBLIC half here — canopy holding your signing key would undo "
                "the whole point of signing.",
            )
        try:
            serialization.load_pem_public_key(pem.encode())
        except Exception as exc:  # noqa: BLE001
            raise EmbedAppError(
                "bad_key",
                f"could not read that as a PEM public key ({exc}). It should start "
                "with -----BEGIN PUBLIC KEY-----.",
            ) from exc
        if pem not in cleaned:
            cleaned.append(pem)
    return cleaned


def set_agents(app: AppCredential, slugs: list[str]) -> None:
    """Replace the agents this site may offer.

    Only agents in the site's own workspace. The picker intersects the
    allowlist with the viewer's memberships, so a foreign agent here would be
    invisible to everyone and read as a grant that silently does nothing —
    worse than a refusal. Another tenant offering its agent through the same
    external system registers that system itself.
    """
    from apps.agents.models import Agent

    wanted = [s for s in dict.fromkeys(slugs or []) if s]
    found = {
        a.slug: a
        for a in Agent.objects.filter(slug__in=wanted, workspace_id=app.workspace_id)
    }
    missing = [s for s in wanted if s not in found]
    if missing:
        raise EmbedAppError(
            "unknown_agent",
            f"not agents in this workspace: {', '.join(missing)}. A site can only "
            "offer agents belonging to the workspace that connected it.",
        )
    AppCredentialAgent.objects.filter(app=app).exclude(agent__slug__in=wanted).delete()
    for slug in wanted:
        AppCredentialAgent.objects.get_or_create(app=app, agent=found[slug])


def set_default_agent(app: AppCredential, slug: str) -> None:
    """Name the agent this site's panel opens on, or clear it with "".

    It must be one the site already offers: a default outside the allowlist
    would be offered to nobody and read as a setting that silently does
    nothing. The panel still ranks it below a page that chose its agent and a
    visitor's own preference (`defaults.resolve`).
    """
    slug = (slug or "").strip()
    links = AppCredentialAgent.objects.filter(app=app)
    if slug and not links.filter(agent__slug=slug).exists():
        raise EmbedAppError(
            "unknown_agent",
            f"{slug!r} is not one of this site's agents. Allow it for the site "
            "first, then make it the default.",
        )
    links.filter(is_default=True).exclude(agent__slug=slug).update(is_default=False)
    if slug:
        links.filter(agent__slug=slug).update(is_default=True)


def default_agent_slug(app: AppCredential) -> str:
    """The site's default agent's slug, or "" when it has none."""
    link = AppCredentialAgent.objects.filter(app=app, is_default=True).select_related("agent").first()
    return link.agent.slug if link else ""


def _clean_jwks_url(url) -> str:
    """A site's published-keys URL, checked before it is stored.

    Checked HERE rather than only at fetch time so the person who typed it sees
    the reason — a staging URL inside a VPC, or a plain-http one — instead of
    assertions quietly failing later for a reason nothing points back here.
    """
    from . import jwks as jwks_mod

    try:
        return jwks_mod.validate_url(url if isinstance(url, str) else "")
    except jwks_mod.JwksError as exc:
        raise EmbedAppError("bad_jwks_url", str(exc)) from exc


def _clean_host_url(url, *, what: str) -> str:
    """A host-grant URL (issuer or MCP resource), checked before it is stored.

    canopy sends credentials to what these name — a DPoP-bound token to the
    resource, a client assertion to the issuer's token endpoint — so the same
    outbound rules apply as at call time: https, and never private address
    space. Checked here too so the owner who typed it sees why.
    """
    from apps.host_grants import outbound

    value = (url if isinstance(url, str) else "").strip()
    if not value:
        return ""
    try:
        return outbound.check_url(value, what=what)
    except outbound.OutboundError as exc:
        raise EmbedAppError("bad_host_url", str(exc)) from exc


@transaction.atomic
def register(*, user, workspace_slug: str, name: str, origins: list[str],
             agents: list[str] | None = None,
             public_keys: list[str] | None = None,
             jwks_url: str | None = None,
             host_issuer: str | None = None,
             host_mcp_resource: str | None = None,
             default_agent: str = "",
             ) -> AppCredential:
    """Register a site in this workspace. It holds no secret: the site proves
    itself by signing, against the keys at `jwks_url` (or pasted)."""
    require(user, workspace_slug, perms.OWN)

    name = (name or "").strip()
    if not name:
        raise EmbedAppError("bad_name", "give the site a name")
    # The name travels in a URL (`/embed/chat?app=…`) and is what the host
    # passes to `canopy.init`, so it is an identifier rather than a label.
    if not all(c.isalnum() or c in "-_" for c in name):
        raise EmbedAppError(
            "bad_name",
            f"{name!r} cannot be used as a name — letters, digits, hyphens and "
            "underscores only. It appears in a URL and in the host's own code.",
        )
    # Per tenant, not canopy-wide: another workspace's `connect-labs` is its
    # own business, and refusing a name because a stranger holds it would be
    # the cross-tenant coupling this model exists to remove.
    if AppCredential.objects.filter(name=name, workspace_id=workspace_slug,
                                    revoked_at__isnull=True).exists():
        raise EmbedAppError("duplicate_name",
                            f"this workspace already has a site named {name!r}")

    cleaned_origins = _clean_origins(origins)
    cleaned_keys = _clean_keys(public_keys or [])
    cleaned_jwks = _clean_jwks_url(jwks_url or "")
    cleaned_issuer = _clean_host_url(host_issuer or "", what=site_fields.ISSUER)
    cleaned_resource = _clean_host_url(host_mcp_resource or "", what=site_fields.MCP_SERVER)

    app = AppCredential.create_credential(name=name, created_by=user,
                                               workspace=workspace_slug)
    app.allowed_frame_origins = cleaned_origins
    app.public_keys = cleaned_keys
    app.jwks_url = cleaned_jwks
    app.host_issuer = cleaned_issuer
    app.host_mcp_resource = cleaned_resource
    app.save(update_fields=["allowed_frame_origins", "public_keys", "jwks_url",
                            "host_issuer", "host_mcp_resource"])
    set_agents(app, agents or [])
    if default_agent:
        set_default_agent(app, default_agent)
    return app


def update(*, user, app: AppCredential, workspace_slug: str, origins=None, agents=None,
           public_keys=None, jwks_url=None, host_issuer=None,
           host_mcp_resource=None, default_agent=None, reply_webhook_url=None,
           reply_mode=None) -> AppCredential:
    """Change what this workspace's site may do. Every field is this tenant's
    own, so there is one gate — owning the workspace the row belongs to."""
    require(user, workspace_slug, perms.OWN)
    if app.workspace_id != workspace_slug:
        raise EmbedAppError("not_found", "no such host site in this workspace")

    fields: list[str] = []
    if origins is not None:
        app.allowed_frame_origins = _clean_origins(origins)
        fields.append("allowed_frame_origins")
    if public_keys is not None:
        app.public_keys = _clean_keys(public_keys)
        fields.append("public_keys")
    if jwks_url is not None:
        app.jwks_url = _clean_jwks_url(jwks_url)
        fields.append("jwks_url")
    if host_issuer is not None:
        app.host_issuer = _clean_host_url(host_issuer, what=site_fields.ISSUER)
        fields.append("host_issuer")
    if host_mcp_resource is not None:
        app.host_mcp_resource = _clean_host_url(host_mcp_resource, what=site_fields.MCP_SERVER)
        fields.append("host_mcp_resource")
    if reply_webhook_url is not None:
        # canopy POSTs the site's contacts' conversations here (`host_grants/reply_relay.py`).
        cleaned = _clean_host_url(reply_webhook_url, what=site_fields.REPLY_WEBHOOK) or None
        if cleaned != (app.reply_webhook_url or None):
            app.reply_webhook_set_by = user if cleaned else None
            fields.append("reply_webhook_set_by")
        app.reply_webhook_url = cleaned
        fields.append("reply_webhook_url")
    if reply_mode is not None:
        if reply_mode not in dict(AppCredential.REPLY_MODE_CHOICES):
            raise EmbedAppError("bad_reply_mode", f"reply_mode is one of "
                                f"{', '.join(dict(AppCredential.REPLY_MODE_CHOICES))}")
        app.reply_mode = reply_mode
        fields.append("reply_mode")
    if fields:
        app.save(update_fields=fields)
    if agents is not None:
        set_agents(app, agents)
    if default_agent is not None:
        set_default_agent(app, default_agent)
    return app


def add(*, user, app: AppCredential, workspace_slug: str, origins=(), agents=(), default_agent: str = "") -> None:
    """Add Site URLs and agents to a site, and name its Default agent when it has none.

    For a yes given some time after it was asked for: unlike `update`, whose lists replace what is there, it never
    drops a value set meanwhile. Agents are linked one by one, so one added at the same moment by another request
    stays. The caller holds the row's lock.
    """
    from apps.agents.models import Agent

    require(user, workspace_slug, perms.OWN)
    if app.workspace_id != workspace_slug:
        raise EmbedAppError("not_found", "no such host site in this workspace")
    if origins:
        app.allowed_frame_origins = _clean_origins([*app.frame_origins(), *origins])
        app.save(update_fields=["allowed_frame_origins"])
    for slug in agents:
        agent = Agent.objects.filter(slug=slug, workspace_id=workspace_slug).first()
        if agent is None:
            raise EmbedAppError("unknown_agent", f"not an agent in this workspace: {slug}")
        AppCredentialAgent.objects.get_or_create(app=app, agent=agent)
    if default_agent:
        if default_agent_slug(app) not in ("", default_agent):
            raise EmbedAppError("default_agent_set", "the site was given another Default agent after this was asked for")
        if not Agent.objects.filter(slug=default_agent, workspace_id=workspace_slug).exists():
            raise EmbedAppError("unknown_agent", f"not an agent in this workspace: {default_agent}")
        set_default_agent(app, default_agent)


def revoke(app: AppCredential) -> AppCredential:
    """Retire this registration. Its embed shell 404s immediately and
    `resolve_site` stops finding it, so nothing it signs verifies.

    Revoked rather than deleted: the row is what this tenant's contacts and
    tokens hang off, and it is the audit trail of what the tenant once allowed.
    """
    if app.revoked_at is None:
        app.revoked_at = timezone.now()
        app.save(update_fields=["revoked_at"])
    return app


def disconnect(*, user, app: AppCredential, workspace_slug: str) -> AppCredential:
    """This tenant stops using the site.

    Just `revoke`: the row is this tenant's alone, so retiring it ends no other
    tenant's integration; another tenant using the same external system has its
    own row and does not notice.
    """
    require(user, workspace_slug, perms.OWN)
    if app.workspace_id != workspace_slug:
        raise EmbedAppError("not_found", "no such host site in this workspace")
    return revoke(app)


def self_app():
    """The app whose widget canopy shows on its own pages, or None.

    One query on a column, not a name read from a setting. Nothing special-cases canopy: it is whichever host
    site an owner ticked the box on, and usually that site is canopy itself.
    """
    return AppCredential.objects.filter(
        show_on_canopy_pages=True, revoked_at__isnull=True
    ).order_by("name").first()


def set_show_on_canopy_pages(*, app: AppCredential, on: bool, origin: str) -> AppCredential:
    """Turn canopy's own panel on or off for this app.

    Ticking it also ensures canopy's own origin is in the app's URL list,
    because the two are not independent: `frame-ancestors` is built from that
    list, so a ticked app without it produces a shell that 404s — on by
    every visible measure and dead in the browser. The origin comes from the
    request rather than the form for the same reason it does everywhere else:
    it is the address the person is looking at, and the one value that cannot
    be typed wrong.
    """
    fields = ["show_on_canopy_pages"]
    if on:
        other = (
            AppCredential.objects.filter(show_on_canopy_pages=True, revoked_at__isnull=True)
            .exclude(pk=app.pk)
            .first()
        )
        if other is not None:
            raise EmbedAppError(
                "already_shown",
                f"{other.name!r} already shows its panel on canopy's pages. Turn "
                "that one off first — canopy can only show one.",
            )
        wanted = _clean_origins([origin])
        if wanted and wanted[0] not in (app.allowed_frame_origins or []):
            app.allowed_frame_origins = [*(app.allowed_frame_origins or []), wanted[0]]
            fields.append("allowed_frame_origins")
    app.show_on_canopy_pages = bool(on)
    app.save(update_fields=fields)
    return app

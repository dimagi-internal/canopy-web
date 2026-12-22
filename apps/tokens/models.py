"""Personal Access Tokens (PATs).

A PAT is a bearer token bound to a single user. The raw token is shown once at
creation; only the sha256 hash is stored. Revocable per-token; auditable via
`last_used_at`. Tokens expire after `settings.PAT_DEFAULT_TTL_DAYS` (180) unless
minted with an explicit `ttl_days` — where 0 means "never expires", matching the
GitHub PAT model and the labs `mcp_create_token --ttl-days 0` convention.

Replaces the previous shared-secret flow (`/api/auth/e2e-login/` +
`WORKBENCH_WRITE_TOKEN` allowlist) with per-user, per-purpose tokens.
"""
from __future__ import annotations

import hashlib
import re
import secrets
from datetime import timedelta

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone

from apps.common.token_hash import hash_token


class PersonalToken(models.Model):
    """Bearer token issued to a Django user.

    Authentication: `BearerTokenAuthMiddleware` reads the
    `Authorization: Bearer <raw>` header, sha256-hashes the raw value,
    looks up an unrevoked match, and stamps `request.user = token.user`.
    """

    #: Every personal access token minted now starts with this, so it is recognisable on
    #: sight (secret scanners, the transcript scrubber) and `principal.resolve_bearer`
    #: looks it up in this table alone. Tokens minted before it are 43 bare
    #: characters and still resolve (`principal.LEGACY_LENGTH`).
    PREFIX = "cpat_"

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="personal_tokens",
    )
    token_hash = models.CharField(max_length=64, unique=True, db_index=True)
    label = models.CharField(max_length=200)
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    #: WHAT last used it — the caller's User-Agent, or its X-Canopy-Client when it
    #: sent no User-Agent ("canopy-cloud-runner host=ip-172-31-41-219"). Shown
    #: beside Last used so a token a runner lives on cannot pass for an unused
    #: one: a date alone could get a cloud box's token revoked in a cleanup.
    #: Display only; never authorizes anything.
    last_used_client = models.CharField(max_length=200, blank=True, default="")
    revoked_at = models.DateTimeField(null=True, blank=True)
    #: Set when an MCP client's OAuth login minted this token
    #: (`apps/oauth_server/mcp_oauth.py`). Such a token is short-lived, refreshed by
    #: its grant, and listed under the grant ("authorized apps") rather than
    #: among the tokens a person minted by hand.
    oauth_grant = models.ForeignKey(
        "oauth_server.OAuthGrant", null=True, blank=True, on_delete=models.CASCADE,
        related_name="access_tokens",
    )
    expires_at = models.DateTimeField(
        null=True,
        blank=True,
        help_text=(
            "When this token stops authenticating. NULL means it never expires — "
            "which covers both tokens minted before expiry existed (grandfathered "
            "by migration 0005, which deliberately has no data step) and tokens "
            "minted with ttl_days=0. Enforced in lookup(), not by callers."
        ),
    )

    class Meta:
        db_table = "personal_tokens"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["user", "-created_at"]),
        ]

    def __str__(self):
        return f"Token {self.label!r} for {self.user_id}"

    @property
    def is_active(self) -> bool:
        """Display-only truth. MUST agree with lookup()'s filter — lookup is the
        security boundary; this is what admin and the API render. A divergence
        between the two would let a surface report healthy while auth rejects it.
        """
        if self.revoked_at is not None:
            return False
        return self.expires_at is None or self.expires_at > timezone.now()

    @classmethod
    def create_for_user(
        cls, *, user, label: str, ttl_days: int | None = None,
        ttl: timedelta | None = None, oauth_grant=None,
    ) -> tuple[str, PersonalToken]:
        """Mint a token. The raw value is returned ONCE — it's never stored.

        `ttl_days` follows the same rule on every surface (API and CLI):
        None uses settings.PAT_DEFAULT_TTL_DAYS, 0 means never expires, and any
        positive integer is that many days. There is deliberately no upper bound:
        with 0 available, a cap would only mislead a caller asking for a long TTL
        into silently receiving a shorter one.

        The caller is responsible for delivering the raw value to the
        token owner (UI display, env-var dump, etc.).
        """
        if ttl is not None:
            # A sub-day lifetime (an OAuth access token lives an hour).
            expires_at = timezone.now() + ttl
        else:
            if ttl_days is None:
                ttl_days = getattr(settings, "PAT_DEFAULT_TTL_DAYS", 180)
            ttl_days = int(ttl_days)
            if ttl_days < 0:
                raise ValueError("ttl_days cannot be negative (0 means never expires)")
            expires_at = (
                None if ttl_days == 0 else timezone.now() + timedelta(days=ttl_days)
            )
        raw = cls.PREFIX + secrets.token_urlsafe(32)
        token_hash = hash_token(raw)
        token = cls.objects.create(
            user=user, token_hash=token_hash, label=label, expires_at=expires_at,
            oauth_grant=oauth_grant,
        )
        return raw, token

    @classmethod
    def lookup(cls, raw: str) -> PersonalToken | None:
        """Find a live (unrevoked, unexpired) token by its raw value.

        THE enforcement point for both bearer auth (`BearerTokenAuthMiddleware`)
        and MCP (`CanopyPATVerifier`) — both resolve tokens through here, so
        expiry lands on both surfaces at once and cannot drift between them.
        A NULL expires_at never expires (see the field's help_text).

        A deactivated user's tokens are dead too. Deactivating is how an account
        is switched off, and every other credential path (delegated tokens, the
        MCP principal, the socket session) already refuses an inactive user — a
        PAT that kept working would be the one way in left open.
        """
        if not raw:
            return None
        token_hash = hash_token(raw)
        return (
            cls.objects.select_related("user")
            .filter(token_hash=token_hash, revoked_at__isnull=True, user__is_active=True)
            .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()))
            .first()
        )


def client_label(user_agent: str, canopy_client: str = "") -> str:
    """What a request says it is, for `PersonalToken.last_used_client`."""
    return ((user_agent or "").strip() or (canopy_client or "").strip())[:200]


#: A token's use is stamped at most once per this many seconds (unless its client
#: changes): an agent or runner authenticates on every call, and a row write per
#: request is load on the shared database for a value read only to the minute.
LAST_USED_RESOLUTION_S = 60


def stamp_due(last_used_at, now=None) -> bool:
    """Whether a token last stamped at `last_used_at` is due a new stamp."""
    if last_used_at is None:
        return True
    now = now or timezone.now()
    return (now - last_used_at).total_seconds() >= LAST_USED_RESOLUTION_S


def stamp_last_used(model, token, **extra) -> None:
    """Stamp `token.last_used_at` (and `extra` fields) when due: in memory first, then a
    conditional UPDATE, so concurrent requests on another task do not each write."""
    now = timezone.now()
    if not extra and not stamp_due(token.last_used_at, now):
        return
    rows = model.objects.filter(pk=token.pk)
    if not extra:
        rows = rows.filter(Q(last_used_at__isnull=True) | Q(
            last_used_at__lte=now - timedelta(seconds=LAST_USED_RESOLUTION_S)))
    rows.update(last_used_at=now, **extra)
    token.last_used_at = now
    for name, value in extra.items():
        setattr(token, name, value)


def note_used(token: PersonalToken, client: str) -> None:
    """Stamp a token's last use — every entry point that authenticates with one. At most
    once a minute while the client stays the same (`LAST_USED_RESOLUTION_S`)."""
    if client != token.last_used_client:
        stamp_last_used(PersonalToken, token, last_used_client=client)
    else:
        stamp_last_used(PersonalToken, token)


def hash_secret(raw: str) -> str:
    """sha256 hex of an opaque secret — how every token-shaped value here is stored."""
    return hash_token(raw)


_FRAME_ORIGIN = re.compile(r"^https?://[A-Za-z0-9.-]+(?::\d{1,5})?$")


def is_valid_frame_origin(value) -> bool:
    """A single `frame-ancestors` source: scheme + host + optional port, nothing else.

    Deliberately NOT a general CSP-source parser. Everything a CSP source can
    otherwise be is something we must refuse here:

    * `*` / `https:` / `https://*.example.com` — wildcards re-open framing to
      more than one named site, and the whole point of the directive is that
      the set is enumerated.
    * a path (`https://host/app`) — `frame-ancestors` matches on origin, so a
      path is silently ignored, which means writing one would give a false
      sense of a narrower grant than was actually made.
    * whitespace or `;` — would let one row inject a second directive into the
      header and rewrite the policy.

    `http://` is allowed because local development frames from `http://localhost`.
    It is a weaker origin, but refusing it would push people to disable the
    header in dev, which is worse than allowing it in a value an admin typed.
    """
    return isinstance(value, str) and bool(_FRAME_ORIGIN.match(value.strip()))


class AppCredential(models.Model):
    """A registered embedding application (e.g. ace-web) — a SITE canopy knows,
    not a user token. `BearerTokenAuth` never resolves it, so it cannot call
    normal APIs.

    What it can do is vouch for one of its visitors, with a SIGNED ASSERTION
    verified against `public_keys` (`apps/embedding/assertions.py`), and frame the
    embed shell at `allowed_frame_origins`. Canopy decides who that visitor is:
    an existing user who is a member of this workspace, or a contact
    (`contacts.services.resolve_arrival`).

    It holds no secret and cannot create users: a SHARED SECRET plus an email
    address is never traded for a token, and arrival never creates an account or
    a workspace membership. A signature proves the claim without canopy holding
    anything that could make one.
    `WorkspaceMembership.provisioned_by_app` stays: it records how existing
    rows came to be, and erasing that would erase real provenance.
    """

    #: What the site calls itself: its `iss`, and the `?app=` of its embed
    #: shell. Unique WITHIN a tenant, not across canopy — see `workspace`.
    name = models.CharField(max_length=100)
    #: No secret: a site proves itself by SIGNING, against keys it publishes, so
    #: canopy holds nothing that could impersonate it. A secret that opens
    #: nothing would still read as a credential to protect and rotate.
    #: The ONE tenant this registration belongs to. Every fact on the row —
    #: name, keys, origins, agents — is that tenant's own.
    #:
    #: A site is not one shared row with a "custodian" workspace maintaining its
    #: keys and origins: keys are a URL, so the thing two tenants would have had to
    #: agree on is just where the host publishes its JWKS, and copying a URL costs
    #: nothing. So each tenant registers the system itself, at full tenant level.
    #: No custody, no transfer, no tenant able to edit — or end — another's
    #: integration.
    #:
    #: The price is that a name no longer identifies one system across canopy:
    #: two tenants may each have a `connect-labs`. Every lookup by name is
    #: therefore scoped by tenant (`embed_apps.resolve_site`), and the tenant
    #: comes from the agent a host names.
    #:
    #: `CASCADE` is correct: the row is nobody's but this tenant's, so it goes
    #: with the tenant.
    workspace = models.ForeignKey(
        "workspaces.Workspace",
        on_delete=models.CASCADE,
        related_name="embedded_apps",
        help_text="The tenant this registration belongs to.",
    )
    #: Origins permitted to frame this app's embed shell, as a
    #: `frame-ancestors` list (`https://host[:port]`, no path, no wildcard).
    #:
    #: A JSONField rather than a related table (the v2 spec left this open):
    #: a short, admin-managed allowlist of opaque strings that nothing joins
    #: against, so a table would be a second shape for one idea. Revisit if an
    #: app ever needs enough origins to want paging or per-origin metadata.
    #:
    #: Empty means the embed shell is NOT SERVED (404), not "any origin".
    #: `frame_origins()` is the only reader, and it sanitises, because an
    #: XFO-exempt page with a permissive or malformed `frame-ancestors` is
    #: frameable by anyone.
    allowed_frame_origins = models.JSONField(default=list, blank=True)
    #: Where this site PUBLISHES its public keys, so canopy can follow a
    #: rotation instead of being re-pasted into.
    #:
    #: The preferred half of `public_keys` below, and the reason connecting a
    #: system is a URL rather than a key: a site rotates by publishing the new
    #: key beside the old and switching its signer, and canopy picks it up by
    #: `kid` with no change here. A pasted PEM has to be replaced by hand on
    #: the day it rotates, which is how rotation stops happening at all.
    #:
    #: Canopy fetches this, so it is an outbound request to an
    #: operator-supplied URL: https only, never into private address space,
    #: no redirects, bounded, cached and fail-closed. See `apps/embedding/jwks.py`.
    jwks_url = models.URLField(
        blank=True,
        default="",
        max_length=500,
        help_text="HTTPS URL serving this site's JWKS. Preferred over pasting a key: "
        "canopy follows a rotation on its own.",
    )
    #: PEM public keys this app signs its visitor assertions with.
    #:
    #: A LIST because rotation has to be possible without a flag day: publish
    #: the new key alongside the old, switch the signer, then drop the old one.
    #: A single column would make every rotation an outage.
    #:
    #: Public keys only, and `assertions.allowed_algorithms()` is asymmetric-only
    #: for the reason that matters: with a symmetric algorithm the verification
    #: key IS the signing key, so a column called "public" would hold the
    #: ability to forge.
    #:
    #: Empty means this app cannot make signed assertions — it is not a
    #: degraded mode, it is the absence of the capability, and
    #: `assertions.verify` refuses rather than falling back to anything weaker.
    public_keys = models.JSONField(default=list, blank=True)
    #: Show this app's widget on canopy's OWN pages.
    #:
    #: Replaces an `EMBED_SELF_APP` setting that named one credential by name.
    #: That made canopy a special case twice over: the page needed a separate
    #: section for it, and the name had to match a deployment setting exactly
    #: or nothing mounted and nothing said why — a fail-closed silence with no
    #: surface to notice it on. As a column it is just another thing an app
    #: may do, and canopy becomes a host site that happens to point at
    #: itself.
    #:
    #: NOT inferred from the origin list, though that was the obvious idea:
    #: canopy and connect-labs share a host on labs (canopy is served under
    #: `/canopy`, connect-labs at the root), so "lists canopy's origin" would
    #: be true of both and would mount the wrong agent panel on canopy's pages.
    #:
    #: At most one app may set it — enforced in `embed_apps`, not by a
    #: constraint, because the useful behaviour is an error naming the app
    #: that already has it rather than an IntegrityError.
    show_on_canopy_pages = models.BooleanField(default=False)
    #: canopy TRUSTS this site's signed `email_verified: true` as the visitor's
    #: identity for HCP (contacts can start building up HCP
    #: from a trusted system like labs where we do trust their e-mail identity). Off by default, and only a canopy superuser may set it: the
    #: email-keyed `Person` it lets a contact join is canopy-wide, not this
    #: tenant's, so a tenant owner trusting their own site would let that site
    #: claim any address in every tenant. Grants nothing by itself — the
    #: contact still opts in, in canopy's own frame (`contact_hcp_api`).
    asserts_verified_email = models.BooleanField(default=False)
    #: The site's OWN OAuth authorization server (RFC 8414 `issuer`), when it
    #: grants canopy access to its MCP server as a visitor (host grant contract
    #: v1, `docs/architecture/host-grant-contract.md`). canopy discovers the
    #: token endpoint from `{issuer}/.well-known/oauth-authorization-server`
    #: and checks the document's `issuer` equals this. Blank = the site issues
    #: no grants, and an agent's calls into it cannot run as the visitor.
    #:
    #: Fetched by canopy, so the same rules as `jwks_url`: https only, never
    #: into private address space (`apps/host_grants/outbound.py`).
    host_issuer = models.URLField(blank=True, default="", max_length=500)
    #: The site's MCP server as its RFC 9728 `resource` — the ONE URL a grant is
    #: audience-bound to, and the only URL canopy's gateway will call with it.
    host_mcp_resource = models.URLField(blank=True, default="", max_length=500)
    #: canopy's LIVE PROBE of this site's grant chain (`apps/host_grants/live_probe.py`):
    #: a real ID-JAG for the site's dedicated probe principal, redeemed and used
    #: through the same code a visitor's turn takes. `last_probe_ok` is None
    #: until a probe has run to a verdict — including while the site offers no
    #: probe endpoint, which is "not set up", not a failure.
    last_probe_at = models.DateTimeField(null=True, blank=True)
    last_probe_ok = models.BooleanField(null=True, blank=True)
    #: The first step that did not pass (`live_probe.STEPS`), and why — in words
    #: that never contain a credential. Blank on a pass.
    last_probe_step = models.CharField(max_length=64, blank=True, default="")
    last_probe_reason = models.CharField(max_length=500, blank=True, default="")
    #: The runner requirements (`canopy_runner_requirements`, e.g. ["sensitive_data"]) the
    #: site's most recent verified arrival carried — so an owner can see what the
    #: host is asking for without reading a token. Informational: each TOKEN
    #: carries its own copy, and that copy is what reaches a session.
    last_runner_requirements = models.JSONField(default=list, blank=True)
    #: How many contact tokens this site may mint per window
    #: (`rate_limit.check_contact_token_issuer`); null = the deployment's
    #: `CONTACT_TOKEN_ISSUER_LIMIT`. A relay site (one that carries its people's
    #: conversations server-to-server) mints one per person per half hour, so a
    #: busy one needs more than a widget does. Only a canopy superuser sets it: the
    #: budget is what bounds the contacts a leaked signing key can create.
    contact_token_issuer_limit = models.PositiveIntegerField(null=True, blank=True)
    #: The site may call Claude on canopy's subscriptions (`apps/host_grants/site_claude.py`).
    #: It spends the usage agents run on, so only a canopy superuser sets it; changing the site's keys clears it.
    may_call_claude = models.BooleanField(default=False)
    #: Where canopy POSTs the agent's replies in this site's contacts' conversations
    #: (`apps/host_grants/reply_relay.py`): a relay site that carries those
    #: conversations over its own channel, so it never has to poll. Null = no push.
    #: canopy sends the person's conversation there, so it goes through the same
    #: outbound rules as `host_issuer` (https, never private address space, no
    #: redirects), and changing it needs a passkey step-up. A site may instead declare its
    #: webhook in its signed `site.json` (`site.reply_url`), which canopy adopts only on the
    #: site's own registered origin (`site_needs.declared_reply`); one set here wins.
    reply_webhook_url = models.URLField(null=True, blank=True, max_length=500)
    #: Who set `reply_webhook_url` (null when no one has, or the account is gone).
    reply_webhook_set_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    #: `final`: one POST when a turn ends, with the turn's answer (`reply_relay.final_reply`). `stream`: a POST per
    #: piece of prose as it lands, then an `ended` one.
    REPLY_FINAL, REPLY_STREAM = "final", "stream"
    REPLY_MODE_CHOICES = [(REPLY_FINAL, "One reply when the turn ends"),
                          (REPLY_STREAM, "Each piece of prose as it lands")]
    reply_mode = models.CharField(max_length=8, choices=REPLY_MODE_CHOICES, default=REPLY_FINAL)
    #: MCP Apps (`apps/mcp_apps_host/mcp_apps.py`): which of the site's tools carry a
    #: View (`ui://` resource) and their visibility, plus the Views canopy has
    #: fetched (sha256, effective CSP, a cached copy for read-only rendering).
    #: A CACHE refreshed whenever canopy lists the site's tools as somebody —
    #: never an authority; every View call re-lists as the viewer.
    mcp_apps_index = models.JSONField(default=dict, blank=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    last_used_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    def issues_host_grants(self) -> bool:
        return bool(self.host_issuer and self.host_mcp_resource)

    class Meta:
        db_table = "app_credentials"
        constraints = [
            # Live rows only, so a tenant that disconnected a site can connect
            # it again under the same name — disconnecting revokes rather than
            # deletes, because the row is what its contacts hang off.
            models.UniqueConstraint(
                fields=["workspace", "name"],
                condition=Q(revoked_at__isnull=True),
                name="one_live_site_name_per_tenant",
            ),
        ]

    @classmethod
    def create_credential(cls, *, name, created_by, workspace):
        return cls.objects.create(
            name=name,
            created_by=created_by,
            # A Workspace or its slug (the slug IS its pk).
            workspace_id=getattr(workspace, "pk", workspace),
        )

    def signer(self) -> str:
        """Which keys this site signs with, as a stable digest — "" if none.

        What makes two tenants' registrations the SAME external system: only
        the holder of those keys can produce an assertion either accepts. The
        JWKS URL when there is one (it survives rotation), else the pasted
        public keys. Keyed on by `contacts.Person`, so one human arriving via
        two tenants stays one person without the tenants sharing a row.
        """
        if self.jwks_url:
            source = "jwks\n" + self.jwks_url.strip()
        elif self.public_keys:
            source = "keys\n" + "\n".join(sorted(k.strip() for k in self.public_keys))
        else:
            return ""
        return hashlib.sha256(source.encode()).hexdigest()

    def frame_origins(self) -> list[str]:
        """The origins that may frame this app's embed shell — validated here,
        not trusted from the column.

        The write path validates too (`embed_apps._clean_origins`), so this is
        defence in depth: a row inserted by a shell, a fixture or a future
        migration must not be able to produce a permissive or malformed
        directive. `*` is the case that matters — it would re-open framing to
        every site, which is exactly what `X-Frame-Options: DENY` was doing for
        us before the exemption.

        Order is preserved so the header is stable (and diffable) rather than
        set-shuffled.
        """
        return [o for o in (self.allowed_frame_origins or []) if is_valid_frame_origin(o)]


class AppCredentialAgent(models.Model):
    """One agent an embedding app is allowed to offer.

    The widget's picker asks a THREE-way question — agent x host x user — and
    nothing modelled it. `AppCredential` covers app x tenant (its domains and
    provisioning grant); `Agent.workspace` covers agent x tenant. The edge
    between an app and an agent did not exist, so a host chose its agent in its
    own settings (ace-web's `CANOPY_AGENT_SLUG`, default "ace") and canopy had
    no record of, or say in, the choice — which is also why canopy could not
    answer "which agents do I have here".

    Explicit rows rather than a list of slugs on `AppCredential`, for the reason
    `RunnerAssignment` replaced self-declared `capabilities.agents`: a real FK
    cannot name an agent that no longer exists, and it is queryable from both
    ends. And server-side only — the app is resolved from its own credential,
    never from request data, so one host cannot borrow another's allowlist.

    Not exclusive: the same agent may be offered by several apps.

    Keyed on `Agent` because that is what exists today. When an agent gains
    per-tenant/per-user INSTANCES this becomes the instance FK, and the
    intersection in `embed_api` keeps its shape — it just matches on any of an
    agent's tenants instead of its one.
    """

    app = models.ForeignKey(AppCredential, on_delete=models.CASCADE, related_name="allowed_agents")
    agent = models.ForeignKey("agents.Agent", on_delete=models.CASCADE, related_name="embedding_apps")
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+",
    )
    #: The agent this site's panel opens on when neither the page nor the person
    #: chose one. At most one per site, and always one of its allowed agents — a
    #: flag on the allowlist row rather than a column on the app, so taking the
    #: agent off the list takes the default with it.
    is_default = models.BooleanField(default=False)

    class Meta:
        db_table = "app_credential_agents"
        ordering = ["app_id", "agent_id"]
        constraints = [
            models.UniqueConstraint(fields=["app", "agent"], name="one_row_per_app_agent"),
            models.UniqueConstraint(fields=["app"], condition=models.Q(is_default=True),
                                    name="one_default_agent_per_app"),
        ]

    def __str__(self) -> str:  # pragma: no cover
        return f"{self.app.name}:{self.agent_id}"


class DelegatedToken(models.Model):
    """Short-lived bearer minted by token exchange: <app> acting as <user>.
    DB-backed (not JWT) so it is revocable and the table is the audit trail."""

    #: Every delegated token minted now starts with this, so it is recognisable on
    #: sight (secret scanners, the transcript scrubber) and `principal.resolve_bearer`
    #: looks it up in this table alone. Tokens minted before it are 43 bare
    #: characters and still resolve (`principal.LEGACY_LENGTH`).
    PREFIX = "cdt_"

    app = models.ForeignKey(AppCredential, on_delete=models.CASCADE, related_name="delegated_tokens")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="delegated_tokens")
    token_hash = models.CharField(max_length=64, unique=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)
    #: HOW the user was established, carried onto every turn they start
    #: (`initiator_assurance`). `delegated`: canopy minted it for a user already
    #: signed in to canopy (its own widget). `host_signed`: a host SITE
    #: signed an assertion about its visitor and canopy resolved them to an
    #: existing account (who-is-asking §2) — a weaker claim, which an agent's
    #: interface may treat as such.
    ASSURANCE_DELEGATED, ASSURANCE_HOST_SIGNED = "delegated", "host_signed"
    assurance = models.CharField(max_length=16, default=ASSURANCE_DELEGATED)
    #: Runner flags the SITE required of this visitor's conversations (its
    #: signed `canopy_runner_requirements` claim). Stamped onto every session
    #: this token starts or sends into. Empty for canopy's own widget.
    runner_requirements = models.JSONField(default=list, blank=True)
    #: The one agent the SITE bound this arrival to (its signed `canopy_agent`
    #: claim — a page that chose its agent). Set, the token reaches that agent's
    #: conversations only (`delegation.offered_for`); null, the site's whole
    #: allow-list, as before the claim existed.
    bound_agent = models.ForeignKey("agents.Agent", on_delete=models.CASCADE, null=True,
                                    blank=True, related_name="+")
    #: The host grant redeemed on the SAME arrival as this token (`HostGrant`), or
    #: null. It is the page's grant: what the panel on that page does in a
    #: conversation with this token is stamped with it (`canopy_sessions.services.
    #: note_host_grant`), so the agent reaches the site through the grant of the page
    #: the conversation is on — not whichever of the person's pages minted last.
    host_grant = models.ForeignKey("tokens.HostGrant", on_delete=models.SET_NULL, null=True,
                                   blank=True, related_name="+")
    #: Minted by canopy's OWN panel (`/api/embed/token`, a browser session only), never by
    #: a site's exchange. Such a token reaches the agents of every workspace its person is
    #: in, not only the site's list (`delegation.offered_agent_ids`): the person can already
    #: chat with them on canopy, and canopy is the host. Set on the token rather than read
    #: off the app, because a third-party site's app can carry the same "show on canopy's
    #: pages" box, and its visitors' tokens must not widen with it.
    own_panel = models.BooleanField(default=False)
    #: The workspace of the canopy page that minted it (`/w/<slug>/…`), when the person is
    #: in it: which agents the panel LISTS there. Display only; `own_panel` is the rule.
    page_workspace = models.CharField(max_length=100, blank=True, default="")
    #: `"<workspace>/<app key>"` when it was minted on a workspace app's page that the person may open
    #: (a member, or a guest whose scope names it): a conversation created with it is stamped with that app
    #: (`canopy_sessions.services.stamp_host_metadata` → `metadata.workspace_app`), which selects the
    #: agent's entry for that app and grants nothing (`apps/agents/app_entries.py`).
    page_app = models.CharField(max_length=150, blank=True, default="")
    #: `"<workspace>/<app key>"` on a token minted for ONE workspace app framed on a host site
    #: (`/embed/app`, `POST /api/embed/app-token`), exchanged from that site's own delegated token.
    #: Such a token reaches that app's own read/act routes and nothing else, not even the site's chat
    #: (`delegation.reaches_app`). Blank on every other token.
    app_scope = models.CharField(max_length=150, blank=True, default="")

    class Meta:
        db_table = "delegated_tokens"
        ordering = ["-created_at"]

    @classmethod
    def issue(cls, *, app, user, ttl_seconds, assurance: str = "delegated",
              runner_requirements=(), bound_agent=None, host_grant=None,
              own_panel=False, page_workspace="", page_app="", app_scope="", expires_at=None):
        from django.utils import timezone
        raw = cls.PREFIX + secrets.token_urlsafe(32)
        token = cls.objects.create(
            app=app, user=user, assurance=assurance,
            runner_requirements=list(runner_requirements), bound_agent=bound_agent,
            host_grant=host_grant, own_panel=own_panel, page_workspace=page_workspace, page_app=page_app,
            app_scope=app_scope, token_hash=hash_token(raw),
            expires_at=expires_at or timezone.now() + timezone.timedelta(seconds=ttl_seconds),
        )
        return raw, token

    @classmethod
    def lookup(cls, raw):
        """Resolve a raw delegated token, or None.

        Checks the APP's revocation as well as the token's expiry. Without that
        second clause, disconnecting a site did not disconnect it: revoking an
        `AppCredential` stopped it minting anything new and 404'd its embed
        shell, but every token it had already minted kept authenticating for up
        to its full hour. An open widget carried on reading and writing as the
        user, and the one endpoint that did check (`/api/embed/agents`, via
        `_acting_app`) made the gap look closed.

        Revocation is reached for when a secret has leaked. A control that
        takes an hour to take effect is not the control the button promises.
        """
        from django.utils import timezone
        if not raw:
            return None
        return (
            cls.objects.select_related("user", "app")
            .filter(token_hash=hash_token(raw),
                    expires_at__gt=timezone.now(),
                    app__revoked_at__isnull=True)
            .first()
        )


class EmbedAuditLog(models.Model):
    """Who acted as whom, through which embedding app, and from where.

    The credential surfaces wrote `logger.info` / `logger.warning` and nothing
    else. Application logs are the wrong home for this: they are not queryable
    per user or per app, they age out on a retention policy chosen for
    debugging, and on a container they are the first thing lost. The question an
    audit trail exists to answer — *did anything act as me, and what let it* —
    could not be asked at all.

    **Identifying strings are denormalised on purpose.** `user` and `app` are
    `SET_NULL`, so deleting either would otherwise erase the trail of what it
    did, which is the one thing an audit row must survive. `subject_email` and
    `app_name` are written at the time of the event and never updated: they
    record what was true then, not what is true now.

    Append-only by convention — nothing in canopy updates or deletes a row here.
    """

    # Identity flowed to someone.
    EXCHANGE = "exchange"          # a host asserted a user, and canopy believed it
    MINT = "mint"                  # canopy minted for its own signed-in user
    # The registration itself changed.
    CONNECT = "connect"
    UPDATE = "update"
    #: No longer written — sites have no secret to rotate. Kept so existing
    #: audit rows still render with their label.
    ROTATE = "rotate"
    DISCONNECT = "disconnect"
    EVENT_CHOICES = [
        (EXCHANGE, "Token exchange"),
        (MINT, "Session mint"),
        (CONNECT, "Site connected"),
        (UPDATE, "Site updated"),
        (ROTATE, "Secret rotated"),
        (DISCONNECT, "Site disconnected"),
    ]

    event = models.CharField(max_length=20, choices=EVENT_CHOICES, db_index=True)
    ok = models.BooleanField(default=True)
    #: Short machine-readable reason on a refusal (`bad_domain`, `revoked`, …).
    reason = models.CharField(max_length=64, blank=True, default="")

    app = models.ForeignKey(
        "AppCredential", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="audit_rows",
    )
    #: The app's name AS IT WAS. Survives the app being deleted.
    app_name = models.CharField(max_length=100, blank=True, default="", db_index=True)

    #: Whose identity was handed over (exchange/mint), or whose registration
    #: changed. Null for a refusal that never resolved a user.
    subject = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="embed_audit_subject_rows",
    )
    subject_email = models.CharField(max_length=254, blank=True, default="", db_index=True)

    #: Who performed the action, when that is a different person from the
    #: subject — an owner connecting a site, say. Null when they are the same.
    actor = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="embed_audit_actor_rows",
    )

    #: Client address as the app server saw it. Best-effort and spoofable
    #: upstream of a proxy — recorded because it is the only correlation
    #: available when a credential is suspected of leaking, not because it is
    #: evidence on its own.
    client_ip = models.GenericIPAddressField(null=True, blank=True)
    user_agent = models.CharField(max_length=300, blank=True, default="")
    detail = models.CharField(max_length=500, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        db_table = "embed_audit_log"
        ordering = ["-created_at"]
        # No composite indexes: app_name, subject_email, event and created_at each
        # carry their own, and prod never used a (column, -created_at) pair.

    def __str__(self):
        status = "ok" if self.ok else f"REFUSED({self.reason})"
        return f"[{status}] {self.event} {self.app_name} -> {self.subject_email}"


class ContactToken(models.Model):
    """A bearer for a CONTACT — someone with no canopy account at all.

    **Deliberately a separate model from `DelegatedToken`, not a nullable user
    on it.** A `DelegatedToken` resolves to a `User`, and every surface
    downstream applies that user's ACL. A contact has no ACL to apply, so a
    contact arriving through the same lookup would not be a smaller permission
    — it would be an unspecified one, and the code that received it was written
    for principals that have memberships.

    That is not hypothetical here. `Agent.workspace` was nullable once and six
    separate predicates independently grew a `workspace_id IS NULL` leg meaning
    *allow*, because a row with no tenant met code written for rows that have
    one (ARCHITECTURE.md). Two types cannot make that mistake: nothing that
    asks for a user can be handed a contact by accident.

    Same shape as `DelegatedToken` otherwise, and for the same reasons: opaque
    and hashed at rest so the table is not a credential store, short-lived, and
    resolvable only while both the app and the person behind it are in good
    standing.
    """

    #: Every contact token minted now starts with this, so it is recognisable on
    #: sight (secret scanners, the transcript scrubber) and `principal.resolve_bearer`
    #: looks it up in this table alone. Tokens minted before it are 43 bare
    #: characters and still resolve (`principal.LEGACY_LENGTH`).
    PREFIX = "ccon_"

    app = models.ForeignKey(AppCredential, on_delete=models.CASCADE, related_name="contact_tokens")
    contact = models.ForeignKey(
        "contacts.Contact", on_delete=models.CASCADE, related_name="tokens",
    )
    token_hash = models.CharField(max_length=64, unique=True, db_index=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)
    #: Runner flags the site required of this visitor's conversations — the
    #: same field, for the same reason, as `DelegatedToken.runner_requirements`.
    runner_requirements = models.JSONField(default=list, blank=True)
    #: The address a TRUSTED site (`AppCredential.asserts_verified_email`) signed
    #: `email_verified: true` for on THIS arrival, normalised; "" otherwise. Bound
    #: to the token, not the contact: `Contact.email` only ever fills a blank, so
    #: it cannot say which address was verified most recently, or by whom.
    verified_email = models.CharField(max_length=254, blank=True, default="")
    #: The agent the site bound this arrival to — the same field, for the same
    #: reason, as `DelegatedToken.bound_agent`.
    bound_agent = models.ForeignKey("agents.Agent", on_delete=models.CASCADE, null=True,
                                    blank=True, related_name="+")
    #: The host grant redeemed on the same arrival — the same field, for the same
    #: reason, as `DelegatedToken.host_grant`.
    host_grant = models.ForeignKey("tokens.HostGrant", on_delete=models.SET_NULL, null=True,
                                   blank=True, related_name="+")
    #: The RELAY CHANNEL the site signed for this arrival (`contract.CHANNEL_CLAIM`,
    #: e.g. `personalid`): the site carries this person's conversation server-to-server
    #: and the person never opens canopy. "" for a widget. Turns sent with the token
    #: are `relay:<site>:<channel>` (`initiator.channel`) and may name the
    #: `site_message` source (`Turn.RELAY_SEND_ORIGINS`).
    channel = models.CharField(max_length=32, blank=True, default="")

    class Meta:
        db_table = "contact_tokens"
        ordering = ["-created_at"]

    @classmethod
    def issue(cls, *, app, contact, ttl_seconds, runner_requirements=(), verified_email="",
              bound_agent=None, host_grant=None, channel=""):
        from django.utils import timezone

        raw = cls.PREFIX + secrets.token_urlsafe(32)
        token = cls.objects.create(
            app=app, contact=contact, runner_requirements=list(runner_requirements),
            bound_agent=bound_agent, host_grant=host_grant, channel=channel or "",
            verified_email=verified_email or "",
            token_hash=hash_token(raw),
            expires_at=timezone.now() + timezone.timedelta(seconds=ttl_seconds),
        )
        return raw, token

    @classmethod
    def lookup(cls, raw):
        """Resolve a raw contact token, or None.

        Three independent reasons to refuse, all in the one query so no caller
        can implement two of them: the token expired, the site was
        disconnected, or this particular person was blocked. The third is the
        reason blocking exists — refusing one visitor without disconnecting a
        whole site — and putting it here means it takes effect on the next
        request rather than whenever a view remembers to check.
        """
        from django.utils import timezone

        if not raw:
            return None
        return (
            cls.objects.select_related("contact", "contact__workspace", "app")
            .filter(
                token_hash=hash_token(raw),
                expires_at__gt=timezone.now(),
                app__revoked_at__isnull=True,
                contact__blocked_at__isnull=True,
            )
            .first()
        )


class HostGrant(models.Model):
    """A host's access token for ONE visitor, held by canopy and used by no one else.

    Host grant contract v1. At arrival the host issues an ID-JAG naming its own
    visitor; canopy redeems it at the host's token endpoint (`host_grants.py`)
    and gets back a short DPoP-bound access token for the host's MCP server.
    That token is this row. canopy-web's gateway (`host_gateway.py`, reached
    from canopy's MCP as `site_call`) attaches it — with a fresh DPoP proof —
    to calls the agent makes on that visitor's turn.

    **It never leaves canopy-web.** Not in the claim response, the caller
    envelope, the runner's profile, a log line or an audit row: on a laptop
    every session is the same OS user, so anything a runner holds is one hook
    away from the agent. Encrypted at rest (Fernet, like every stored
    credential here), and bound to canopy's DPoP key besides, so the
    ciphertext AND the key would both be needed.

    **Keyed to (site, the host's id for the visitor)** — the one identifier both
    sides agree on, asserted by the host in the same signed call. `contact` and
    `user` say which canopy principal that is, so a turn resolves its grant from
    who asked (`turn.initiator_*`), never from a session id a caller supplied.

    **One row per arrival, not per visitor.** Each page's panel arrives on its own
    (and re-arrives every few minutes), and a host may hold a grant to what THAT
    page shows (connect-labs holds a data page's agent to its selection). Kept as
    one row per visitor, the latest arrival from ANY of their pages overwrote it,
    and a conversation on one page read through another page's grant. So each
    arrival is its own row, the token minted with it points at it
    (`DelegatedToken.host_grant`), and a conversation remembers the grant of the
    page that last acted in it (`host_grants.grant_for(session=)`). Expired rows
    are pruned at the visitor's next arrival.

    There is no refresh token and no fallback: when `expires_at` passes, the
    host is out of reach for that visitor until they are back on the page and
    the widget re-mints (a fresh ID-JAG arrives with it). The panel asks its host
    for a grant only once the person has sent a message in it, and the person can
    see their live grants and stop any of them (`revoked_at`,
    `host_grants.revoke`): a revoked grant is refused at once by the gateway and
    by Views, exactly like an expired one.

    **Nothing uses a grant until the person confirmed it with their passkey**
    (`confirmed_at`, `host_grants.confirm`), and it lasts `CONFIRM_SECONDS` from that
    touch: a re-mint of the same page inherits the confirmation and its end, never
    extends it. Only a canopy user has a passkey, so a contact never holds one.
    """

    app = models.ForeignKey(AppCredential, on_delete=models.CASCADE, related_name="host_grants")
    #: The host's own id for the visitor — the ID-JAG's `sub`, which the
    #: contract requires to equal the arrival assertion's `sub`.
    subject = models.CharField(max_length=200)
    contact = models.ForeignKey("contacts.Contact", on_delete=models.CASCADE, null=True,
                                blank=True, related_name="host_grants")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, null=True,
                             blank=True, related_name="host_grants")
    #: Fernet ciphertext (apps.common.encryption). Never logged, never returned.
    access_token_enc = models.TextField()
    #: What the host granted for the page the visitor was on (space-separated).
    scope = models.CharField(max_length=500, blank=True, default="")
    #: The resource the token is audience-bound to, as redeemed. The gateway
    #: refuses when it no longer equals the site's configured resource.
    resource = models.URLField(max_length=500)
    #: The thumbprint of the DPoP key the token is bound to. A rotated DPoP key
    #: makes every stored token useless, and this says so instead of a 401.
    dpop_jkt = models.CharField(max_length=64)
    #: The runner requirements (`sensitive_data`) of the arrival that minted this grant.
    #: A grant is per arrival, NOT per conversation, so it can be reached from a
    #: conversation no sensitive-data arrival ever stamped; the gateway enforces these
    #: alongside the session's own and stamps them onto it.
    runner_requirements = models.JSONField(default=list, blank=True)
    #: The agent the arrival that minted this grant was BOUND to (`canopy_agent`):
    #: the page chose it, and granted these scopes with it in mind. Only that
    #: agent's turns and Views reach the grant. Null = an unbound arrival, usable
    #: by any agent the site offers — `host_grants.grant_for` prefers the bound one.
    agent = models.ForeignKey("agents.Agent", on_delete=models.CASCADE, null=True, blank=True,
                              related_name="+")
    expires_at = models.DateTimeField(db_index=True)
    #: When the person stopped it (the panel's "Stop", or Settings). A revoked
    #: grant is never used again; its access token is wiped at the same moment.
    revoked_at = models.DateTimeField(null=True, blank=True)
    #: When the person confirmed this page's permission with their passkey. Null =
    #: not confirmed: the gateway and Views refuse it as if there were none.
    confirmed_at = models.DateTimeField(null=True, blank=True)
    #: How long that confirmation lasts when the person asked for LESS than the usual
    #: 30 minutes (`host_grants.confirm`, a debugging aid: see how a page behaves when
    #: its window ends without waiting for it). Null = the usual window.
    window_seconds = models.PositiveIntegerField(null=True, blank=True)
    #: When an agent's turn first needed this unconfirmed permission (`host_grants.ask`).
    #: The panel asks the person for their passkey only then, never merely because
    #: they sent: most turns never act as them.
    requested_at = models.DateTimeField(null=True, blank=True)
    #: What the agent said it needs it for, in its own words — shown in the prompt,
    #: so the person decides knowing what they are agreeing to.
    requested_reason = models.CharField(max_length=300, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "host_grants"
        # One row per arrival (see the class docstring); the visitor's grants at a
        # site are read newest first.
        indexes = [models.Index(fields=["app", "subject", "-updated_at"], name="host_grant_visitor_idx")]

    def __str__(self) -> str:  # pragma: no cover - never shows the token
        return f"host grant {self.app_id}:{self.subject} scope={self.scope!r}"


class HcpFrameProof(models.Model):
    """A single-use proof that a request about a contact's HCP came from a human in
    canopy's OWN frame, not from the site that framed it (`contact_hcp_api`).

    The site holds the visitor's contact token — it minted it — so the token alone
    cannot tell the visitor's act from the site's call. A proof is minted only to a
    request that carries canopy's frame cookie (set by the embed shell, HttpOnly,
    partitioned) and that the browser marks same-origin; it is bound to that cookie
    and that contact, lives minutes, and is spent by the call it authorizes. Hashed
    at rest like every other bearer here.
    """

    contact = models.ForeignKey("contacts.Contact", on_delete=models.CASCADE, related_name="+")
    proof_hash = models.CharField(max_length=64, unique=True)
    cookie_hash = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)
    used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "hcp_frame_proofs"


def _sign_off_id() -> str:
    return "so_" + secrets.token_urlsafe(16)


class SiteSignOff(models.Model):
    """A host site asking a person to approve ONE action with their passkey
    (`apps/host_grants/sign_offs.py`).

    The site signs the request; who may approve is canopy's answer
    (`sign_offs.approvers_for`), asked again when someone decides. An approval is a
    JWS canopy signs from the row (`approval_jti`, `decided_at`), never stored: the
    site may collect it by polling until it expires, ten minutes after the decision.
    """

    SUBJECT, AGENT_ADMINS = "subject", "agent_admins"
    APPROVERS = [(SUBJECT, "The subject approves their own"), (AGENT_ADMINS, "The agent's owner or admins")]
    OPEN, APPROVED, DECLINED = "open", "approved", "declined"
    STATES = [(OPEN, "Open"), (APPROVED, "Approved"), (DECLINED, "Declined")]

    #: Opaque and unguessable: it is in the approve link.
    id = models.CharField(primary_key=True, max_length=40, default=_sign_off_id, editable=False)
    app = models.ForeignKey(AppCredential, on_delete=models.CASCADE, related_name="sign_offs")
    #: The account the site acts for, as the site knows it (lower-cased email).
    subject = models.CharField(max_length=254)
    action_key = models.CharField(max_length=100)
    action_title = models.CharField(max_length=200)
    action_detail = models.TextField(blank=True, default="")
    site_ref = models.CharField(max_length=128)
    return_url = models.URLField(max_length=2000)
    approvers = models.CharField(max_length=16, choices=APPROVERS)
    #: The agent asked for, when `approvers` is AGENT_ADMINS.
    agent = models.ForeignKey("agents.Agent", null=True, blank=True, on_delete=models.CASCADE, related_name="+")
    state = models.CharField(max_length=16, choices=STATES, default=OPEN)
    decided_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                   on_delete=models.SET_NULL, related_name="+")
    decided_at = models.DateTimeField(null=True, blank=True)
    #: The approval's `jti`: every copy canopy hands out is the same approval.
    approval_jti = models.CharField(max_length=64, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)

    class Meta:
        db_table = "site_sign_offs"
        indexes = [models.Index(fields=["app", "subject", "-created_at"], name="site_sign_off_subject_idx")]

    def __str__(self) -> str:  # pragma: no cover
        return f"sign-off {self.id} {self.action_key} for {self.subject} [{self.state}]"

    def state_now(self, now=None) -> str:
        """`open`, `approved`, `declined`, or `expired` (open past `expires_at`)."""
        if self.state == self.OPEN and self.expires_at <= (now or timezone.now()):
            return "expired"
        return self.state


class HostReplyDelivery(models.Model):
    """One reply post to a host site's `reply_webhook_url`, delivered at most once.

    Inserted BEFORE the first attempt under a unique `(turn, seq)` (and one `ended` row
    per turn), so a re-delivered signal or two processes handling the same turn cannot
    both post — the same rule as `slack.SlackRelayPost`. Unlike Slack, a failed post is
    retried with backoff (`reply_relay.BACKOFF`): the host is the person's only way to
    hear the reply. The host treats `(turn, seq)` as its idempotency key, so a retry
    that reached it twice is one reply.

    `text` holds what the agent said only until it is delivered or given up on, then it
    is emptied; a person deleting the conversation's words empties it too.
    """

    app = models.ForeignKey(AppCredential, on_delete=models.CASCADE, related_name="reply_deliveries")
    turn = models.ForeignKey("harness.Turn", on_delete=models.CASCADE, related_name="host_replies")
    seq = models.PositiveIntegerField()
    ended = models.BooleanField(default=False)
    text = models.TextField(blank=True, default="")
    #: The turn's end, when it did not finish well (`failed`, `cancelled`, `lost`, `missed`).
    error = models.CharField(max_length=32, blank=True, default="")
    attempts = models.PositiveSmallIntegerField(default=0)
    next_attempt_at = models.DateTimeField(default=timezone.now, db_index=True)
    delivered_at = models.DateTimeField(null=True, blank=True)
    abandoned_at = models.DateTimeField(null=True, blank=True)
    #: The last attempt's answer (`HTTP 503`, `ConnectionError: …`); never a credential.
    last_status = models.CharField(max_length=200, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "host_reply_deliveries"
        ordering = ["created_at"]
        constraints = [
            models.UniqueConstraint(fields=["turn", "seq"], name="host_reply_once_per_seq"),
            models.UniqueConstraint(fields=["turn"], condition=Q(ended=True),
                                    name="host_reply_one_end_per_turn"),
        ]


class AgentStoredLoginUse(models.Model):
    """Uses of an agent's STORED canopy login, aggregated (`apps/tokens/stored_login.py`).

    The stored login is the agent's long-lived `PersonalToken` for `Agent.user` (the vault's
    `CANOPY_WEB_PAT`, minted by `mint_agent_canopy_token` and renewed by `pat_rotation`), as
    opposed to the login canopy-web issues for one turn or one session (a `TurnAgentToken`
    row). It is a fallback under review: every use is recorded here so its owner can see
    which are legitimate before it goes. Recording changes nothing and refuses nothing.

    One row per (agent, token, day, method, route template, via, client, address, fallback
    reason, turn id) — `key` is the sha256 of those — with when it was first and last seen
    that day and how many times. Never a token value.
    """

    key = models.CharField(max_length=64, unique=True)
    agent = models.ForeignKey("agents.Agent", on_delete=models.CASCADE, related_name="stored_login_uses")
    token = models.ForeignKey(PersonalToken, on_delete=models.SET_NULL, null=True, blank=True,
                              related_name="stored_login_uses")
    day = models.DateField()
    method = models.CharField(max_length=10)
    #: The URL pattern the request matched (`api/agents/<slug>/…`), never the raw path.
    route = models.CharField(max_length=300)
    #: `rest`, or `mcp` for a canopy-web MCP tool call (its in-process REST request).
    via = models.CharField(max_length=8, default="rest")
    #: What the request said it is, as `PersonalToken.last_used_client`.
    client = models.CharField(max_length=200, blank=True, default="")
    ip = models.CharField(max_length=64, blank=True, default="")
    #: The client's `X-Canopy-Login-Fallback`: why it used the stored login ("" when unsaid).
    reason = models.CharField(max_length=64, blank=True, default="")
    #: The client's `X-Canopy-Turn-Id`, when it sent one.
    turn_id = models.CharField(max_length=64, blank=True, default="")
    first_seen = models.DateTimeField()
    last_seen = models.DateTimeField()
    count = models.PositiveIntegerField(default=0)
    #: The HTTP status of the last recorded use.
    last_status = models.PositiveSmallIntegerField(default=0)

    class Meta:
        db_table = "agent_stored_login_uses"
        ordering = ["-last_seen"]
        indexes = [models.Index(fields=["agent", "-last_seen"]),
                   models.Index(fields=["-last_seen"])]

    def __str__(self) -> str:  # pragma: no cover
        return f"stored-login:{self.agent_id} {self.method} {self.route} x{self.count}"


class SiteClaudeCall(models.Model):
    """One call a host site made to Claude through canopy (`apps/host_grants/site_claude.py`):
    which site, which model, what it used and how it ended. Never the prompt or the answer."""

    app = models.ForeignKey(AppCredential, on_delete=models.SET_NULL, null=True, blank=True,
                            related_name="claude_calls")
    #: The site's name as it was, so what it spent outlives its registration.
    app_name = models.CharField(max_length=100, db_index=True)
    #: Which of Anthropic's endpoints: `v1/messages`.
    endpoint = models.CharField(max_length=120)
    #: The model that answered; blank when none did.
    model = models.CharField(max_length=120, blank=True, default="")
    #: The HTTP status the site got.
    status = models.PositiveSmallIntegerField()
    #: Anthropic's error type, or `interrupted` when the site hung up.
    error = models.CharField(max_length=60, blank=True, default="")
    input_tokens = models.PositiveIntegerField(default=0)
    output_tokens = models.PositiveIntegerField(default=0)
    cache_creation_input_tokens = models.PositiveIntegerField(default=0)
    cache_read_input_tokens = models.PositiveIntegerField(default=0)
    ms = models.PositiveIntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "site_claude_calls"
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["app", "-created_at"])]

    def __str__(self) -> str:  # pragma: no cover
        return f"{self.app_name} {self.endpoint} {self.model} {self.status}"

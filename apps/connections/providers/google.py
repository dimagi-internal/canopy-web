"""Google (Gmail, Calendar): OAuth 2.0 web-server flow with PKCE, against a
workspace's own Google Cloud OAuth client.

What differs from the generic provider: a refresh token is only issued with
`access_type=offline`, and only re-issued on a later connect with
`prompt=consent`; the refresh response omits `refresh_token` (it does not
rotate, so the stored one is kept); the token response carries `expires_in`;
the API host is fixed (no per-account `instance_url`); and identity is the
OpenID Connect userinfo (`sub`, a verified `email`).

Any Google account may connect by default — a Workspace account of any
organisation or a personal @gmail.com one. A workspace narrows that with the
`allowed_domains` option (exact domains: `dimagi.com` does not admit
`mail.dimagi.com`). An account is admitted when its address's domain is listed
and Google's `hd` (its Workspace's primary domain) is listed too; a user on an
organisation's secondary domain therefore needs both listed. An agent must connect its own Google account
(`Agent.google_identity()`) when it has one.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

import requests
from django.utils import timezone

from .base import Access, Identity, OptionField, Provider, ProviderError, TokenResponse

AUTHORIZE_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
USERINFO_URL = "https://openidconnect.googleapis.com/v1/userinfo"
#: What an access token carries and how long it lives: asked of a token the person's browser hands over.
TOKENINFO_URL = "https://oauth2.googleapis.com/tokeninfo"

_SCOPE = "https://www.googleapis.com/auth/"
USERINFO_EMAIL = f"{_SCOPE}userinfo.email"

# Google's consumer-account domains. No Workspace organisation owns them, so an
# account there carries no `hd`, and the address is the only thing to match.
CONSUMER_DOMAINS = frozenset({"gmail.com", "googlemail.com"})

# One DNS name: dot-separated labels of letters, digits and inner hyphens, a
# letter-led last label, at most 253 characters.
_DOMAIN = re.compile(r"(?=.{1,253}\Z)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")


def _domains(value: Any) -> tuple[str, ...]:
    """The `allowed_domains` option as a tuple of lowercase domains (empty: any)."""
    return tuple(d for d in re.split(r"[\s,]+", str(value or "").lower()) if d)


class GoogleProvider(Provider):
    name = "google"
    title = "Google"
    scopes = ("openid", USERINFO_EMAIL)
    browser_signin = True
    browser_account_switch = ("The extension signs in to Google with the account this Chrome profile is signed in to. "
                              "Open Canopy in a Chrome profile signed in with your own account.")
    # Without both, the userinfo lookup cannot say whose account this is.
    required_scopes = ("openid", USERINFO_EMAIL)
    scope_choices = {
        f"{_SCOPE}gmail.readonly": "Read mail",
        f"{_SCOPE}gmail.compose": "Write drafts",
        f"{_SCOPE}gmail.send": "Send mail",
        f"{_SCOPE}gmail.modify": "Label and archive mail",
        f"{_SCOPE}calendar.readonly": "Read calendars",
        # An agent reading a meeting transcript's Doc in a turn, on a connection the person lent it; and a
        # screen reading the viewer's Sheets and Docs (`calls.GOOGLE_RULES`), which both APIs accept it for.
        f"{_SCOPE}drive.readonly": "Read files in Drive",
        # A screen listing a folder tree and changing files' labels as the viewer (`calls.GOOGLE_RULES`).
        f"{_SCOPE}drive.metadata": "See and change file details and labels in Drive (not contents)",
        f"{_SCOPE}calendar.events": "Edit calendar events",
        # The Sales app's writes from screens (`calls.GOOGLE_RULES`): Sheets values (Motions, the Email
        # Logger's reconcile, Coach, snippets) and an outreach Doc made and filled (Compose).
        f"{_SCOPE}spreadsheets": "Read and change spreadsheets",
        f"{_SCOPE}documents": "Read and change documents",
        f"{_SCOPE}drive.file": "Create files in Drive (and use only those)",
    }
    scope_areas = {
        **{f"{_SCOPE}gmail.{s}": "Gmail" for s in ("readonly", "compose", "send", "modify")},
        **{f"{_SCOPE}calendar.{s}": "Calendar" for s in ("readonly", "events")},
        **{f"{_SCOPE}drive.{s}": "Drive" for s in ("readonly", "metadata", "file")},
        f"{_SCOPE}documents": "Docs",
        f"{_SCOPE}spreadsheets": "Sheets",
    }
    rotates_refresh_token = False
    # Revoking at Google ends every token of that account on this OAuth client, so
    # a grant refused at connect is only dropped: other connections may hold one.
    revokes_refused_grant = False
    temporary_access = True
    server_use_default = False
    # A screen's Google call (Drive, Gmail, Calendar, Sheets, Docs) never uses a sealed connection: only
    # the viewer's own short-lived access (`calls.TEMPORARY_ONLY`, `temporary.for_screens`), so there is
    # no switch to show. Turning this on is the whole of letting canopy-web use a person's stored Google
    # connection: Settings then shows "canopy-web can use this", and a screen with no hour live calls on
    # the stored connection with that switch on (`call_service._on_temporary`). See
    # docs/architecture/vault-connections.md § Calls from screens.
    server_calls = False
    # One OAuth client for people and one for agents (`Provider.audiences`): Google asks a client that agents use
    # to be marked "Use this client for an AI-powered agent", and its hosted Workspace MCP servers
    # (docs/architecture/vault-connections.md) take a token only from such a client, so only connections made
    # with the `agents` app are offered them.
    audiences = ("people", "agents")
    # How each audience's app and its connections are named on screen: "Google (Human)", "Google (AI)".
    audience_labels = {"people": "Human", "agents": "AI"}
    mcp_catalog = "google"
    reaches_people = frozenset({"send_message", "reply", "forward", "share_file", "request_access"})
    option_fields = (
        # Empty (the default): any Google account, including personal @gmail.com
        # ones and other organisations' Workspace accounts.
        OptionField("allowed_domains", "Allowed email domains", "text",
                    help="Comma-separated, e.g. dimagi.com, dimagi-ai.com. Blank allows any Google "
                         "account. Each domain is matched exactly (not its subdomains), and must be "
                         "the account's Google Workspace (a user on an organisation's secondary "
                         "domain needs its primary domain listed too); gmail.com admits personal "
                         "accounts."),
    )
    # No locked options: the authorization server is always Google's, so nothing
    # here says which server a grant belongs to. `allowed_domains` may change while
    # connections exist; it gates NEW connects only — a connection made before a
    # domain was dropped keeps working until someone disconnects it.
    locked_options = ()

    @classmethod
    def clean_options(cls, raw):
        cleaned = super().clean_options(raw)
        domains = tuple(dict.fromkeys(_domains(cleaned.get("allowed_domains"))))
        bad = [d for d in domains if not _DOMAIN.match(d)]
        if bad:
            raise ValueError(f"Not a domain: {', '.join(bad)} (write a non-ASCII domain in its "
                             "punycode xn-- form)")
        if domains:
            cleaned["allowed_domains"] = ", ".join(domains)
        else:
            cleaned.pop("allowed_domains", None)
        return cleaned

    @property
    def allowed_domains(self) -> tuple[str, ...]:
        return _domains(self.options.get("allowed_domains"))

    def authorize_url_base(self) -> str:
        return AUTHORIZE_URL

    def token_url(self) -> str:
        return TOKEN_URL

    def revoke_url(self) -> str:
        # Google revokes by `token` alone and ignores the client credentials the
        # base sends with it (RFC 7009 shape), which is harmless.
        return REVOKE_URL

    def temporary_params(self) -> Mapping[str, str]:
        # `online` is what makes Google issue no refresh token. It overrides `offline` below.
        return {"access_type": "online", "prompt": "consent"}

    def authorize_params(self, *, owner_kind, owner) -> Mapping[str, str]:
        # `offline` is what makes Google issue a refresh token; `consent` makes it
        # issue one again on a reconnect (it otherwise only does on the first grant).
        params = {"access_type": "offline", "prompt": "consent"}
        if owner_kind == "agent":
            # The admin's browser is usually signed in to the admin's own Google
            # account: make Google offer the account choice, pre-filled with the agent's.
            params["prompt"] = "consent select_account"
            hint = owner.google_identity() if owner is not None else ""
            if hint:
                params["login_hint"] = hint
        # `hd` only narrows the account chooser, and only to one hosted (Workspace)
        # domain; the domain rule itself is enforced by `check_owner`.
        if len(self.allowed_domains) == 1 and self.allowed_domains[0] not in CONSUMER_DOMAINS:
            params["hd"] = self.allowed_domains[0]
        return params

    def identity(self, token: TokenResponse) -> Identity:
        resp = self._call(
            requests.get, USERINFO_URL, "identity lookup",
            headers={"Authorization": f"Bearer {token.access_token}", "Accept": "application/json"},
        )
        if resp.status_code != 200:
            raise self._error(resp, "identity lookup")
        body = self._json(resp, "identity lookup")
        sub, email = str(body.get("sub") or ""), str(body.get("email") or "").strip().lower()
        if not sub or not email:
            raise ProviderError("Google identity response had no sub/email")
        # A boolean in the userinfo response; older Google responses sent the string.
        if body.get("email_verified") not in (True, "true"):
            raise ProviderError(f"Google has not verified {email}")
        return Identity(account_id=sub, label=email, email=email,
                        hosted_domain=str(body.get("hd") or "").strip().lower())

    def check_browser_token(self, token, extra, user, surface) -> Access:
        """Google's own word on the token (tokeninfo, the token in the body, never a URL): the scopes it carries
        must cover this app's; then whose it is, through the same userinfo lookup a connect uses (`identity`, a
        verified email and its Workspace domain), which must be the person's own (`_browser_owner`). Google's
        hosts are fixed, so a sign-in naming an address of its own is refused."""
        if extra:
            raise ProviderError("A Google sign-in names no address of its own", code="wrong_account")
        resp = self._call(requests.post, TOKENINFO_URL, "token check", data={"access_token": token},
                          headers={"Accept": "application/json"})
        if resp.status_code in (400, 401):
            raise ProviderError("Google no longer takes this sign-in", code="session_ended")
        if resp.status_code != 200:
            raise self._error(resp, "token check")
        scopes = tuple(sorted(str(self._json(resp, "token check").get("scope") or "").split()))
        if not scopes or self.missing_scopes(scopes):
            raise ProviderError("This Google sign-in lacks a permission this app needs", code="insufficient_scope")
        now = timezone.now()
        self._browser_owner(self.identity(TokenResponse(access_token=token, refresh_token="", expires_at=now,
                                                        instance_url="")), user)
        return Access(token, "", "")

    def check_owner(self, identity: Identity, *, owner_kind, owner) -> None:
        email = identity.email
        allowed = self.allowed_domains
        domain = email.rpartition("@")[2]
        # An allowed domain admits an account only when Google says the account
        # belongs to a Workspace we allow (`hd`), not merely because its address
        # is there: a consumer Google account can be registered with any verified
        # address, such as a former employee's still-working one. An organisation's
        # user on a secondary domain carries the primary domain as `hd`, so `hd`
        # may be any allowed domain, but the address's own domain must be allowed
        # too. gmail.com and googlemail.com have no Workspace, so for them the
        # address is the match.
        if allowed and (domain not in allowed
                        or (domain not in CONSUMER_DOMAINS and identity.hosted_domain not in allowed)):
            raise ProviderError(f"{email} is not a Google account of {', '.join(allowed)}",
                                code="wrong_account")
        if owner_kind == "agent" and owner is not None:
            expected = owner.google_identity()  # already lowercase
            if expected and email != expected:
                raise ProviderError(f"signed in as {email}, not {expected}", code="wrong_account")

"""Where the token for one screen's call comes from: the only thing that differs between the ways a call runs.

`call_service.call` checks a screen's call (session, surface, allowlist, declaration, `GUARDED_OBJECTS`), picks
ONE `AccessSource` (`call_service._access_source`, the server's only branch on how a call is authorised), and
hands it to `call_service._call_on_source`, which does everything after that the same way whatever the source:
the operation lease for a write, the in-flight limit, the request, one renewal on a 401, the answer's checks and
the audit. So a check, limit, audit line or message that exists for one source and not the others is in the
wrong place: it belongs in `_call_on_source`, or in what is checked before the source is picked.

What a source says:

- `token()`: the `server_tokens.Access` to send now, or `Ended` (nothing can make one any more).
- `renew()`: a fresh `Access` after the provider refused the last one (a 401), or `Ended`.
- `subject`: whose account it is, for the audit line (`services.record`).
- `ended_error()`: what the screen is told when it has ended: always code `session_ended`.
- `used()`: called once a request has gone out on it (what Settings shows as last used, where kept).

The sources:

- `GrantSource`: the viewer's own grant for this screen (`temporary.TemporaryAccess`, `temporary.for_screens`):
  an access token alone for a short while, or, for a provider whose grants renew (`Provider.temporary_renews`),
  for as long as they chose, renewed by its refresh token (`temporary.current`, `temporary.renewed`).
- `ConnectionSource`: a stored connection canopy-web may open (`server_tokens.access`): the viewer's own with
  "canopy-web can use this" on, an agent's shared with the screen, or an agent's own when its own login is the
  viewer (`agent_logins`). A 401 forgets this minute's token once
  (`server_tokens.forget`).
- `BrowserSource`: an access token the person's browser handed over with this call (the Dimagi Canopy extension
  holds their sign-in), accepted only when they chose that path (`choices.accepts_browser_tokens`) and the
  provider's own `check_browser_token` passes (their own account, this workspace's address), used for this call
  and forgotten: never stored, logged, audited or answered. Only the browser can renew it.

Docs: docs/architecture/vault-connections.md § Calls from screens.
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import replace
from typing import Protocol

from django.core.cache import cache
from django.utils import timezone

from apps.workspaces.models import Workspace

from . import choices, providers, screen_scopes, server_key, server_tokens, services, temporary
from .models import Connection

#: What Settings shows as last used is written at most this often per connection.
LAST_USED_EVERY_SECONDS = 60


class Ended(Exception):  # noqa: N818 — the name is the interface
    """Nothing can give this source a usable token any more: its grant or session has ended."""


def title(provider: str) -> str:
    return getattr(providers.CLASSES.get(provider), "title", provider)


class AccessSource(Protocol):
    provider: str
    #: What the audit says the call ran on: `grant`, `connection` or `browser`.
    via: str

    @property
    def subject(self) -> services.Subject: ...

    def token(self) -> server_tokens.Access: ...

    def renew(self) -> server_tokens.Access: ...

    def ended_error(self) -> services.ConnectionError: ...

    def used(self) -> None: ...


def grant_for(user, provider: str, surface) -> temporary.TemporaryAccess | None:
    """The viewer's grant for THIS screen (`temporary.for_screens`): an app page's, made for that app; a
    screen in no app's, made for such screens. Never another app's."""
    return temporary.for_screens(user, provider, surface.workspace, temporary.surface_for_app(surface))


class GrantSource:
    """The viewer's own grant for this screen (`grant_for`), never a stored connection."""

    via = "grant"

    def __init__(self, row: temporary.TemporaryAccess, provider: str, workspace: str) -> None:
        self.row = row
        self.provider = provider
        self.workspace = workspace

    @classmethod
    def for_screen(cls, user, provider: str, surface) -> GrantSource:
        """The viewer's grant for `surface`, or the refusal that says to allow one: `not_configured` when
        the workspace has no app for `provider` (no grant could ever be made, so no link that starts one),
        `not_connected` when there is none, `scope_added` when the app now asks for more than was allowed
        (so a write is never spent on a call the provider would refuse)."""
        name = title(provider)
        # No app here means no grant can ever be made: say so, without the link that grants one, or the
        # page loops through a start that lands straight back on it.
        services.app_serving(surface.workspace, provider, audience=services.audience_for(provider, "user"))
        row = grant_for(user, provider, surface)
        if row is None:
            raise services.NotConnected(f"This page needs your {name} for the next hour. Allow it, then try again.")
        # An hour allowed before the app's admin ticked another permission, or before the app declared a call
        # that needs one: the provider would refuse what needs it, so ask again now rather than spend a write
        # on a call bound to be refused.
        only = screen_scopes.needed(surface, provider, tuple(row.app.extra_scopes))
        if providers.for_app(row.app).missing_scopes(tuple(row.scopes.split()), only):
            again = services.ConnectionError("scope_added", f"This page now needs more of your {name} than you "
                                                            "allowed. Allow it again, then try again.")
            again.connect_again = True
            raise again
        return cls(row, provider, surface.workspace)

    @property
    def subject(self) -> services.Subject:
        # Recorded against the workspace the screen is in, which a parent's shared app is not.
        row = self.row
        where = (row.app.workspace if row.app.workspace_id == self.workspace
                 else Workspace.objects.filter(slug=self.workspace).first() or row.app.workspace)
        return replace(temporary._subject(row), workspace=where)

    def _access(self) -> server_tokens.Access:
        return server_tokens.Access(temporary.token_of(self.row), self.row.instance_url, "")

    def token(self) -> server_tokens.Access:
        try:
            self.row = temporary.current(self.row)
        except temporary.Ended:
            raise Ended from None
        return self._access()

    def renew(self) -> server_tokens.Access:
        """Only a grant holding a refresh token renews; an access token alone has ended."""
        try:
            self.row = temporary.renewed(self.row, self.row.token)
        except temporary.Ended:
            raise Ended from None
        return self._access()

    def ended_error(self) -> services.ConnectionError:
        name = title(self.provider)
        ended = services.ConnectionError("session_ended", f"Your hour of {name} for this page has ended. "
                                                          "Allow it again, then try again.")
        ended.connect_again = True
        return ended

    def used(self) -> None:
        pass


class ConnectionSource:
    """A stored connection canopy-web may open (`server_tokens.access`): whose, and whether it may, was
    decided before (`call_service._viewer_connection`, `_shared_connection`)."""

    via = "connection"

    def __init__(self, conn: Connection) -> None:
        self.conn = conn
        self.provider = conn.provider
        self._last: server_tokens.Access | None = None

    @property
    def subject(self) -> services.Subject:
        """A person's connection too is recorded in the connection's workspace: `Subject.of` has none for
        one, and who changed what from which screen is the workspace's history."""
        return replace(services.Subject.of(self.conn), workspace=self.conn.app.workspace)

    def token(self) -> server_tokens.Access:
        try:
            self._last = server_tokens.access(self.conn)
        except server_key.Unavailable:
            raise services.ConnectionError("try_again", "canopy-web can't open this connection right now; try "
                                                        "again in a moment.") from None
        return self._last

    def renew(self) -> server_tokens.Access:
        """Whatever newer token is stored, or a forced refresh if this minute's is unspent
        (`server_tokens.forget`); else it has ended."""
        if self._last is None or not server_tokens.forget(self.conn, self._last.digest):
            raise Ended
        return self.token()

    def ended_error(self) -> services.ConnectionError:
        what = f"{title(self.provider)} ended this connection's session."
        ended = services.ConnectionError("session_ended", what)
        ended.what = what
        return ended

    def used(self) -> None:
        """What Settings shows as last used, at most once a minute per connection."""
        if cache.add(f"connections:last_used:{self.conn.pk}", 1, timeout=LAST_USED_EVERY_SECONDS):
            Connection.objects.filter(pk=self.conn.pk).update(last_used_at=timezone.now())


#: An access token as OAuth providers spell them (letters, digits and `._~+/=!-`): nothing that could
#: become another header or a line of its own. The request's own size limit bounds the length.
_TOKEN = re.compile(r"[A-Za-z0-9._~+/=!-]{1,4096}")


def _workspace(slug: str):
    return Workspace.objects.filter(slug=slug).first()


#: How long a browser token's check is trusted before it is asked again: short, since only the browser knows
#: when the sign-in ends, and the provider's own refusal ends a call sooner anyway.
BROWSER_CHECK_SECONDS = 300


def not_chosen(provider: str) -> services.ConnectionError:
    """A page brought the browser's answer (a token, or why there is none) but the person chose canopy-web: the page
    is behind (it was open when they switched). Refused as `browser_not_chosen`, which the page answers by reading
    the choice again and calling on canopy-web's way; the person's choice, kept here, is what counts."""
    return services.ConnectionError(
        "browser_not_chosen", f"Your apps reach {title(provider)} through canopy-web, not the Dimagi Canopy extension. "
                              "You can change that in the extension's side panel, under Sign-ins.")


class BrowserSource:
    """An access token the person's browser handed over for this call: the Dimagi Canopy extension holds their
    sign-in (docs/architecture/vault-connections.md § Signed in through the extension). Generic: what makes a
    token acceptable is the provider's own `check_browser_token` (its registry flag `browser_signin`), and no
    provider is named here.

    Checked once, before anything is spent (`checked`): the person chose the extension's path, the provider takes
    browser sign-ins, the token is shaped like one, and the provider's check passes (the person's own account,
    an address that is this workspace's own). A pass is remembered for `BROWSER_CHECK_SECONDS` under a hash of
    the token, never the token. canopy-web keeps nothing else: the token lives in this object for this call."""

    via = "browser"

    def __init__(self, provider: str, access: server_tokens.Access, user, workspace: str) -> None:
        self.provider = provider
        self._access = access
        self._user = user
        self._workspace = workspace

    def __repr__(self) -> str:  # never the token
        return f"BrowserSource({self.provider}, user:{self._user.pk})"

    @classmethod
    def checked(cls, user, provider: str, surface, token: str, extra: dict | None) -> BrowserSource:
        name = title(provider)
        if not choices.accepts_browser_tokens(user):
            raise not_chosen(provider)
        p = providers.for_app(services.app_serving(surface.workspace, provider,
                                                   audience=services.audience_for(provider, "user")))
        if not p.browser_signin:
            raise services.ConnectionError("not_allowed", f"{name} can't be signed in to from the browser.")
        if not isinstance(token, str) or not _TOKEN.fullmatch(token):
            raise services.ConnectionError("not_allowed", f"That isn't a {name} sign-in.")
        extra = dict(extra or {})
        key = "connections:browser:" + hashlib.sha256(
            json.dumps([p.name, surface.workspace, user.pk, token, extra], sort_keys=True).encode()).hexdigest()
        where = cache.get(key)
        if where is None:
            try:
                where = p.check_browser_token(token, extra, user, surface).instance_url
            except providers.ProviderUnavailable:
                raise services.ConnectionError("try_again", f"{name} could not be reached; try again.") from None
            except providers.ProviderError as e:
                raise cls._refused(provider, e) from None
            cache.set(key, where, timeout=BROWSER_CHECK_SECONDS)
        return cls(provider, server_tokens.Access(token, where, ""), user, surface.workspace)

    @classmethod
    def _refused(cls, provider: str, e: providers.ProviderError) -> services.ConnectionError:
        name = title(provider)
        if e.code == "session_ended":
            return cls._ended(provider)
        if e.code == "insufficient_scope":
            again = services.ConnectionError("scope_added", f"This page needs more of your {name} than this "
                                                            "sign-in allows.")
            again.connect_again = True
            return again
        switch = providers.get_class(provider).browser_account_switch or f"Sign in to {name} as yourself."
        return services.ConnectionError("wrong_account", f"{e} {switch}")

    @staticmethod
    def _ended(provider: str) -> services.ConnectionError:
        ended = services.ConnectionError("session_ended", f"{title(provider)} no longer takes this sign-in.")
        ended.connect_again = True
        return ended

    @property
    def subject(self) -> services.Subject:
        # The provider checked the account is the person's own address, so that is its label.
        return services.Subject(connection=None, provider=self.provider, owner=f"user:{self._user.pk}",
                                account_label=(self._user.email or "").lower(), workspace=_workspace(self._workspace))

    def token(self) -> server_tokens.Access:
        return self._access

    def renew(self) -> server_tokens.Access:
        """Only the browser can: the page asks the extension for a fresh token and calls again."""
        raise Ended

    def ended_error(self) -> services.ConnectionError:
        return self._ended(self.provider)

    def used(self) -> None:
        pass

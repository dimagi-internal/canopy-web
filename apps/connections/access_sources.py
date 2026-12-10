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
  Google's hour, or Salesforce for as long as they chose, renewed by its refresh token (`temporary.current`,
  `temporary.renewed`).
- `ConnectionSource`: a stored connection canopy-web may open (`server_tokens.access`): the viewer's own with
  "canopy-web can use this" on, or an agent's shared with the screen. A 401 forgets this minute's token once
  (`server_tokens.forget`).

Docs: docs/architecture/vault-connections.md § Calls from screens.
"""
from __future__ import annotations

from dataclasses import replace
from typing import Protocol

from django.core.cache import cache
from django.utils import timezone

from apps.workspaces.models import Workspace

from . import providers, server_key, server_tokens, services, temporary
from .models import Connection

#: What Settings shows as last used is written at most this often per connection.
LAST_USED_EVERY_SECONDS = 60


class Ended(Exception):  # noqa: N818 — the name is the interface
    """Nothing can give this source a usable token any more: its grant or session has ended."""


def title(provider: str) -> str:
    return getattr(providers.CLASSES.get(provider), "title", provider)


class AccessSource(Protocol):
    provider: str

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
        services.app_serving(surface.workspace, provider)
        row = grant_for(user, provider, surface)
        if row is None:
            raise services.NotConnected(f"This page needs your {name} for the next hour. Allow it, then try again.")
        # An hour allowed before the app's admin ticked another permission: the provider would refuse what
        # needs it, so ask again now rather than spend a write on a call bound to be refused.
        if providers.for_app(row.app).missing_scopes(tuple(row.scopes.split())):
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
        """Only a grant holding a refresh token (Salesforce) renews; Google's hour has ended."""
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

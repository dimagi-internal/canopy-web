"""A person's choices about how their apps reach outside systems (`ConnectionChoices`). Read and written only here.
`signin_path` is chosen in the Dimagi Canopy extension's side panel ("Sign-ins") and shown read-only in Settings →
Connections, "Your apps on this computer"; `gmail_mode` is chosen there in Settings.

- `signin_path`: how a screen's call gets the person's Google or Salesforce token. `canopy_web` (the default)
  is canopy-web's own grants, Allow when asked (`temporary`). `extension` is the Dimagi Canopy extension's
  sign-ins: the canopy page asks the extension for an access token and sends it with the call
  (`call_service._access_source`). Both are complete paths; neither falls back to the other. canopy-web
  accepts a token from the browser only while this says `extension` (`accepts_browser_tokens`): a page can't
  pick a path the person didn't choose.
- `gmail_mode`: per workspace app (`"<workspace>/<key>"`), where its `canopy.google` operations run in the
  extension's panel, `local` (the Gmail tab) or `server` (the default). A page's `canopy.mode.set` writes the
  same value as Settings (docs/architecture/local-and-server-modes.md).

Docs: docs/architecture/vault-connections.md § Your apps on this computer.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

from .models import ConnectionChoices

SIGNIN_PATHS = tuple(value for value, _ in ConnectionChoices.SIGNIN_PATHS)
DEFAULT_SIGNIN_PATH = "canopy_web"
MODES = ("local", "server")
DEFAULT_MODE = "server"
#: A workspace app, as `declarations.Surface.full_ref` spells it: a workspace slug and an app key
#: (`workspace_apps.manifest.KEY`). Checked for shape only: a mode names no data and grants nothing.
APP_REF = r"[a-z0-9][a-z0-9_-]{0,99}/[a-z][a-z0-9-]{0,39}"
_APP_REF = re.compile(APP_REF)
#: The most apps one person keeps a mode for: a mode for an app is one short entry, so this is never reached in
#: use, and only bounds what a script could store.
MAX_APPS = 200


class Invalid(ValueError):
    """A choice that isn't one: an unknown path or mode, or an app named wrongly."""


@dataclass(frozen=True)
class Choices:
    signin_path: str = DEFAULT_SIGNIN_PATH
    #: Only apps whose mode was chosen; any other app is `DEFAULT_MODE`.
    gmail_mode: dict[str, str] = field(default_factory=dict)

    def mode_for(self, app_ref: str) -> str:
        return self.gmail_mode.get(app_ref, DEFAULT_MODE)


def of(user) -> Choices:
    row = ConnectionChoices.objects.filter(user=user).first() if user is not None and user.pk else None
    if row is None:
        return Choices()
    modes = row.gmail_mode if isinstance(row.gmail_mode, dict) else {}
    return Choices(signin_path=row.signin_path, gmail_mode={k: v for k, v in modes.items() if v in MODES})


def accepts_browser_tokens(user) -> bool:
    """Whether a call may carry a token from the person's browser: only when they chose the extension."""
    return of(user).signin_path == "extension"


def update(user, *, signin_path: str | None = None, gmail_mode: dict[str, str | None] | None = None) -> Choices:
    """Change what was sent and keep the rest. In `gmail_mode`, an app mapped to None goes back to the default.
    Raises `Invalid` before anything is written."""
    if signin_path is not None and signin_path not in SIGNIN_PATHS:
        raise Invalid(f"A sign-in path is one of {', '.join(SIGNIN_PATHS)}.")
    for ref, mode in (gmail_mode or {}).items():
        if not _APP_REF.fullmatch(ref or ""):
            raise Invalid("An app is named as <workspace>/<app key>.")
        if mode is not None and mode not in MODES:
            raise Invalid('A mode is "local" or "server".')
    row = ConnectionChoices.objects.filter(user=user).first() or ConnectionChoices(user=user)
    if signin_path is not None:
        row.signin_path = signin_path
    if gmail_mode:
        modes = dict(row.gmail_mode or {})
        for ref, mode in gmail_mode.items():
            if mode is None or mode == DEFAULT_MODE:
                modes.pop(ref, None)
            else:
                modes[ref] = mode
        if len(modes) > MAX_APPS:
            raise Invalid(f"A mode can be kept for at most {MAX_APPS} apps.")
        row.gmail_mode = modes
    row.save()
    return of(user)

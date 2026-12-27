"""App members: people in a workspace for ONE thing it runs, and outside it for everything else.

An app member belongs to one or more of a workspace's apps but not to the workspace; what
they may do in an app is the APP ROLE their scope names. People and agents see the role as
`app_member` (`PUBLIC_ROLE`); it is STORED as `WorkspaceMembership.GUEST` ("guest"), and the
code below the API still says "guest" for it. `guest` stays accepted as an input alias.

An app member is a `WorkspaceMembership` with role `guest` and a `scope` naming what it opens,
`{"apps": {"<app key>": "<app role>"}}`, or a list of app roles for one app. The relationship is explicit (listed, invited and
removed like any member), but every reader in `services` answers None for a guest unless its
caller opts in (`include_guests=True`), so the workspace's gates, access-list lines, mail
routes and listings never see one. Only code written for guests opts in.

What a scope may name is the business of the app that owns it, which this framework app
cannot import (ARCHITECTURE.md § Layers): the product app registers a validator from its
`AppConfig.ready()` (`register`), and `validate_scope` refuses any scope no validator vouches
for — no validator, no app members. See docs/architecture/access.md § App members.
"""
from __future__ import annotations

from collections.abc import Callable

#: The role people and agents see and send for an app member. Stored as "guest"
#: (`WorkspaceMembership.GUEST`): the stored value is not renamed, because a rollout window
#: where old code reads a new value would let an app member in as a workspace member.
PUBLIC_ROLE = "app_member"
_STORED_ROLE = "guest"


def public_role(role: str) -> str:
    """The role as an API answer names it: `app_member` for an app member, else unchanged."""
    return PUBLIC_ROLE if role == _STORED_ROLE else role


def stored_role(role: str) -> str:
    """The role as it is stored: `app_member` and its alias `guest` are both "guest"."""
    return _STORED_ROLE if role == PUBLIC_ROLE else role

#: Per scope kind ("apps"), the validator that vouches for it:
#: `fn(workspace_slug, entries: dict, by) -> dict` returns the normalised entries or raises
#: `ScopeError`. `by` is the person granting.
_VALIDATORS: dict[str, Callable] = {}
#: Per scope kind, how its entries read on the members list: `fn(workspace_slug, entries) -> [str]`.
_DESCRIBERS: dict[str, Callable] = {}


class ScopeError(ValueError):
    """An app member's scope that names nothing or something not there (422), or something `by`
    may not give (403)."""

    def __init__(self, message: str, *, status: int = 422):
        self.status = status
        super().__init__(message)


def register(kind: str, validate: Callable, describe: Callable | None = None) -> None:
    """Register the validator (and the describer) for one scope kind. Registering again
    replaces it."""
    _VALIDATORS[kind] = validate
    if describe is not None:
        _DESCRIBERS[kind] = describe


def app_roles(value) -> list[str]:
    """The app roles one app's entry in a scope names. One role is stored as its bare name, as it always was;
    several as a sorted list. Anything else names none."""
    names = [value] if isinstance(value, str) else value if isinstance(value, list) else []
    return sorted({r for r in names if isinstance(r, str) and r})


def stored_roles(roles: list[str]) -> str | list[str]:
    """`app_roles` the other way: what a scope stores for these roles."""
    return roles[0] if len(roles) == 1 else sorted(roles)


def parts(workspace: str, scope: dict | None) -> list[str]:
    """What an app member's scope names, one entry each: ["Home (household)"]."""
    out: list[str] = []
    for kind, entries in (scope or {}).items():
        fn = _DESCRIBERS.get(kind)
        out += fn(workspace, entries) if fn else [f"{k} ({v})" for k, v in (entries or {}).items()]
    return out


def describe(workspace: str, scope: dict | None) -> str:
    """An app member's line on the members list: "App member: Home (household)"."""
    named = parts(workspace, scope)
    return "App member: " + ", ".join(named) if named else "App member"


def validate_scope(workspace: str, scope, *, by=None) -> dict:
    """The normalised scope for an app member of `workspace`, or `ScopeError`.

    Non-empty, only registered kinds, and each kind's entries vouched for by its validator
    (for apps: installed here, a role the app declares, and `by` may run that app)."""
    if not isinstance(scope, dict) or not scope:
        raise ScopeError("an app member needs a scope, e.g. {\"apps\": {\"<app>\": \"<app role>\"}}")
    out: dict = {}
    for kind, entries in scope.items():
        fn = _VALIDATORS.get(kind)
        if fn is None:
            raise ScopeError(f"an app member's scope cannot name {kind!r}")
        if not isinstance(entries, dict) or not entries:
            raise ScopeError(f"an app member's {kind!r} scope names nothing")
        out[kind] = fn(workspace, entries, by)
    return out

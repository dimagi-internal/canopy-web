"""Call canopy-web's MCP tools in-process, as somebody: `with as_user(user): call_tool("name")`."""
from __future__ import annotations

import contextlib

from asgiref.sync import async_to_sync
from fastmcp.server.auth import AccessToken
from mcp.server.auth.middleware.auth_context import AuthenticatedUser, auth_context_var

from apps.harness import caller_tokens
from apps.mcp.auth import CanopyPATVerifier
from apps.mcp.server import mcp


@contextlib.contextmanager
def _authenticated(access):
    tok = auth_context_var.set(AuthenticatedUser(access))
    try:
        yield access
    finally:
        auth_context_var.reset(tok)


def as_claims(**claims):
    """As a caller whose verified token carries exactly `claims`."""
    return _authenticated(AccessToken(token="t", client_id="c", scopes=["canopy:user"], claims=claims))


@contextlib.contextmanager
def as_user(user):
    """As `user`, by claims alone (no token row)."""
    with _authenticated(AccessToken(token="t", client_id=str(user.pk), scopes=["canopy:user"],
                                    claims={"sub": str(user.pk), "user_id": user.pk, "email": user.email})):
        yield


def as_pat_of(user):
    """As `user` through a personal token's claims."""
    return as_claims(sub=str(user.pk), user_id=user.pk, auth_method="pat")


@contextlib.contextmanager
def as_token(raw: str):
    """As the holder of `raw`, through canopy's own verifier. Yields the verified access."""
    access = async_to_sync(CanopyPATVerifier().verify_token)(raw)
    assert access is not None, "the token did not verify"
    with _authenticated(access):
        yield access


@contextlib.contextmanager
def as_visitor_of(turn):
    """As the caller token canopy mints for `turn`."""
    with as_token(caller_tokens.mint(turn)):
        yield


def call_tool(name: str, args: dict | None = None):
    """What the tool `name` answered (its structured content)."""
    return async_to_sync(mcp.call_tool)(name, args or {}).structured_content


def tools_by_name() -> dict:
    return {t.name: t for t in async_to_sync(mcp.list_tools)()}


def tool_names() -> set[str]:
    return set(tools_by_name())


def tool_names_for(raw: str) -> set[str]:
    """The tools the holder of `raw` is offered."""
    with as_token(raw):
        return tool_names()

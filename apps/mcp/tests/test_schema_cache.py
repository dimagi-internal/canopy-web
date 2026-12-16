"""tools/list inlines `$ref`s once per schema, not on every call (`apps/mcp/schema_cache.py`)."""
from __future__ import annotations

import contextlib

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from fastmcp.server.auth import AccessToken
from fastmcp.server.middleware.dereference import _dereference_tool
from mcp.server.auth.middleware.auth_context import AuthenticatedUser, auth_context_var

from apps.mcp import schema_cache
from apps.mcp.server import mcp
from apps.workspaces.models import WorkspaceMembership
from apps.workspaces.services import ensure_member
from apps.workspaces.testing import a_workspace


@contextlib.contextmanager
def as_user(user):
    """`user` as the authenticated MCP caller (what CanopyPATVerifier would set)."""
    access = AccessToken(token="test-token", client_id=str(user.pk), scopes=["canopy:user"],
                         claims={"sub": str(user.pk), "user_id": user.pk, "email": user.email})
    tok = auth_context_var.set(AuthenticatedUser(access))
    try:
        yield
    finally:
        auth_context_var.reset(tok)


def _editor():
    user = get_user_model().objects.create_user(username="alice", email="alice@dimagi.com")
    ensure_member(a_workspace(), user, WorkspaceMembership.EDITOR)
    return user


class _Ctx:
    pass


def _listed(user):
    """The full tools/list, through the cached middleware, as `user` sees it."""
    raw = None

    async def call_next(_ctx):
        nonlocal raw
        raw = await mcp.list_tools(run_middleware=False)  # the providers' tools, refs and all
        return raw

    mw = schema_cache.CachedDereferenceRefsMiddleware()
    with as_user(user):
        out = async_to_sync(mw.on_list_tools)(_Ctx(), call_next)
    return raw, out


@pytest.mark.django_db
def test_the_list_is_what_fastmcps_own_inlining_sends():
    raw, out = _listed(_editor())
    assert any("$defs" in t.parameters or (t.output_schema and "$defs" in t.output_schema) for t in raw), \
        "no tool with $defs: the test proves nothing"
    want = [_dereference_tool(t) for t in raw]
    assert [(t.name, t.parameters, t.output_schema) for t in out] == \
           [(t.name, t.parameters, t.output_schema) for t in want]


@pytest.mark.django_db
def test_a_second_list_inlines_nothing_again(monkeypatch):
    user = _editor()
    _listed(user)
    calls = []
    real = schema_cache.dereference_refs
    monkeypatch.setattr(schema_cache, "dereference_refs", lambda s: calls.append(1) or real(s))
    _listed(user)
    assert calls == []


def test_each_list_gets_its_own_copy():
    schema = {"type": "object", "$defs": {"X": {"type": "string"}},
              "properties": {"x": {"$ref": "#/$defs/X"}}}
    a = schema_cache.dereferenced(schema)
    a["properties"]["x"]["type"] = "mutated"
    assert schema_cache.dereferenced(schema)["properties"]["x"] == {"type": "string"}


def test_a_schema_without_refs_goes_out_as_it_is():
    assert schema_cache.dereferenced({"type": "object", "properties": {"q": {"type": "string"}}}) is None
    assert schema_cache.dereferenced(None) is None


def test_the_server_runs_the_cached_one_in_the_builtins_place():
    from fastmcp.server.middleware.dereference import DereferenceRefsMiddleware

    kinds = [type(m) for m in mcp.middleware]
    assert kinds.count(schema_cache.CachedDereferenceRefsMiddleware) == 1
    assert DereferenceRefsMiddleware not in kinds  # the uncached built-in is off
    assert kinds.index(schema_cache.CachedDereferenceRefsMiddleware) == 1  # just inside the thread context

"""Who is in which workspace is read once per request (`apps/workspaces/request_memo.py`),
and the tree once in all (`apps/workspaces/tree.py`) — and neither can answer stale.

The memo keeps an answer only inside a scope, only on a thread whose connection it
watches, and only until anything writes a workspace or membership row: after that the
request asks the database again, every time, even if the write is rolled back.
"""
from __future__ import annotations

import threading

import pytest
from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.test import Client
from django.test.utils import CaptureQueriesContext

from apps.common.request_timing import query_shape
from apps.workspaces import request_memo
from apps.workspaces import services as wsvc
from apps.workspaces.models import Workspace, ancestor_chains
from apps.workspaces.models import WorkspaceMembership as M
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db
User = get_user_model()


@built_once
def tree():
    jj = User.objects.create(username="jj", email="jj@dimagi.com")
    root = Workspace.objects.create(slug="dimagi", display_name="Dimagi", created_by=jj)
    div = Workspace.objects.create(slug="connect", display_name="Connect", created_by=jj, parent=root)
    Workspace.objects.create(slug="labs", display_name="Labs", created_by=jj, parent=div)
    Workspace.objects.create(slug="crew", display_name="Crew", created_by=jj, parent=div, kind=Workspace.TEAM)
    Workspace.objects.create(slug="acme", display_name="Acme", created_by=jj)
    M.objects.create(workspace=root, user=jj, role=M.OWNER)
    return jj


def _parent(slug):
    return Workspace.objects.filter(slug=slug).values_list("parent_id", flat=True).first()


def _up(slug):
    out, pid = [], _parent(slug)
    while pid:
        out.append(pid)
        pid = _parent(pid)
    return out


def test_every_tree_walk_is_the_walk_longhand_teams_included(tree):
    slugs = set(Workspace.objects.values_list("slug", flat=True)) | {"gone"}
    team = set(Workspace.objects.filter(kind=Workspace.TEAM).values_list("slug", flat=True))
    chains = ancestor_chains({s: _parent(s) for s in slugs})
    roots = wsvc.tree_roots(slugs)
    for s in slugs:
        assert chains[s] == _up(s), s
        assert roots[s] == (_up(s)[-1] if _up(s) else s), s
        # Below: every workspace whose chain passes through s; a team only when asked for.
        below = {x for x in slugs if s in _up(x)}
        assert wsvc.descendant_map({s}, teams=True)[s] == below, s
        assert wsvc.descendant_map({s})[s] == below - team, s
        # Above: a team has nothing above it here.
        assert wsvc.with_ancestors({s}) == ({s} if s in team or s == "gone" else {s, *_up(s)}), s
    assert wsvc.covering_pins({"connect", "labs", "acme"}) == ["acme", "connect"]


def test_inside_a_scope_the_tree_and_the_roles_are_read_once(tree):
    with request_memo.scope(), CaptureQueriesContext(connection) as q:
        for _ in range(5):
            wsvc.member_roles(tree)
            wsvc.user_workspace_slugs(tree)
            wsvc.tree_roots({"labs"})
            wsvc.member_role(tree, "labs")
    assert len(q) == 2, [x["sql"] for x in q]  # the role rows, and the tree


def test_outside_a_scope_nothing_is_kept(tree):
    wsvc.member_roles(tree)
    with CaptureQueriesContext(connection) as q:
        wsvc.member_roles(tree)
    assert len(q) == 2


def test_a_write_turns_keeping_off_for_the_rest_of_the_scope(tree):
    with request_memo.scope():
        assert "acme" not in wsvc.member_roles(tree)
        M.objects.create(workspace_id="acme", user=tree, role=M.VIEWER)
        assert wsvc.member_roles(tree)["acme"] == M.VIEWER
        # A queryset update sends no signal; the statement is what is watched.
        M.objects.filter(workspace_id="acme", user=tree).update(role=M.EDITOR)
        assert wsvc.member_role(tree, "acme") == M.EDITOR
        with CaptureQueriesContext(connection) as q:
            wsvc.member_roles(tree)
            wsvc.member_roles(tree)
        assert len(q) == 4  # off: asked again each time


def test_a_rolled_back_write_is_never_answered(tree):
    with request_memo.scope():
        wsvc.member_roles(tree)
        try:
            with transaction.atomic():
                M.objects.create(workspace_id="acme", user=tree, role=M.VIEWER)
                assert "acme" in wsvc.member_roles(tree)
                raise RuntimeError
        except RuntimeError:
            pass
        assert "acme" not in wsvc.member_roles(tree)


def test_a_moved_workspace_is_seen_inside_the_scope(tree):
    with request_memo.scope():
        assert wsvc.tree_roots({"labs"}) == {"labs": "dimagi"}
        Workspace.objects.filter(slug="connect").update(parent=None)
        assert wsvc.tree_roots({"labs"}) == {"labs": "connect"}


def test_a_thread_the_scope_does_not_watch_reads_for_itself():
    """A worker thread the context was copied to (`thread_sensitive=False`) has its own
    connection, whose writes the scope cannot see: it is never served what was kept."""
    import contextvars

    reads = []
    with request_memo.scope():
        request_memo.memo("k", lambda: reads.append("main") or "kept")
        assert request_memo.memo("k", lambda: reads.append("again")) == "kept"
        got = {}
        ctx = contextvars.copy_context()
        t = threading.Thread(target=ctx.run, args=(lambda: got.update(v=request_memo.memo(
            "k", lambda: reads.append("thread") or "fresh")),))
        t.start()
        t.join()
    assert got["v"] == "fresh" and reads == ["main", "thread"]


def test_the_session_list_reads_the_tree_once(tree):
    c = Client()
    c.force_login(tree)
    c.get("/api/me/sessions/")
    with CaptureQueriesContext(connection) as q:
        assert c.get("/api/me/sessions/").status_code == 200
    whole = [x for x in q if query_shape(x["sql"]) == "SELECT workspaces_workspace[]"]
    assert len(whole) == 1, len(whole)
    walks = [x for x in q if query_shape(x["sql"]).startswith("SELECT workspaces_workspace[")
             and "parent_id" in query_shape(x["sql"])]
    assert walks == []  # no level-by-level walk left


def test_a_key_is_kept_until_a_write_to_the_table_it_reads():
    """`tables=` scopes a key: a write elsewhere (even to the workspace tables) keeps it,
    a write to its own table drops it and keeps it off for the rest of the scope."""
    from django.contrib.auth import get_user_model

    from apps.harness.models.runner import ProjectOptIn

    user = get_user_model().objects.create_user(username="m", email="m@example.com")
    reads = []

    def read():
        reads.append(1)
        return ProjectOptIn.objects.filter(user=user).exists()

    t = frozenset({"project_opt_ins"})
    with request_memo.scope():
        assert request_memo.memo("k", read, tables=t) is False
        assert request_memo.memo("k", read, tables=t) is False
        Workspace.objects.create(slug="elsewhere", display_name="E", created_by=user)
        assert request_memo.memo("k", read, tables=t) is False
        assert len(reads) == 1
        ProjectOptIn.objects.create(user=user, everything=True, projects=[])
        assert request_memo.memo("k", read, tables=t) is True
        assert request_memo.memo("k", read, tables=t) is True
        assert len(reads) == 3  # off for that table from the write on


def test_a_cte_read_is_not_a_write():
    assert request_memo._written_tables('WITH RECURSIVE x AS (SELECT 1) SELECT * FROM "workspaces_workspace"') == set()
    assert "workspaces_workspace" in request_memo._written_tables(
        'WITH x AS (SELECT 1) UPDATE "workspaces_workspace" SET "slug" = %s')
    assert request_memo._written_tables('SELECT * FROM "project_opt_ins"') == set()

"""The workspace tree, read in ONE query: every workspace's parent and kind.

Every question about the tree (what is above a workspace, what is below it, its root, what
an owner's role reaches) used to walk it one query per level, separately in each function
that asked, several times a request. The table is one short row per workspace, so it is
read whole instead, once per request (`request_memo`), and every walk is a dict lookup.
"""
from __future__ import annotations

from . import request_memo
from .models import Workspace


class Tree:
    def __init__(self, rows) -> None:
        self.parent: dict[str, str | None] = {}
        self.kind: dict[str, str] = {}
        self._children: dict[str, list[str]] = {}
        for slug, parent, kind in rows:
            self.parent[slug] = parent
            self.kind[slug] = kind
            if parent:
                self._children.setdefault(parent, []).append(slug)

    def __contains__(self, slug) -> bool:
        return slug in self.parent

    def is_team(self, slug) -> bool:
        return self.kind.get(slug) == Workspace.TEAM

    def children(self, slug, *, teams: bool = True) -> list[str]:
        """The workspaces directly below `slug`; teams only with `teams`."""
        kids = self._children.get(slug, ())
        return list(kids) if teams else [k for k in kids if not self.is_team(k)]


def _load() -> Tree:
    return Tree(Workspace.objects.values_list("slug", "parent_id", "kind"))


def current() -> Tree:
    """The tree as the database has it now (kept for the request by `request_memo`)."""
    return request_memo.memo("tree", _load)

"""Which routes ask for a scope that is refused to a person in two organisations who names no workspace.

Read from the code, not by calling: a call with made-up ids stops at "not found" or at its missing body before it asks.
"""
from __future__ import annotations

import ast
import importlib.util
import inspect
import textwrap
import types
from functools import lru_cache

from apps.workspaces import services as wsvc

ASKS = {wsvc.request_workspace_slugs, wsvc.request_write_slugs, wsvc.read_scope, wsvc.write_scope,
        wsvc.workspace_slugs_for_user_id, wsvc.creation_workspace}
#: A helper with one of these takes every membership unless the caller passes it.
_ONLY_WHEN = {"listing", "bulk_write"}
#: Given the scope, a helper asks for none (`turn_queries.visible_turns_qs`).
_GIVEN = "slugs"


def _imported(fn, tree) -> dict:
    names = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            module = importlib.import_module(importlib.util.resolve_name(
                "." * node.level + (node.module or ""), fn.__globals__["__package__"]))
            for a in node.names:
                found = getattr(module, a.name, None)
                names[a.asname or a.name] = (found if found is not None
                                             else importlib.import_module(f"{module.__name__}.{a.name}"))
    return names


def _resolve(node, names: dict):
    if isinstance(node, ast.Name):
        return names.get(node.id)
    if isinstance(node, ast.Attribute):
        owner = _resolve(node.value, names)
        return getattr(owner, node.attr, None) if isinstance(owner, types.ModuleType | type) else None
    return None


@lru_cache(maxsize=None)
def _uses(fn) -> tuple:
    """The functions of this codebase `fn` calls or hands on, but for a call that takes a helper's by-id leg."""
    tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    names = {**fn.__globals__, **_imported(fn, tree)}
    by_id = set()
    for call in (n for n in ast.walk(tree) if isinstance(n, ast.Call)):
        to = _resolve(call.func, names)
        if inspect.isfunction(to):
            said, takes = {k.arg for k in call.keywords}, set(inspect.signature(to).parameters)
            if (takes & _ONLY_WHEN and not said & _ONLY_WHEN) or (takes & {_GIVEN} and _GIVEN in said):
                by_id.add(call.func)
    found = (_resolve(n, names) for n in ast.walk(tree)
             if isinstance(n, ast.Name | ast.Attribute) and n not in by_id)
    return tuple(dict.fromkeys(inspect.unwrap(f) for f in found if inspect.isfunction(f) and f.__module__.startswith("apps.")))


def asks_for_a_workspace(view) -> str:
    """How `view` comes to ask, as `view > helper > …`, or "". `each_organisation` asks once for each."""
    todo, seen = [(inspect.unwrap(view), ())], set()
    while todo:
        fn, way = todo.pop(0)
        if fn in ASKS:
            return " > ".join((*way, fn.__name__))
        if fn in seen or fn is wsvc.each_organisation:
            continue
        seen.add(fn)
        todo += [(used, (*way, fn.__name__)) for used in _uses(fn)]
    return ""

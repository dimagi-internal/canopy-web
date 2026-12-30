"""Which routes refuse a person in two organisations who names no workspace: they ask for a scope that is refused then,
or a helper of their own refuses.

Read from the code, not by calling: a call with made-up ids stops at "not found" or at its missing body before it asks.
"""
from __future__ import annotations

import ast
import importlib.util
import inspect
import re
import textwrap
import types
from functools import lru_cache

from apps.workspaces import services as wsvc

ASKS = {wsvc.request_workspace_slugs, wsvc.request_write_slugs, wsvc.read_scope, wsvc.write_scope,
        wsvc.workspace_slugs_for_user_id, wsvc.creation_workspace, wsvc.current_workspace, wsvc.user_default_workspace}
#: A helper with one of these takes every membership unless the caller passes it.
_ONLY_WHEN = {"listing", "bulk_write"}
#: Given the scope, a helper asks for none (`turn_queries.visible_turns_qs`).
_GIVEN = "slugs"


#: Where the middleware leaves the workspace the address names.
_PIN = "workspace_slug"
#: A refusal that tells the caller to name a workspace, however the code came to it.
_SAYS_TO_NAME_ONE = re.compile(r"which workspace|name the workspace|/api/w/[<{]w", re.I)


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


def _reads_pin(node, held: set) -> bool:
    """Whether `node` is the request's own workspace, or a name that holds it."""
    for n in ast.walk(node):
        if isinstance(n, ast.Name) and n.id in held:
            return True
        if isinstance(n, ast.Attribute) and n.attr == _PIN and isinstance(n.value, ast.Name) and n.value.id == "request":
            return True
        if (isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "getattr" and len(n.args) > 1
                and isinstance(n.args[1], ast.Constant) and n.args[1].value == _PIN):
            return True
    return False


def _gives_pin(fn) -> bool:
    """Whether `fn` is a helper that hands back the request's own workspace."""
    if not inspect.isfunction(fn) or not fn.__module__.startswith(("apps.", "tests.")):
        return False
    tree = ast.parse(textwrap.dedent(inspect.getsource(fn)))
    return any(isinstance(n, ast.Return) and isinstance(n.value, ast.BoolOp | ast.Attribute | ast.Call)
               and not (isinstance(n.value, ast.Call) and getattr(n.value.func, "id", "") != "getattr")
               and _reads_pin(n.value, set()) for n in ast.walk(tree))


def _when_empty(test, held: set) -> bool | None:
    """True when `test` holds for a request naming no workspace, False when it fails for one, None when neither shows."""
    if isinstance(test, ast.UnaryOp) and isinstance(test.op, ast.Not):
        inner = _when_empty(test.operand, held)
        return None if inner is None else not inner
    if isinstance(test, ast.BoolOp):
        parts = [_when_empty(v, held) for v in test.values]
        return next((p for p in parts if p is not None), None)
    if isinstance(test, ast.Compare) and len(test.ops) == 1 and _reads_pin(test.left, held):
        against = test.comparators[0]
        if isinstance(against, ast.Constant) and not against.value:
            return isinstance(test.ops[0], ast.Is | ast.Eq)
        return None
    if isinstance(test, ast.Name | ast.Attribute | ast.Call | ast.NamedExpr) and _reads_pin(test, held):
        return False
    return None


def _raises(body) -> bool:
    return any(isinstance(n, ast.Raise) for stmt in body for n in ast.walk(stmt))


@lru_cache(maxsize=None)
def refuses_itself(fn) -> bool:
    """Whether `fn` refuses, in its own code, a request that names no workspace: it raises where the request's workspace
    is found empty, or with words that say to name one."""
    source = inspect.getsource(fn)
    if "raise" not in source:
        return False
    tree = ast.parse(textwrap.dedent(source))
    held = {n.func.id for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)
            and _gives_pin(fn.__globals__.get(n.func.id))}
    for _ in range(3):  # a name given to a name
        for n in ast.walk(tree):
            if isinstance(n, ast.Assign | ast.AnnAssign | ast.NamedExpr) and n.value and _reads_pin(n.value, held):
                held |= {t.id for t in (n.targets if isinstance(n, ast.Assign) else [n.target]) if isinstance(t, ast.Name)}
    for n in ast.walk(tree):
        if isinstance(n, ast.If) and (empty := _when_empty(n.test, held)) is not None:
            if _raises(n.body if empty else n.orelse):
                return True
        if isinstance(n, ast.Raise):
            said = "".join(c.value for c in ast.walk(n) if isinstance(c, ast.Constant) and isinstance(c.value, str))
            if _SAYS_TO_NAME_ONE.search(said):
                return True
    return False


def asks_for_a_workspace(view) -> str:
    """How `view` comes to ask or refuse, as `view > helper > …`, or "". `each_organisation` asks once for each."""
    todo, seen = [(inspect.unwrap(view), ())], set()
    while todo:
        fn, way = todo.pop(0)
        if fn in ASKS:
            return " > ".join((*way, fn.__name__))
        if fn in seen or fn is wsvc.each_organisation:
            continue
        seen.add(fn)
        if refuses_itself(fn):
            return " > ".join((*way, fn.__name__))
        todo += [(used, (*way, fn.__name__)) for used in _uses(fn)]
    return ""

"""The calls nobody can make FOR a person, read from the check that refuses them.

An act-as-you permission (`apps/harness/act_as.py`) is asked for one exact call, the person confirms it with a passkey,
and only then is the call made. Some calls refuse every such request, whoever the person is: a check wants the person's
own browser, or the person as themselves, or an agent's own login. An ask for one must be refused before the person is
asked, so the ask reads the same declarations the call meets:

* the route's own `@gate`, when only an agent (or a machine, a contact, another product) is let in;
* `@refuses_act_as("…")` on a shared check, when the route's code always comes to that check.

So a new route is covered by using the shared check. There is no list of routes. A check that refuses only some people
(a role, a superuser) is NOT marked: whether it refuses depends on the person, who may be the right one.

"Always comes to" is read from the code (`why_never`) and errs towards no: a check under an `if`, after a `return`, or
inside a `try` that may swallow it does not count. Then nothing is refused at the ask, and the call itself still is.
`tests/test_never_act_as.py` makes every call as a permission would and names a route this misses.
"""
from __future__ import annotations

import ast
import importlib
import importlib.util
import inspect
import textwrap
import types
import typing
from collections.abc import Callable
from functools import lru_cache

from apps.api.route_gates import gate_of

_MARK = "_canopy_refuses_act_as"

#: Gate labels only a credential other than a person's meets. An act-as request is signed in as a person, so a route
#: whose every label is one of these refuses it.
NOT_A_PERSONS = frozenset({
    "agent-login", "caller-token", "contact", "device-proof", "host-grant", "invited-role", "license",
    "owner-token-and-key", "page-viewer", "paired-key", "product-key",
})
_AN_AGENTS = frozenset({"agent-login", "page-viewer"})
_ONLY_AN_AGENT = "only an agent may do this, with its own login: make the call as yourself"
_NOT_FOR_A_PERSON = "this is not a call a person makes"

#: Every marked check, for the tests.
CHECKS: list[Callable] = []


def refuses_act_as(why: str):
    """Mark a check that refuses EVERY request made under an act-as-you permission, with why, in plain words."""
    def mark(check):
        setattr(check, _MARK, why)
        CHECKS.append(check)
        return check
    return mark


def why_never(view) -> str:
    """Why `view` refuses every request made under an act-as-you permission, or "" when it may answer one."""
    declared = gate_of(view)
    if declared is not None and set(declared.labels) <= NOT_A_PERSONS:
        return _ONLY_AN_AGENT if _AN_AGENTS & set(declared.labels) else _NOT_FOR_A_PERSON
    return _always_refused(inspect.unwrap(view))


def body_may_name_any_workspace(view) -> bool:
    """Whether `view` acts for the whole server (only a superuser meets its gate) and its body names a workspace: one
    the person need not be in, and that no address shows."""
    declared = gate_of(view)
    if declared is None or set(declared.labels) != {"superuser"}:
        return False
    return body_names_a_workspace(view)


def body_names_a_workspace(view) -> bool:
    takes = {k: t for k, t in typing.get_type_hints(inspect.unwrap(view)).items() if k != "return"}
    return any("workspace" in getattr(t, "model_fields", ()) for t in takes.values())


@lru_cache(maxsize=None)
def _always_refused(fn) -> str:
    return _Reader(()).of(fn)


class _Reader:
    """Follows the code a call always runs, in order, until a marked check or the first place it may leave."""

    def __init__(self, within: tuple, names: dict | None = None):
        self.within, self.names = within, names or {}

    def of(self, fn) -> str:
        if why := getattr(fn, _MARK, ""):
            return why
        fn = inspect.unwrap(fn)
        if fn in self.within or inspect.isgeneratorfunction(fn):
            return ""
        try:
            tree = ast.parse(textwrap.dedent(inspect.getsource(fn))).body[0]
        except (OSError, TypeError, SyntaxError):
            return ""
        if not isinstance(tree, ast.FunctionDef | ast.AsyncFunctionDef):
            return ""
        # An argument hides a module's name.
        hidden = {a.arg for a in (*tree.args.posonlyargs, *tree.args.args, *tree.args.kwonlyargs)}
        names = {k: v for k, v in {**fn.__globals__, **_imported(fn, tree)}.items() if k not in hidden}
        return _Reader((*self.within, fn), names).block(tree.body)[0]

    def block(self, body) -> tuple[str, bool]:
        """(why the block always refuses, or "", whether it may have left before its end)."""
        for stmt in body:
            why, left = self.statement(stmt)
            if why or left:
                return why, left
        return "", False

    def statement(self, stmt) -> tuple[str, bool]:
        if isinstance(stmt, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef):
            return "", False
        if isinstance(stmt, ast.Return | ast.Raise):
            return self.calls(stmt), True
        if isinstance(stmt, ast.If):
            if why := self.calls(stmt.test):
                return why, False
            (yes, _), (no, _) = self.block(stmt.body), self.block(stmt.orelse)
            return (yes if yes and no else ""), _may_leave(stmt)
        if isinstance(stmt, ast.With | ast.AsyncWith):
            for item in stmt.items:
                if why := self.calls(item.context_expr):
                    return why, False
            return self.block(stmt.body)
        if isinstance(stmt, ast.Try):
            why, left = self.block(stmt.body)
            if why and all(_raises_again(h) for h in stmt.handlers):
                return why, False
            return "", left or _may_leave(stmt)
        if isinstance(stmt, ast.For | ast.AsyncFor):
            return self.calls(stmt.iter), _may_leave(stmt)
        if isinstance(stmt, ast.While | ast.Match | ast.TryStar):
            return "", _may_leave(stmt)
        return self.calls(stmt), False

    def calls(self, node) -> str:
        """Why one of the calls `node` always makes refuses, or ""."""
        if node is None or isinstance(node, ast.Lambda | ast.GeneratorExp | ast.ListComp | ast.SetComp | ast.DictComp):
            return ""
        if isinstance(node, ast.BoolOp):
            return self.calls(node.values[0])
        if isinstance(node, ast.IfExp):
            return self.calls(node.test)
        for child in ast.iter_child_nodes(node):
            if why := self.calls(child):
                return why
        if isinstance(node, ast.Call):
            to = _resolve(node.func, self.names)
            if inspect.isfunction(to) and (hasattr(to, _MARK) or to.__module__.startswith("apps.")):
                return self.of(to)
        return ""


def _may_leave(stmt) -> bool:
    """Whether `stmt` may return from the function. One that raises refuses too, so it does not count."""
    todo = list(ast.iter_child_nodes(stmt))
    while todo:
        node = todo.pop()
        if isinstance(node, ast.Return):
            return True
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda | ast.ClassDef):
            todo += ast.iter_child_nodes(node)
    return False


def _raises_again(handler) -> bool:
    return isinstance(handler.body[-1], ast.Raise) and not _may_leave(handler)


def _imported(fn, tree) -> dict:
    """The names `fn` imports in its own body."""
    names: dict = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.ImportFrom):
            continue
        try:
            module = importlib.import_module(importlib.util.resolve_name(
                "." * node.level + (node.module or ""), fn.__globals__.get("__package__")))
            for a in node.names:
                names[a.asname or a.name] = (getattr(module, a.name) if hasattr(module, a.name)
                                             else importlib.import_module(f"{module.__name__}.{a.name}"))
        except ImportError:
            continue
    return names


def _resolve(node, names: dict):
    if isinstance(node, ast.Name):
        return names.get(node.id)
    if isinstance(node, ast.Attribute):
        owner = _resolve(node.value, names)
        return getattr(owner, node.attr, None) if isinstance(owner, types.ModuleType | type) else None
    return None

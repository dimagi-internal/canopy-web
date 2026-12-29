"""Which session a turn ran in is answered once, by `Turn.home_session`.

A turn has two links, and an email turn has both set: `chat_session` is then only its thread's anchor. Code that
picked `chat_session or canopy_session` by hand put marks, links and closes on a session nobody reads.
"""
from __future__ import annotations

import ast

import pytest

from ._source import iter_app_sources

LINKS = {"chat_session", "canopy_session", "chat_session_id", "canopy_session_id"}
HOME = "apps/harness/models/turn.py"   # the property itself


def _link(node) -> tuple[str, str] | None:
    """`(whose, which)` when `node` reads one of a turn's two links: `x.chat_session`, `getattr(x, "chat_session", None)`."""
    if isinstance(node, ast.Attribute) and node.attr in LINKS:
        return ast.dump(node.value), node.attr
    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "getattr"
            and len(node.args) > 1 and isinstance(node.args[1], ast.Constant) and node.args[1].value in LINKS):
        return ast.dump(node.args[0]), node.args[1].value
    return None


def picks_by_hand(tree) -> list[int]:
    """Lines with `x.chat_session or x.canopy_session` (either order, either form) whose answer is used as a value,
    or the same choice written `a if a else b`."""
    lines = []
    for node in ast.walk(tree):
        if isinstance(node, ast.BoolOp) and isinstance(node.op, ast.Or):
            sides = node.values
        elif isinstance(node, ast.IfExp) and isinstance(node.test, ast.Attribute):
            sides = [node.body, node.orelse]
        else:
            continue
        found = {link for s in sides if (link := _link(s)) is not None}
        for owner in {o for o, _ in found}:
            attrs = {a.removesuffix("_id") for o, a in found if o == owner}
            if len(attrs) == 2:
                lines.append(node.lineno)
    return lines


@pytest.mark.parametrize("code,caught", [
    ("s = t.chat_session or t.canopy_session", True),
    ("s = t.canopy_session_id or t.chat_session_id", True),
    ("s = t.chat_session if t.chat_session_id else t.canopy_session", True),
    ("s = t.canopy_session_id if t.canopy_session_id in wanted else t.chat_session_id", False),
    ('s = getattr(t, "chat_session", None) or getattr(t, "canopy_session", None)', True),
    ("s = t.home_session", False),
    ("s = t.chat_session or other.canopy_session", False),
])
def test_the_guard_sees_what_it_should(code, caught):
    assert bool(picks_by_hand(ast.parse(code))) is caught


@pytest.mark.guard
def test_no_code_picks_between_a_turns_two_sessions_by_hand():
    found = [f"{src.rel}:{line}" for src in iter_app_sources(("apps",)) if src.rel != HOME
             for line in picks_by_hand(src.tree)]
    assert not found, f"read Turn.home_session / home_session_id instead: {found}"

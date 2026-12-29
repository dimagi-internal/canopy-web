"""Which session a turn ran in is answered once, by `Turn.home_session`.

A turn has two links, and an email turn has both set: `chat_session` is then only its thread's anchor. Code that
picked `chat_session or canopy_session` by hand put marks, links and closes on a session nobody reads.
"""
from __future__ import annotations

import ast

import pytest

from ._source import iter_app_sources

LINKS = {"chat_session": "session", "canopy_session": "session",
         "chat_session_id": "id", "canopy_session_id": "id"}
HOME = "apps/harness/models/turn.py"   # the property itself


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
        found = {(ast.dump(s.value), s.attr) for s in sides if isinstance(s, ast.Attribute) and s.attr in LINKS}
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

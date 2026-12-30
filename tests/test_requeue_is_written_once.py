"""Every UPDATE that queues a turn again takes its fields from `requeue.back_in_queue`."""
from __future__ import annotations

import ast
import pathlib

import pytest

APPS = pathlib.Path(__file__).resolve().parent.parent / "apps"


def _queues_by_hand(tree: ast.AST) -> list[int]:
    return [call.lineno for call in ast.walk(tree)
            if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr == "update"
            and any(k.arg == "status" and isinstance(k.value, ast.Attribute) and k.value.attr == "QUEUED"
                    for k in call.keywords)]


@pytest.mark.guard
def test_no_update_queues_a_turn_with_fields_of_its_own():
    found = [f"{path.relative_to(APPS.parent)}:{line}" for path in sorted(APPS.rglob("*.py"))
             if "migrations" not in path.parts for line in _queues_by_hand(ast.parse(path.read_text()))]
    assert not found, f"use `**back_in_queue(...)` (apps/harness/requeue.py): {found}"


def test_the_check_sees_one():
    assert _queues_by_hand(ast.parse("Turn.objects.filter(pk=1).update(status=Turn.QUEUED)"))

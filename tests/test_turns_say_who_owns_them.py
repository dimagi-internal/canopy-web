"""Guard: every turn canopy starts says who owns the session it makes.

A turn that says nothing makes a session nobody drives and nobody closes. So each
`enqueue_turn(...)` in the app code passes `ownership=` (`harness/session_ownership.py`:
what the caller declared, or `own(agent)` for canopy's own work), or `session=` (it runs in a
conversation that already has its answer). The rule: `docs/architecture/session-ownership.md`.
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

APPS = Path(__file__).resolve().parent.parent / "apps"
#: Files whose turns rightly say nothing, and why.
SAYS_NOTHING = {
    "harness/mail_coalesce.py": "a person's mail joins that person's own thread",
    "mail/agent_mail.py": "a person's mail joins that person's own thread",
}


def _silent_enqueues(tree: ast.AST) -> list[int]:
    lines = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        name = getattr(node.func, "attr", None) or getattr(node.func, "id", None)
        said = {k.arg for k in node.keywords}
        # `**kwargs` (arg None) hides what is passed, so it does not count as saying it.
        if name == "enqueue_turn" and not said & {"ownership", "session"}:
            lines.append(node.lineno)
    return lines


def _silent_files() -> dict[str, list[int]]:
    found = {}
    for path in sorted(APPS.rglob("*.py")):
        rel = path.relative_to(APPS).as_posix()
        if "/tests/" in rel or "/migrations/" in rel:
            continue
        text = path.read_text(encoding="utf-8")
        if "enqueue_turn(" in text and (lines := _silent_enqueues(ast.parse(text))):
            found[rel] = lines
    return found


@pytest.mark.guard
def test_every_enqueue_says_who_owns_the_session():
    silent = {f: lines for f, lines in _silent_files().items() if f not in SAYS_NOTHING}
    assert not silent, (f"{silent}: pass ownership= to enqueue_turn: what the caller declared "
                        "(canopy_sessions.ownership.for_create), or own(agent) for work canopy starts")


@pytest.mark.guard
def test_the_exceptions_still_exist():
    assert set(SAYS_NOTHING) <= set(_silent_files()), "an exception no longer needed: remove it"


def test_the_guard_sees_a_silent_enqueue():
    assert _silent_enqueues(ast.parse("services.enqueue_turn(agent=a, prompt='x')")) == [1]
    assert _silent_enqueues(ast.parse("enqueue_turn(agent=a, ownership=own(a))")) == []

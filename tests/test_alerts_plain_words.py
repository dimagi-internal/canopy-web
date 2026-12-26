"""What canopy says to a person is said for a person (`apps/attention/plain.py`)."""
from __future__ import annotations

import ast
from importlib import import_module
from pathlib import Path

import pytest

from apps.attention import alerts, plain

#: Beside the sources: the modules that write an alert's words for one.
WRITERS = ("apps.agents.credentials.zk_notify",)
#: What names a part of an alert only a mechanic reads.
_TECHNICAL = ("details",)
#: Functions whose words are `details`, or never reach a person.
_NOT_FOR_PEOPLE = {"details_for", "summary_for", "_details", "_details_of_turn", "perform", "fingerprint"}


def _names(node) -> set[str]:
    return {n.id for n in ast.walk(node) if isinstance(n, ast.Name)}


def _said(tree) -> list[tuple[int, str]]:
    """The sentences in a module that may reach a person: its string literals with a space in them,
    less docstrings, log lines, errors, `details` and fingerprints."""
    out: list[tuple[int, str]] = []

    def visit(node):
        if isinstance(node, ast.FunctionDef) and node.name in _NOT_FOR_PEOPLE:
            return
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant):
            return
        if isinstance(node, ast.Raise):
            return
        if isinstance(node, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            technical = any(n.startswith(_TECHNICAL) for t in targets for n in _names(t))
            if technical and not isinstance(targets[0], ast.Tuple):
                return
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if isinstance(node.func.value, ast.Name) and node.func.value.id in ("logger", "re"):
                return
        if isinstance(node, ast.keyword) and node.arg in ("details", "fingerprint", "note"):
            return
        if isinstance(node, ast.JoinedStr):
            out.append((node.lineno, "".join(v.value if isinstance(v, ast.Constant) else "Eva" for v in node.values)))
            return
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            out.append((node.lineno, node.value))
        for child in ast.iter_child_nodes(node):
            visit(child)

    visit(tree)
    return [(line, text) for line, text in out if " " in text.strip()]


@pytest.mark.parametrize("path", [*alerts.SOURCES, *WRITERS])
def test_no_alert_speaks_canopys_own_language_to_a_person(path):
    file = Path(import_module(path).__file__)
    found = [f"{file.name}:{line}: {plain.jargon(text)} in {text[:90]!r}"
             for line, text in _said(ast.parse(file.read_text())) if plain.jargon(text)]
    assert not found, "say it in everyday words, or put it in `details`:\n" + "\n".join(found)


def test_the_words_of_a_refused_request_are_plain_too():
    from apps.agents.credentials import vault_alerts

    assert {k: plain.jargon(v) for k, v in vault_alerts._DO.items() if plain.jargon(v)} == {}


@pytest.mark.parametrize("text,found", [
    ("Sign Claude back in on cloud-ec2-2.", []),
    ("Approve dimagi-fleet-1 on https://canopy.dimagi.com/vault/runner", []),
    ("Set “CANOPY_VAULT_KEY” again.", []),
    ("Turn on the computer, or turn this learning off.", []),
    ("Should canopy turn the recording into text, or turn transcription on for Echo?", []),
    ("Do you want to turn five recordings into text? It turns out they are long.", []),
    ("The turn failed, and its turn on that computer was lost.", ["turn"]),
    ("Ask for a new turn, or read the last turns.", ["turn", "turns"]),
    ("DPoP proof refused by the runner", ["DPoP", "runner"]),
    ("ReadTimeoutError in fetch_user_data() at b30ccc100000", ["ReadTimeoutError", "fetch_user_data", "b30ccc100000"]),
])
def test_jargon_finds_machinery_and_leaves_names_alone(text, found):
    assert plain.jargon(text) == found

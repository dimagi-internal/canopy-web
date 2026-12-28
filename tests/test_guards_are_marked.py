"""Guard: a test that walks the source, the model registry or the route table is marked `guard`.

Only a marked test runs on every pull request. An unmarked one fails first in the merge queue, where it
throws out the pull request and restarts every one behind it: six such tests did that 27 times in twelve
days. What the marker means: `docs/architecture/testing.md` § Markers.
"""
from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
SUITES = ("tests", "apps")
#: What a walk over the whole app calls.
WALK = re.compile(r"\brglob\(|\.glob\(|\bos\.walk\(|ls-files|\biter_app_sources\(|\bget_models\(|"
                  r"\bget_openapi_schema\(|\bapi_schema\(|\b_tool_operations\(")
MARKED = re.compile(r"\bmark\.(?:guard|slow_guard|advisory|nightly|needs_migrations)\b")
#: Files whose tests call one of those for something else, and what.
NOT_A_GUARD = {
    "apps/agent_definitions/tests/test_git_clone_end_to_end.py": "lists the files of a clone it made",
    "apps/agent_definitions/tests/test_stored_agent_create_with_files.py": "runs one tool",
    "tests/test_conversation_keys.py": "looks for a secret in every row its own scenario wrote",
    "tests/test_host_held_results.py": "looks for a secret in every row its own scenario wrote",
    "tests/test_local_apps_end_to_end.py": "looks for a secret in every row its own scenario wrote",
    "tests/test_product_mail.py": "looks for a secret in every row its own scenario wrote",
}


def _body(function: ast.AST) -> str:
    """The function's code, without its docstring."""
    body = function.body[1:] if ast.get_docstring(function) else function.body
    return "\n".join(map(ast.unparse, body))


def unmarked_walkers(text: str) -> list[str]:
    """The tests in a file that walk the app, themselves or through the file's own helpers and fixtures,
    and carry no marker that says when they run."""
    if not WALK.search(text):
        return []
    tree = ast.parse(text)
    if any(MARKED.search(ast.unparse(node)) for node in tree.body
           if isinstance(node, ast.Assign) and ast.unparse(node.targets[0]) == "pytestmark"):
        return []
    functions = {node.name: node for node in ast.walk(tree) if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))}
    uses = {name: {n.id for n in ast.walk(f) if isinstance(n, ast.Name)} | {a.arg for a in f.args.args}
            for name, f in functions.items()}
    walkers = {name for name, f in functions.items() if WALK.search(_body(f))}
    while more := {name for name in uses.keys() - walkers if uses[name] & walkers}:
        walkers |= more
    return sorted(name for name in walkers if name.startswith("test_")
                  and not any(MARKED.search(ast.unparse(d)) for d in functions[name].decorator_list))


def _unmarked() -> dict[str, list[str]]:
    found = {path.relative_to(ROOT).as_posix(): unmarked_walkers(path.read_text())
             for suite in SUITES for path in (ROOT / suite).rglob("test_*.py")}
    return {rel: names for rel, names in found.items() if names}


@pytest.mark.guard
def test_every_test_that_walks_the_app_is_marked():
    unmarked = _unmarked()
    new = sorted(f"{rel}::{name}" for rel, names in unmarked.items() if rel not in NOT_A_GUARD for name in names)
    assert not new, ("these walk the source, the models or the routes: put @pytest.mark.guard on each, so it "
                     "fails the pull request that breaks it and not the merge queue:\n" + "\n".join(new))
    gone = sorted(NOT_A_GUARD.keys() - unmarked)
    assert not gone, "NOT_A_GUARD names files that need no exception: remove them\n" + "\n".join(gone)


@pytest.mark.guard
def test_it_sees_a_walk_through_a_helper_and_a_fixture():
    text = '''
def _files(): return ROOT.rglob("*.py")
@pytest.fixture
def routes(): return get_openapi_schema()
def test_direct(): assert list(APPS.rglob("*.py"))
def test_helper(): assert _files()
def test_fixture(routes): assert routes
def test_words(): "Nothing here calls rglob()."
@pytest.mark.guard
def test_marked(): assert _files()
'''
    assert unmarked_walkers(text) == ["test_direct", "test_fixture", "test_helper"]
    assert unmarked_walkers("pytestmark = pytest.mark.guard\n" + text) == []

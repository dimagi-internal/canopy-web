"""A failed `advisory` check ends by saying whether it holds a pull request up."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

import conftest


def _said(*failed) -> str:
    """What the end of a run says when these `(file, its markers)` failed."""
    lines = []
    reporter = SimpleNamespace(
        stats={"failed": [SimpleNamespace(nodeid=f"{file}::test_x", keywords=dict.fromkeys(marks, 1)) for file, marks in failed]},
        section=lambda title, **_kw: lines.append(title), write_line=lines.append)
    hook = conftest.pytest_terminal_summary(reporter)
    next(hook)
    with pytest.raises(StopIteration):
        next(hook)
    return "\n".join(lines)


def test_a_check_that_only_warns_says_so():
    said = _said(("tests/test_code_text_is_current.py", ["advisory"]))
    assert "tests/test_code_text_is_current.py: this only warns" in said and "can be left alone" in said
    assert "blocks a pull request" not in said


def test_a_docs_check_says_what_it_blocks():
    said = _said(("tests/test_docs_evidence.py", ["advisory"]), ("tests/test_code_text_is_current.py", ["advisory"]))
    assert "tests/test_docs_evidence.py: blocks a pull request only for what it adds" in said
    assert "tests/test_code_text_is_current.py: this only warns" in said


def test_any_other_failure_is_left_alone():
    assert _said(("tests/test_agents.py", []), ("tests/test_guards_are_marked.py", ["guard"])) == ""

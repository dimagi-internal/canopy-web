"""scripts/ci_new_failures.py: a pull request answers for what it broke, not for what main already had."""
from __future__ import annotations

import os
import subprocess

import pytest

from scripts import ci_new_failures as new

LIMIT = """import pathlib

def test_every_guide_fits():
    over = {p.name: len(p.read_text()) for p in sorted(pathlib.Path("docs").glob("*.md")) if len(p.read_text()) > 10}
    assert not over, "Too big:\\n" + "\\n".join(f"  {n}: {size:,}" for n, size in over.items())
"""


@pytest.fixture
def repo(tmp_path, monkeypatch):
    """A repository whose main holds one guide over its limit, and a way to run the check on a change to it."""
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    who = {f"GIT_{role}_{what}": "t@example.com" for role in ("AUTHOR", "COMMITTER") for what in ("NAME", "EMAIL")}

    def git(*args):
        subprocess.run(["git", "-c", "core.hooksPath=/dev/null", *args], cwd=tmp_path, check=True,
                       capture_output=True, env={**os.environ, **who})

    def write(files):
        for name, text in files.items():
            (tmp_path / name).parent.mkdir(exist_ok=True)
            (tmp_path / name).write_text(text)
        git("add", "-A")
        git("commit", "-qm", "x")

    git("init", "-q")
    write({"tests/test_size.py": LIMIT, "docs/big.md": "x" * 20, "docs/other.md": "x"})

    def check(files, *args):
        write(files)
        return new.main(["HEAD^", *args, "-q", "-p", "no:cacheprovider", "tests/test_size.py"], tmp_path)

    return check


def test_a_fault_main_already_has_does_not_fail_an_unrelated_change(repo, capfd):
    assert repo({"docs/other.md": "y"}, "--only-new-fail") == 0
    said = capfd.readouterr().out
    assert "Already broken on main" in said and "tests/test_size.py::test_every_guide_fits" in said


def test_where_the_queue_refuses_it_too_it_fails_and_is_named_as_mains(repo, capfd):
    assert repo({"docs/other.md": "y"}) == 1
    said = capfd.readouterr().out
    assert "Already broken on main" in said and "This change breaks" not in said


def test_a_second_fault_in_a_test_main_already_fails_is_the_changes(repo, capfd):
    assert repo({"docs/other.md": "y" * 30}, "--only-new-fail") == 1
    said = capfd.readouterr().out
    assert "This change breaks:" in said
    assert "other.md: 30" in said.partition("This change breaks:")[2]
    assert "big.md" not in said.partition("This change breaks:")[2]


@pytest.mark.parametrize("size, code", [(21, 1), (20, 0), (15, 0), (5, 0)])
def test_making_mains_fault_worse_fails_and_making_it_smaller_does_not(repo, size, code):
    assert repo({"docs/big.md": "z" * size, "docs/other.md": "y"}, "--only-new-fail") == code


def test_a_fault_main_does_not_have_fails(repo):
    repo({"docs/big.md": "x"}, "--only-new-fail")
    assert repo({"docs/big.md": "x" * 11}, "--only-new-fail") == 1


@pytest.mark.parametrize("now, before, found", [
    ("docs/a.md:14: `gone`", "docs/a.md:12: `gone`", []),                      # an edit above moved it
    ("a.md:1: `gone`\na.md:9: `gone`", "a.md:1: `gone`", ["a.md:9: `gone`"]),   # twice where main has it once
    ("CLAUDE.md is 40,100 chars", "CLAUDE.md is 40,090 chars", ["CLAUDE.md is 40,100 chars"]),
    ("`tests/test_0065_x.py` is gone", "`tests/test_0066_x.py` is gone", ["`tests/test_0065_x.py` is gone"]),
    ("a.md#top is gone", "", ["a.md#top is gone"]),
])
def test_lines_are_compared_by_what_they_say(now, before, found):
    assert new.new_lines(now, before) == found

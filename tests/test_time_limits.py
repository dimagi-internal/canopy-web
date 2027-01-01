"""A test's time limit goes through tests/_speed.py, so a busy machine fails nobody's change.

scripts/pre_push.py asks `tight_limits` about the changed files before all else."""
import ast
import re
from pathlib import Path

import pytest

from tests import _speed

ROOT = Path(__file__).resolve().parents[1]
CLOCKS = {"monotonic", "process_time", "perf_counter", "thread_time", "time"}
#: From here on a limit is loose enough by itself.
LOOSE = 15
INSTEAD = f"use tests/_speed.py: assert time.process_time() - start < limit(3); outside the Django suite, {LOOSE} s or more"
#: The SDK, the packages and the runner are tested by themselves and cannot import the helper: they take a loose limit.
FILES = [*(ROOT / "tests").rglob("*.py"),
         *(path for part in ("apps", "packages", "runner", "sdk") for path in (ROOT / part).glob("*/tests/**/*.py"))]
#: The same by name, for the push check: a file of another branch is not in this folder.
COVERED = re.compile(r"(?:tests|(?:apps|packages|runner|sdk)/[^/]+/tests)/(?:.+/)?[^/]+\.py")


def _reads_a_clock(node) -> bool:
    return any(isinstance(n, ast.Call) and getattr(n.func, "attr", getattr(n.func, "id", "")) in CLOCKS for n in ast.walk(node))


def tight_limits(source: str) -> list[int]:
    """The lines of `source` that assert a time measured is under a bare number of seconds."""
    found = []
    tree = ast.parse(source)
    for function in (n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))):
        took = {t.id for n in ast.walk(function) if isinstance(n, ast.Assign) and isinstance(n.value, ast.BinOp)
                and isinstance(n.value.op, ast.Sub) and _reads_a_clock(n.value) for t in n.targets if isinstance(t, ast.Name)}
        for check in (n for a in ast.walk(function) if isinstance(a, ast.Assert) for n in ast.walk(a.test)):
            if not isinstance(check, ast.Compare):
                continue
            for left, op, right in zip([check.left, *check.comparators], check.ops, check.comparators):
                timed = isinstance(left, ast.BinOp) and _reads_a_clock(left) or isinstance(left, ast.Name) and left.id in took
                if timed and isinstance(op, (ast.Lt, ast.LtE)) and isinstance(right, ast.Constant) and right.value < LOOSE:
                    found.append(check.lineno)
    return sorted(set(found))


@pytest.mark.guard
def test_no_test_holds_a_busy_machine_to_a_few_seconds():
    tight = [f"{path.relative_to(ROOT)}:{line}" for path in sorted(FILES)
             for line in tight_limits(path.read_text(encoding="utf-8"))]
    assert not tight, INSTEAD + "\n" + "\n".join(tight)


def test_the_push_check_knows_the_same_files_by_name():
    assert all(COVERED.fullmatch(path.relative_to(ROOT).as_posix()) for path in FILES)
    assert not any(map(COVERED.fullmatch, ("apps/a.py", "apps/a/b/tests/c.py", "site/a/tests/b.py", "tests/a.txt", "runner/tests/a.py")))


def test_a_bare_limit_is_seen_and_a_loose_or_shared_one_is_not():
    def lines(check):
        return tight_limits(f"def test_a():\n    start = time.monotonic()\n    took = time.monotonic() - start\n    assert {check}\n")

    assert lines("time.process_time() - start < 3") == lines("took <= 3 and tried") == lines("0 < took < 2.5") == lines("time.time() - start < 5") == [4]
    assert not lines("took < limit(3)") and not lines("took < 60") and not lines("took > 1") and not lines("count < 3")


def test_a_busy_machine_gets_more_time():
    assert _speed.slack({"CI": "true"}) == _speed.slack({}, lambda: (1_000.0,)) == _speed.BUSY
    assert _speed.slack({}, lambda: (0.0,)) == 1

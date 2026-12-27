"""Run tests, and when some fail, say which failures this change made and which main already has.

    uv run python scripts/ci_new_failures.py BASE --only-new-fail tests/test_docs_evidence.py -q
    uv run python scripts/ci_new_failures.py BASE -m guard -q

BASE is the commit the change sits on; everything after it goes to pytest. A check of the whole repository
fails on every pull request once main breaks it, whatever the pull request changed. So the files that failed
run again on BASE, and what each says is wrong is compared line by line: a line BASE does not have, or whose
numbers have grown (a file further over its size limit), is this change's.

With `--only-new-fail` a fault main already has is a warning. Without it, it still fails, named as main's: that
is for tests the merge queue runs too, where letting it pass here would only have the queue refuse it.
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from collections import defaultdict
from collections.abc import Iterator
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ONLY_NEW = "--only-new-fail"
#: pytest's exit codes for "every test passed" and "some failed"; any other is no answer about a test.
PASSED, FAILED = 0, 1
#: A count or a size, not a digit in a name.
_NUMBER = re.compile(r"(?<![\w.,/-])\d[\d,]*(?![\w/])")

#: (the test's file, its name) -> what it says is wrong
Failures = dict[tuple[str, str], str]


def failures(report: Path, root: Path) -> Failures:
    """What a JUnit report says failed. The reason ends where pytest starts showing the values."""
    found: Failures = {}
    for case in ET.parse(report).getroot().iter("testcase"):
        for wrong in (*case.findall("failure"), *case.findall("error")):
            said = wrong.get("message") or wrong.text or ""
            reason = re.split(r"^(?:AssertionError: )?assert ", said, maxsplit=1, flags=re.M)[0].strip()
            found[_file_of(case.get("classname", ""), root), case.get("name", "")] = reason or said
    return found


def _file_of(classname: str, root: Path) -> str:
    """`tests.test_a.TestB` is in tests/test_a.py."""
    parts = classname.split(".")
    while parts and not (root / f"{'/'.join(parts)}.py").is_file():
        parts.pop()
    return f"{'/'.join(parts)}.py" if parts else ""


def _lines(reason: str) -> Iterator[tuple[str, str, tuple[int, ...]]]:
    """Each line, the same without its numbers, and the numbers. The line number in `docs/a.md:12:` is
    left out of both: an edit above it moves it."""
    for line in filter(str.strip, reason.splitlines()):
        still = re.sub(r"(?<=[\w)]):\d+(?=:|$|\s)|(?<=^  line )\d+", "", line.rstrip())
        yield line, _NUMBER.sub("#", still), tuple(int(n.replace(",", "")) for n in _NUMBER.findall(still))


def new_lines(now: str, before: str) -> list[str]:
    """The lines of `now` that `before` has not, or has with smaller numbers."""
    had: dict[str, list[tuple[int, ...]]] = defaultdict(list)
    for _, text, numbers in _lines(before):
        had[text].append(numbers)
    new = []
    for line, text, numbers in _lines(now):
        match = next((n for n in had[text] if all(a <= b for a, b in zip(numbers, n))), None)
        if match is None:
            new.append(line)
        else:
            had[text].remove(match)
    return new


def _pytest(root: Path, args: list[str], *, quiet: bool = False) -> tuple[int, Failures]:
    env = {**os.environ, "PYTHONPATH": str(root)}
    if quiet:  # the files are named, and BASE may put them in another shard
        env.pop("PYTEST_SHARD", None)
    with tempfile.TemporaryDirectory() as tmp:
        report = Path(tmp, "junit.xml")
        code = subprocess.run([sys.executable, "-m", "pytest", *args, f"--junitxml={report}"], cwd=root,
                              env=env,
                              stdout=subprocess.DEVNULL if quiet else None).returncode
        return code, failures(report, root) if report.is_file() else {}


def on_base(base: str, args: list[str], files: set[str], root: Path) -> Failures | None:
    """What fails in `files` on BASE, or None when that cannot be told."""
    with tempfile.TemporaryDirectory() as tmp:
        tree = Path(tmp, "base")
        subprocess.run(["git", "worktree", "add", "--quiet", "--detach", str(tree), base], cwd=root, check=True)
        try:
            there = sorted(f for f in files if (tree / f).is_file())
            # The same options; the files named are the ones that failed.
            options = [a for a in args if not a.split("::")[0].endswith(".py")]
            code, found = _pytest(tree, [*options, *there], quiet=True) if there else (PASSED, {})
            return found if code in (PASSED, FAILED) else None
        finally:
            subprocess.run(["git", "worktree", "remove", "--force", str(tree)], cwd=root, check=False)


def main(argv: list[str], root: Path = ROOT) -> int:
    base, *args = argv
    only_new = ONLY_NEW in args
    args = [a for a in args if a != ONLY_NEW]
    code, now = _pytest(root, args)
    if code != FAILED or not now:
        return code
    print("\nDoes the commit this change sits on fail the same tests?", flush=True)
    before = on_base(base, args, {file for file, _ in now}, root)
    if before is None:
        print("The tests do not run there, so every failure counts as this change's.")
        return code
    new = {test: new_lines(why, before[test]) if test in before else why.splitlines() or [""]
           for test, why in now.items()}
    mains = [test for test, lines in new.items() if not lines]
    if mains:
        print("::warning::Already broken on main, not by this change. Don't copy a fix into this branch: "
              "look for the open pull request that fixes it, or open one with nothing else in it.")
        print(*(f"  {file}::{name}" for file, name in mains), sep="\n")
    ours = {test: lines for test, lines in new.items() if lines}
    if ours:
        print("::error::This change breaks:" if mains else "This change breaks:")
    for (file, name), lines in ours.items():
        print(f"  {file}::{name}", *(f"    {line.strip()}" for line in lines[:20]), sep="\n")
    if ours:
        return FAILED
    if only_new:
        return PASSED
    print("The merge queue refuses it too, so nothing merges until main is fixed. Then run this check again.")
    return FAILED


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    sys.exit(main(sys.argv[1:]))

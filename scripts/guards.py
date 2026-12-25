"""Run the structural guards in one command that fits a cloud agent's 270-second wait.

`pytest -n 4 -m guard` spreads each file's tests over every worker, so each worker repeats that file's
sweep of the source, and every worker imports the whole suite to find the guards. This keeps a file on one
worker and hands pytest only the files that hold a guard.

    uv run python scripts/guards.py              # all of them, one worker per core
    uv run python scripts/guards.py --part 1/4   # a quarter of the files: on a busy machine, run 1/4 to 4/4,
                                                 # one after another
    uv run python scripts/guards.py -k tenancy   # anything else goes to pytest

Each run uses every core, so runs started together take turns.
"""
from __future__ import annotations

import argparse
import contextlib
import hashlib
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MARK = re.compile(r"\bmark\.guard\b")


def guard_files(root: Path = ROOT) -> list[str]:
    """The test files that mark a guard, as paths from `root`."""
    found = (p for top in ("apps", "tests") for p in (root / top).rglob("test_*.py"))
    return sorted(str(p.relative_to(root)) for p in found if MARK.search(p.read_text(encoding="utf-8")))


def split_args(argv: list[str]) -> tuple[str, list[str]]:
    """Our `--part`, and everything else for pytest."""
    parser = argparse.ArgumentParser(add_help=False, allow_abbrev=False)
    parser.add_argument("--part", default="1/1")
    known, extra = parser.parse_known_args(argv)
    return known.part, extra


def part_of(files: list[str], part: str) -> list[str]:
    """Part N of M of `files`; the M parts together hold each file once."""
    found = re.fullmatch(r"(\d+)/(\d+)", part)
    n, m = (int(found[1]), int(found[2])) if found else (0, 0)
    if not 1 <= n <= m:
        sys.exit(f"--part {part}: give N/M with N from 1 to M, e.g. --part 1/4")
    return files[n - 1::m]


def command(extra: list[str], cores: int, part: str = "1/1") -> list[str]:
    return [sys.executable, "-m", "pytest", "-n", str(cores), "--dist", "loadfile", "-m", "guard",
            *part_of(guard_files(), part), *extra]


def _say(text: str) -> None:
    print(text, file=sys.stderr, flush=True)


@contextlib.contextmanager
def one_at_a_time(lock: Path, say=_say):
    """Wait for this checkout's other guard runs: together they finish later than in turn, or not at all."""
    try:
        import fcntl
    except ImportError:  # Windows has no flock: runs there share the cores
        yield
        return
    with open(lock, "w") as held:
        try:
            fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            say("guards: another run in this checkout is using the cores; waiting for it to finish")
            fcntl.flock(held, fcntl.LOCK_EX)
        yield


def lock_path(root: Path = ROOT) -> Path:
    """One lock per checkout and user, outside the repository."""
    uid = os.getuid() if hasattr(os, "getuid") else 0
    return Path(tempfile.gettempdir()) / f"canopy-web-guards-{uid}-{hashlib.sha256(str(root).encode()).hexdigest()[:12]}.lock"


if __name__ == "__main__":
    part, extra = split_args(sys.argv[1:])
    cmd = command(extra, os.cpu_count() or 1, part)
    with one_at_a_time(lock_path()):
        code = subprocess.call(cmd, cwd=ROOT)
    sys.exit(code)

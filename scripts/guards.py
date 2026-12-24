"""Run the structural guards in one command that fits a cloud agent's 270-second wait.

`pytest -n 4 -m guard` spreads each file's tests over every worker, so each worker repeats that file's
sweep of the source, and every worker imports the whole suite to find the guards. This keeps a file on one
worker and hands pytest only the files that hold a guard.

    uv run python scripts/guards.py              # all of them, one worker per core
    uv run python scripts/guards.py -k tenancy   # anything else goes to pytest
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
MARK = re.compile(r"\bmark\.guard\b")


def guard_files(root: Path = ROOT) -> list[str]:
    """The test files that mark a guard, as paths from `root`."""
    found = (p for top in ("apps", "tests") for p in (root / top).rglob("test_*.py"))
    return sorted(str(p.relative_to(root)) for p in found if MARK.search(p.read_text(encoding="utf-8")))


def command(extra: list[str], cores: int) -> list[str]:
    return [sys.executable, "-m", "pytest", "-n", str(cores), "--dist", "loadfile", "-m", "guard",
            *guard_files(), *extra]


if __name__ == "__main__":
    sys.exit(subprocess.call(command(sys.argv[1:], os.cpu_count() or 1), cwd=ROOT))

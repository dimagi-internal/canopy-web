"""`cloud_runner.py` takes no new subject: a new machine starts from that one file, and everything
else it needs it finds in the clone's `packages/`, so that is where new code goes. A guard, so the change that
goes over is told before its push and on its own pull request, not in the merge queue."""
from __future__ import annotations

import pathlib

import pytest

pytestmark = pytest.mark.guard

RUNNER = pathlib.Path(__file__).resolve().parents[1] / "runner" / "ec2" / "cloud_runner.py"
#: Lower it when code moves out. Never raise it for a new subject.
MAX_LINES = 22_000


def test_the_runner_file_stays_under_its_ceiling():
    lines = len(RUNNER.read_text(encoding="utf-8").splitlines())
    assert lines <= MAX_LINES, (
        f"cloud_runner.py is {lines} lines (ceiling {MAX_LINES}): move a subject it can load after start to "
        "packages/ (as packages/canopy_runtime and packages/canopy_transcript are)")

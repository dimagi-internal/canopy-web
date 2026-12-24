"""Which failed runner releases are re-run (`scripts/retry_runner_release.py`)."""
from __future__ import annotations

import pytest

from scripts.retry_runner_release import MAX_ATTEMPTS, failed_jobs, verdict

NO_MACHINE = ["The job was not acquired by Runner of type hosted even after multiple attempts",
              "Due to capacity constraints, jobs targeting macOS arm64 runners may experience longer queue times."]
BROKEN = ["Process completed with exit code 1."]


def _run(**kw):
    return {"status": "completed", "conclusion": "failure", "run_attempt": 1} | kw


def test_a_release_github_had_no_machine_for_is_re_run():
    assert verdict(_run(), [NO_MACHINE])[0]


@pytest.mark.parametrize("run, failed", [
    (None, []),
    (_run(status="in_progress", conclusion=None), []),
    (_run(conclusion="success"), []),
    (_run(conclusion="cancelled"), []),
    (_run(), []),
    (_run(), [BROKEN]),
    (_run(), [NO_MACHINE, BROKEN]),
    (_run(), [NO_MACHINE[1:]]),
    (_run(run_attempt=MAX_ATTEMPTS), [NO_MACHINE]),
])
def test_anything_else_is_left_alone(run, failed):
    assert not verdict(run, failed)[0]


def test_a_skipped_smoke_test_is_not_a_failure():
    jobs = [{"conclusion": c} for c in ("success", "skipped", "failure", "timed_out", None)]
    assert [j["conclusion"] for j in failed_jobs(jobs)] == ["failure", "timed_out"]

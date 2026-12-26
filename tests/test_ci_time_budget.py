"""The nightly look at how long each merge-queue job takes (scripts/ci_time_budget.py)."""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from scripts.ci_time_budget import markdown, over_budget


def _took(seconds: float, **fields) -> dict:
    start = datetime(2026, 1, 1, tzinfo=UTC)
    return {"started_at": start.isoformat(), "completed_at": (start + timedelta(seconds=seconds)).isoformat(), **fields}


def _job(name: str, seconds: float, conclusion: str = "success") -> dict:
    steps = [_took(seconds - 20, name="Run the tests"), _took(20, name="Set up")]
    return _took(seconds, name=name, conclusion=conclusion, steps=steps)


def test_one_slow_machine_is_not_a_slow_job():
    assert over_budget([[_job("a", 300)], [_job("a", 310)], [_job("a", 900)]]) == {}


def test_a_job_usually_over_is_named_with_its_slowest_step():
    over = over_budget([[_job("a", 400), _job("b", 100)], [_job("a", 420)], [_job("a", 300)]])
    assert over == {"a": (400, ["Run the tests (400 s)", "Set up (20 s)"])}
    assert "**a**: 400 s" in markdown(over)


def test_a_run_that_skipped_its_steps_or_failed_does_not_hide_a_slow_job():
    skipped, failed = [_job("a", 25)] * 5, [_job("a", 90, "failure")] * 5
    assert list(over_budget([skipped, failed, [_job("a", 400)]])) == ["a"]


def test_a_job_taken_out_of_the_workflow_is_not_reported():
    assert over_budget([[_job("a", 100)], [_job("gone", 900)], [_job("gone", 900)]]) == {}


def test_nothing_over_writes_nothing():
    assert markdown({}) == ""

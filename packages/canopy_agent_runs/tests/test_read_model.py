"""Read-model + status-derivation tests (no DB needed)."""
from __future__ import annotations

import datetime as dt

import pytest

from canopy_agent_runs.schemas import Gate, Run, Step, derive_status


def _step(key: str, status: str, ordinal: int = 0) -> Step:
    return Step(key=key, status=status, ordinal=ordinal)


@pytest.mark.parametrize(
    "statuses, expected",
    [
        ([], "pending"),
        (["complete", "skipped"], "complete"),  # all terminal
        (["complete", "running"], "in_progress"),  # any non-terminal
        # failed is not in TERMINAL_STEP_STATUSES → the run is still in_progress
        (["complete", "failed"], "in_progress"),
    ],
)
def test_derive_status(statuses, expected):
    steps = [_step(chr(ord("a") + i), st, i) for i, st in enumerate(statuses)]
    assert derive_status(steps) == expected


def test_run_with_derived_status_recomputes():
    run = Run(
        id="1", agent_slug="echo", status="pending",
        steps=[_step("a", "complete", 0), _step("b", "complete", 1)],
    )
    assert run.with_derived_status().status == "complete"


def test_gate_is_open_when_undecided():
    assert Gate(step_key="a").is_open is True
    decided = Gate(step_key="a", decided_at=dt.datetime.now(dt.timezone.utc))
    assert decided.is_open is False

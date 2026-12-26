"""`PR fast checks` repeats three of `Migrations and packages`'s steps; they must stay the same.

ci.yml's fast job runs the lint, migration-sync and system-check commands early so a PR fails
in a minute instead of in the queue. If the two copies drift, the fast job
passes what the real job rejects (or the reverse), and the point of it is lost. The comment
above the copy says "keep them in step"; this is that, enforced.
"""
from __future__ import annotations

import re

import yaml

from tests._source import ROOT

CI = ROOT / ".github" / "workflows" / "ci.yml"

#: The steps both jobs carry, by the command they run.
SHARED = (
    "ruff check",
    "makemigrations --check",
    "manage.py check",
)


def _jobs() -> dict:
    return yaml.safe_load(CI.read_text())["jobs"]


def _job_named(prefix: str) -> dict:
    (job,) = [j for j in _jobs().values() if str(j.get("name", "")).startswith(prefix)]
    return job


def _step_for(job: dict, needle: str) -> dict:
    # The command as a whole word: `manage.py check` is not `manage.py check_migration_rollout`.
    command = re.compile(re.escape(needle) + r"(\s|$)")
    (step,) = [s for s in job["steps"] if command.search(str(s.get("run", "")))]
    return step


def _normalised(step: dict) -> dict:
    """What a step does: its command and the environment it runs it in. The `if:` gate
    (the queue job skips these on a push) and the step `name` are about where it runs."""
    return {"run": " ".join(str(step["run"]).split()), "env": step.get("env") or {}}


def test_the_fast_job_runs_the_same_checks_as_the_queue():
    queue = _job_named("Migrations and packages")
    fast = _job_named("PR fast checks")
    for needle in SHARED:
        assert _normalised(_step_for(fast, needle)) == _normalised(_step_for(queue, needle)), (
            f"ci.yml: the `{needle}` step differs between `Migrations and packages` and `PR fast checks`; "
            "change both together")


def test_each_shared_step_runs_in_every_queue_run():
    queue = _job_named("Migrations and packages")
    for needle in SHARED:
        assert _step_for(queue, needle).get("if") == "github.event_name != 'push'", needle


def test_the_required_check_waits_for_every_suite():
    """A suite missing from the gate's `needs:` would run and never block."""
    jobs = _jobs()
    gate = jobs.pop("test-backend-gate")
    assert {name for name in jobs if name.startswith("test-")} <= set(gate["needs"])

"""Is any merge-queue job over its time budget?

    python3 scripts/ci_time_budget.py [--markdown FILE]     # needs gh

A queue run takes as long as its slowest job, so each has the same budget. The number judged is
the median over the last green queue runs, waiting for a machine left out: one slow machine is not
a slow suite. `--markdown` writes what is over to FILE, empty when nothing is.
docs/architecture/testing.md § The time budget says what to do about it.
"""
from __future__ import annotations

import argparse
import collections
import json
import os
import statistics
import subprocess
from datetime import datetime
from pathlib import Path

BUDGET_SECONDS = 6 * 60
RUNS = 20
#: A job that skipped its steps (scripts/ci_scope.py) says nothing about how long they take.
DID_NOTHING_SECONDS = 60


def seconds(item: dict) -> float:
    start, end = (datetime.fromisoformat(item[k]) for k in ("started_at", "completed_at"))
    return (end - start).total_seconds()


def over_budget(runs: list[list[dict]], budget: float = BUDGET_SECONDS) -> dict[str, tuple[float, list[str]]]:
    """Each job over budget: its median seconds, and its slowest steps in the longest run.

    `runs` is each run's jobs, newest first; a job the newest run no longer has is gone from ci.yml."""
    current = {job["name"] for job in runs[0]} if runs else set()
    by_name: dict[str, list[dict]] = collections.defaultdict(list)
    for job in (job for run in runs for job in run):
        if job["name"] in current and job["conclusion"] == "success" and seconds(job) > DID_NOTHING_SECONDS:
            by_name[job["name"]].append(job)
    over = {}
    for name, ran in by_name.items():
        median = statistics.median(map(seconds, ran))
        if median > budget:
            steps = [s for s in max(ran, key=seconds)["steps"] if s.get("started_at") and s.get("completed_at")]
            slowest = sorted(steps, key=seconds, reverse=True)[:3]
            over[name] = (median, [f"{s['name']} ({seconds(s):.0f} s)" for s in slowest])
    return over


def markdown(over: dict[str, tuple[float, list[str]]]) -> str:
    if not over:
        return ""
    lines = [f"- **{name}**: {median:.0f} s, budget {BUDGET_SECONDS} s. Slowest: {', '.join(steps)}"
             for name, (median, steps) in sorted(over.items(), key=lambda kv: -kv[1][0])]
    return "\n".join([f"Median of the last {RUNS} green merge queue runs:", "", *lines, "",
                      "What to do: docs/architecture/testing.md § The time budget.", ""])


def _gh(path: str) -> dict:
    return json.loads(subprocess.run(["gh", "api", path], capture_output=True, text=True, check=True).stdout)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--markdown", type=Path)
    args = ap.parse_args()
    repo = f"repos/{os.environ.get('GH_REPO', 'dimagi-internal/canopy-web')}/actions"
    runs = _gh(f"{repo}/workflows/ci.yml/runs?event=merge_group&status=success&per_page={RUNS}")["workflow_runs"]
    text = markdown(over_budget([_gh(f"{repo}/runs/{run['id']}/jobs?per_page=100")["jobs"] for run in runs]))
    print(text or "Every merge queue job is inside its budget.")
    if args.markdown:
        args.markdown.write_text(text)


if __name__ == "__main__":
    main()

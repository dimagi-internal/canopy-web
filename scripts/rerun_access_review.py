"""Run a pull request's required job again after its text was edited, so that the job reads the text as it is now.

    python3 scripts/rerun_access_review.py <pull request number>

`Backend tests` reads the review of a changed access rule (scripts/access_review.py) from the pull request's text. Only
that job is run again; the results of the jobs it waits for stand. One that is yet to start reads the new text by
itself. One that has started may have read the old text, and GitHub runs a job again only once its whole run has
ended, so this waits for that. When CI was cancelled that job cannot pass by itself, and the run's summary says so. Run by `.github/workflows/access-review-edited.yml`; needs `gh` and GITHUB_REPOSITORY.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time

WORKFLOW = "ci.yml"
REQUIRED_CHECK = "Backend tests"
#: Seconds between looks at a run that is about to end, and how many: longer than the job may take.
LOOK, LOOKS = 10, 80
STARTED = ("in_progress", "completed")


def _api(path: str, *args: str) -> dict:
    out = subprocess.run(["gh", "api", path, *args], check=True, capture_output=True, text=True, timeout=30).stdout
    return json.loads(out or "{}")


def look(repo: str, number: int) -> tuple[int | None, str]:
    """(the job to run again, or None; why). Raises `Wait` when neither can be said yet."""
    pr = _api(f"{repo}/pulls/{number}")
    if pr["state"] != "open":
        return None, "the pull request is closed"
    # Of its newest commit only: an older commit's run, run again, would cancel the newest one's (ci.yml `concurrency`).
    runs = _api(f"{repo}/actions/workflows/{WORKFLOW}/runs?event=pull_request&head_sha={pr['head']['sha']}&per_page=20")
    # GitHub names no pull request for a fork's run.
    run = next((r for r in runs["workflow_runs"]
                if not r["pull_requests"] or number in [p["number"] for p in r["pull_requests"]]), None)
    if run is None:
        return None, "CI has not begun on its newest commit, and will read the new text"
    jobs = _api(f"{repo}/actions/runs/{run['id']}/jobs?filter=latest&per_page=100")["jobs"]
    job = next((j for j in jobs if j["name"] == REQUIRED_CHECK), None)
    cut = [j["name"] for j in jobs if j.get("conclusion") == "cancelled" and j is not job]
    if run["status"] == "completed" and cut:
        return job and job["id"], (f"{run['html_url']} was cancelled ({', '.join(cut)}), so `{REQUIRED_CHECK}` stays red whatever "
                                   f"the text says. Run the rest again: `gh run rerun {run['id']} --failed`, or push")
    if job is None or job["status"] not in STARTED:
        return None, f"{run['html_url']}: `{REQUIRED_CHECK}` has not begun, and will read the new text"
    if run["status"] != "completed":
        raise Wait(f"{run['html_url']} is about to end")
    return job["id"], f"{run['html_url']} has ended"


class Wait(Exception):
    pass


def main(repo: str, number: int) -> int:
    for _ in range(LOOKS):
        try:
            job, why = look(repo, number)
            if job is not None:
                _api(f"{repo}/actions/jobs/{job}/rerun", "-X", "POST")
            said = f"{why} -> {'nothing to do' if job is None else f'running `{REQUIRED_CHECK}` again'}"
            print(said)
            if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
                with open(summary, "a", encoding="utf-8") as out:
                    out.write(said + "\n")
            return 0
        except Wait as exc:
            print(exc, flush=True)
        except (subprocess.SubprocessError, ValueError) as exc:  # GitHub is away, or another edit was quicker
            print(f"GitHub refused: {getattr(exc, 'stderr', None) or exc}", flush=True)
        time.sleep(LOOK)
    print(f"::error::`{REQUIRED_CHECK}` could not be run again: run it by hand, or push.")
    return 1


if __name__ == "__main__":
    sys.exit(main(f"repos/{os.environ['GITHUB_REPOSITORY']}", int(sys.argv[1])))

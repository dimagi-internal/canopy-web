"""Re-run a Runner release with a job that never got a machine from GitHub.

GitHub gives up on a hosted-runner job it cannot place ("The job was not acquired by
Runner of type hosted"). The release then publishes without that platform, and its
computers wait for the next runner commit. Re-running the failed jobs once there is
capacity adds it; the publish job rewrites the release when a re-run has more platforms.

A release whose every failure is a build or smoke test that ran is left alone: that needs
a fix. One such failure does not stop the retry of a job that never ran.
Only main's newest release is looked at, because a newer one ships every platform itself.
Run by `.github/workflows/runner-release-retry.yml`; needs `gh` and GITHUB_REPOSITORY.

`--wait` is for a release that asked for its retry itself, from its own last job: it waits
for that run to end, and, when there is something to retry, `PAUSE` before retrying.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time

WORKFLOW = "runner-release.yml"
NOT_ACQUIRED = "was not acquired by Runner"
#: An attempt that gets no machine takes 15 minutes to say so, and `PAUSE` follows it: about 16 hours of
#: trying. GitHub allows 50.
MAX_ATTEMPTS = 40
#: Seconds. Between an attempt and the next, so a shortage is not met with a constant re-run.
PAUSE = 600
#: Seconds between looks at a run that is about to end, and how many.
LOOK, LOOKS = 15, 20


def failed_jobs(jobs: list[dict]) -> list[dict]:
    return [j for j in jobs if j["conclusion"] not in ("success", "skipped", None)]


def verdict(run: dict | None, failed: list[list[str]]) -> tuple[bool, str]:
    """(re-run it?, why). `failed` holds each failed job's annotation messages."""
    if run is None:
        return False, "no release run on main"
    if run["status"] != "completed":
        return False, "the newest release is still running"
    if run["conclusion"] != "failure":
        return False, f"the newest release ended {run['conclusion']}"
    unplaced = sum(any(NOT_ACQUIRED in m for m in messages) for messages in failed)
    if not unplaced:
        return False, "every job got a machine, so what failed needs a fix, not a retry"
    if run["run_attempt"] >= MAX_ATTEMPTS:
        return False, f"gave up after {MAX_ATTEMPTS} attempts"
    return True, f"GitHub had no machine for {unplaced} job(s) on attempt {run['run_attempt']}"


def _api(path: str) -> dict | list:
    out = subprocess.run(["gh", "api", path], check=True, capture_output=True, text=True)
    return json.loads(out.stdout)


def _newest(repo: str) -> dict | None:
    # Never a pull request's run: those publish nothing.
    runs = _api(f"{repo}/actions/workflows/{WORKFLOW}/runs?branch=main&exclude_pull_requests=true&per_page=20")
    return next((r for r in runs["workflow_runs"] if r["event"] != "pull_request"), None)


def _look(repo: str) -> tuple[dict | None, bool, str]:
    run = _newest(repo)
    failed: list[list[str]] = []
    if run and run["conclusion"] == "failure":
        jobs = _api(f"{repo}/actions/runs/{run['id']}/jobs?filter=latest&per_page=100")["jobs"]
        failed = [[a["message"] for a in _api(f"{repo}/check-runs/{j['id']}/annotations")]
                  for j in failed_jobs(jobs)]
    return (run, *verdict(run, failed))


def main(argv: list[str]) -> None:
    repo = f"repos/{os.environ['GITHUB_REPOSITORY']}"
    wait = "--wait" in argv
    run, retry, why = _look(repo)
    for _ in range(LOOKS if wait else 0):
        if run is None or run["status"] == "completed":
            break
        time.sleep(LOOK)
        run, retry, why = _look(repo)
    if wait and retry:
        print(f"{why}; trying again in {PAUSE // 60} minutes", flush=True)
        time.sleep(PAUSE)
        run, retry, why = _look(repo)   # a newer release, or somebody's own re-run, may have come meanwhile
    print(f"{run['html_url'] if run else WORKFLOW}: {why} -> {'re-running' if retry else 'nothing to do'}")
    if retry:
        subprocess.run(["gh", "api", "-X", "POST", f"{repo}/actions/runs/{run['id']}/rerun-failed-jobs"], check=True)


if __name__ == "__main__":
    main(sys.argv[1:])

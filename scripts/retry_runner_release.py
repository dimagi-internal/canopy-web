"""Re-run a Runner release whose Mac jobs never got a machine from GitHub.

GitHub gives up on a hosted-runner job it cannot place ("The job was not acquired by
Runner of type hosted"). The release then publishes without macOS, and every Mac waits
for the next runner commit. Re-running the failed jobs once there is capacity adds the
Mac build; the publish job rewrites the release when a re-run has every platform.

Only that failure is retried: a build or smoke test that ran and failed is a real one.
Only main's newest release is looked at, because a newer one ships both platforms itself.
Run by `.github/workflows/runner-release-retry.yml`; needs `gh` and GITHUB_REPOSITORY.
"""
from __future__ import annotations

import json
import os
import subprocess

WORKFLOW = "runner-release.yml"
NOT_ACQUIRED = "was not acquired by Runner"
MAX_ATTEMPTS = 12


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
    if not failed or not all(any(NOT_ACQUIRED in m for m in messages) for messages in failed):
        return False, "a job ran and failed, so it needs a fix, not a retry"
    if run["run_attempt"] >= MAX_ATTEMPTS:
        return False, f"gave up after {MAX_ATTEMPTS} attempts"
    return True, f"GitHub had no machine for {len(failed)} job(s) on attempt {run['run_attempt']}"


def _api(path: str) -> dict | list:
    out = subprocess.run(["gh", "api", path], check=True, capture_output=True, text=True)
    return json.loads(out.stdout)


def main() -> None:
    repo = f"repos/{os.environ['GITHUB_REPOSITORY']}"
    # Never a pull request's run: those publish nothing.
    runs = _api(f"{repo}/actions/workflows/{WORKFLOW}/runs?branch=main&exclude_pull_requests=true&per_page=20")
    run = next((r for r in runs["workflow_runs"] if r["event"] != "pull_request"), None)
    failed: list[list[str]] = []
    if run and run["conclusion"] == "failure":
        jobs = _api(f"{repo}/actions/runs/{run['id']}/jobs?filter=latest&per_page=100")["jobs"]
        failed = [[a["message"] for a in _api(f"{repo}/check-runs/{j['id']}/annotations")]
                  for j in failed_jobs(jobs)]
    retry, why = verdict(run, failed)
    print(f"{run['html_url'] if run else WORKFLOW}: {why} -> {'re-running' if retry else 'nothing to do'}")
    if retry:
        subprocess.run(["gh", "api", "-X", "POST", f"{repo}/actions/runs/{run['id']}/rerun-failed-jobs"], check=True)


if __name__ == "__main__":
    main()

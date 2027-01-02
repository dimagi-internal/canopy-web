"""Notices that CI jobs are waiting for GitHub's machines, and has an agent ask for a burst.

A plain job on a schedule (.canopy/jobs.yaml, README.md "Noticing that one is needed"), so a look costs no model. It
starts nothing that costs money: it presses Run now on the one schedule its job login names. That agent files the
request, and an owner still approves it with a passkey.

It reads the public repos it is given with no credential. GitHub allows 60 such calls an hour, hence `READ`.
"""
from __future__ import annotations

import json
import os
import sys
import time
import urllib.error
from pathlib import Path

from burst import LABEL, ORG, GitHub, HttpFailed, http, iso, ts

MANY, WAIT_S = 10, 3 * 60   # this many jobs, each waiting this long. Replayed over six real days: README.md
READ = 5                    # runs read in one look, at most; with the lists, 9 calls. Every 10 minutes: 54 an hour
OLD_S = 6 * 3600            # a run from before this is one GitHub forgot


def unsigned(method: str, url: str, token: str, body=None, tries: int = 3, sleep=time.sleep):
    """`http` with no credential. A blip is not a failed look: only what lasts is."""
    for left in reversed(range(tries)):
        try:
            return http(method, url, "", body)
        except (HttpFailed, urllib.error.URLError, TimeoutError) as e:
            if not left or (isinstance(e, HttpFailed) and e.status < 500):
                raise
            sleep(5)


def waiting(gh, now: float) -> int | None:
    """Jobs that have waited too long for GitHub's machines, counted up to `MANY`. None while a burst is on."""
    runs = {}
    for repo in gh.repos:
        for status in ("queued", "in_progress"):
            got = gh("GET", repo, f"workflows/{gh.WORKFLOW}/runs?status={status}&per_page=50&created=%3E{iso(now - OLD_S)}")
            runs |= {r["id"]: (status == "queued", r["created_at"], repo) for r in got["workflow_runs"]
                     if now - ts(r["created_at"]) >= WAIT_S}
    n = 0
    # What has not begun at all comes first, then the newest: in an old run the jobs still to start are few.
    for run, (_, _, repo) in sorted(runs.items(), key=lambda x: x[1], reverse=True)[:READ]:
        jobs = gh("GET", repo, f"runs/{run}/jobs?per_page=100")["jobs"]
        if any(LABEL in j["labels"] and j["status"] != "completed" for j in jobs):
            return None
        n += sum(j["status"] == "queued" and now - ts(j["created_at"]) >= WAIT_S for j in jobs)
        if n >= MANY:
            break
    return n


def main(repos: list[str], call=unsigned, press=http, now=time.time) -> int:
    login = Path(os.environ.get("CANOPY_JOB_TOKENS", "")) / "canopy-login.json"
    if not repos or not login.is_file():
        print("This runs as a canopy job that may press Run now on one schedule, with the repos to watch named.")
        return 1
    try:
        n = waiting(GitHub(ORG, dict.fromkeys(repos, ""), call=call), now())
    except HttpFailed as e:
        if e.status not in (403, 429):
            raise
        print("GitHub's hourly limit for calls with no login is used up. The next look tries again.")
        return 0
    if n is None or n < MANY:
        print("a burst is on" if n is None else f"{n} jobs have waited {WAIT_S // 60} minutes: no burst is needed")
        return 0
    a = json.loads(login.read_text())
    [schedule] = a["may"]["run_now"]
    started = press("POST", f"{a['url']}/schedules/{schedule}/run-now", a["token"], {}, header=a["header"])["started"]
    print(f"{MANY} jobs or more have waited {WAIT_S // 60} minutes: "
          + ("an agent was started to ask for a burst" if started else "an agent is already on it"))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

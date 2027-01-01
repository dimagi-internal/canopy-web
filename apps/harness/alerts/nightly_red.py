"""Alert source `nightly_red`: a scheduled workflow of canopy-web, or of a repo beside it, keeps failing on main.

A scheduled run blocks nobody's merge, so a red one is only an issue or a line in GitHub until someone
looks. This puts one that has not passed in its last `RED_RUNS` runs (one, for a check in `WEEKLY`) in front of the agent that keeps
canopy running (the one canopy's own organisation named for failures, `auto_debug.debugger_for`), one alert per workflow, in that agent's workspace. The
alert framework starts that agent's work on it (`alert_work`). No person is told.

`WORKFLOWS` is every workflow with a `schedule:` (held by a test). Their runs are read from GitHub with no
login, as the repository is public, at most once per `EVERY`. A run that was cancelled or ran out of
time proved nothing, so it counts as red. Only a scheduled run counts, so the alert closes with the next one
that passes. For a check in `WEEKLY` a run started by hand on main counts too: a fix is shown to work the same
day, not left open for a week.

`OTHER_REPOS` are read whole, one request each: every workflow with a scheduled run among the repo's newest
`PAGE`, so a new one needs no line here. One that runs too seldom to have `RED_RUNS` there (a weekly one) counts
at its first red run.

GitHub not answering says nothing about main: the last reading stands, and with none `reconcile` raises,
which leaves every alert as it is (`alerts.tick`).
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

import requests
from django.core.cache import cache

from apps.attention.alerts import DISMISS, Action, Raise

from .. import auto_debug

logger = logging.getLogger(__name__)

KIND = "nightly_red"
SEVERITY = "action"
HANDLER = "agent"
CONFIRM_WITHIN = None
CLOSING_ACTION_IDS = ("dismiss",)

REPO = "dimagi-internal/canopy-web"
WORKFLOWS = (
    "ci.yml", "codeql-actions.yml", "codeql-js.yml", "codeql-python.yml", "contract-nightly.yml",
    "dependency-caps.yml", "hcp-spec-probe.yml", "job-broker-systemd.yml", "live-dialog.yml",
    "nightly-walks.yml", "runner-release-retry.yml", "runner-windows.yml", "turn-broker-systemd.yml",
)
#: The public repos beside it that have scheduled workflows.
OTHER_REPOS = ("dimagi-internal/ace-web", "dimagi-internal/canopy", "dimagi-internal/connect-labs")
#: About ten days of them, so a weekly one is among them. 100 take GitHub up to five seconds.
PAGE = 60
RED_RUNS = 3
#: A week between runs is long enough to wait: the first red one counts.
WEEKLY = frozenset({"contract-nightly.yml"})
#: GitHub allows 60 requests an hour without a login, and one reading takes one per workflow.
EVERY = timedelta(hours=3)
RETRY_AFTER = timedelta(minutes=30)
KEEP = timedelta(days=7)
TIMEOUT = 3.0
PAGE_TIMEOUT = 10.0
READING, ASKED = "harness:nightly_red:reading", "harness:nightly_red:asked"


class Unread(Exception):
    """GitHub has not said how the scheduled runs went."""


def _runs_needed(workflow: str) -> int:
    return 1 if workflow in WEEKLY else RED_RUNS


def _raw_get(workflow: str):
    """One workflow's last finished runs on main, the scheduled ones only unless it is weekly. A seam, so tests never reach GitHub (conftest.py)."""
    only = {} if workflow in WEEKLY else {"event": "schedule"}
    return requests.get(
        f"https://api.github.com/repos/{REPO}/actions/workflows/{workflow}/runs",
        params={**only, "branch": "main", "status": "completed", "per_page": RED_RUNS}, timeout=TIMEOUT)


def _raw_recent(repo: str):
    """The newest finished scheduled runs on a repo's main, of every workflow. A seam, as `_raw_get` is."""
    return requests.get(f"https://api.github.com/repos/{repo}/actions/runs", timeout=PAGE_TIMEOUT,
                        params={"event": "schedule", "branch": "main", "status": "completed", "per_page": PAGE})


def _read_other(repo: str) -> dict[str, dict]:
    """`repo/file` -> the same, for the workflows of a repo beside canopy-web."""
    resp = _raw_recent(repo)
    resp.raise_for_status()
    by_file: dict[str, list[dict]] = {}
    for run in resp.json()["workflow_runs"]:
        by_file.setdefault(run["path"].partition("@")[0].rpartition("/")[2], []).append(run)
    red = {}
    for workflow, runs in by_file.items():
        needed = RED_RUNS if len(runs) >= RED_RUNS else 1
        if all(r["conclusion"] != "success" for r in runs[:needed]):
            red[f"{repo.partition('/')[2]}/{workflow}"] = {
                "name": runs[0]["name"], "url": runs[0]["html_url"], "repo": repo, "needed": needed}
    return red


def _read() -> dict[str, dict]:
    """The workflows that are red: file (`repo/file` outside canopy-web) -> its name and its newest run's page."""
    red = {}
    for workflow in WORKFLOWS:
        resp = _raw_get(workflow)
        resp.raise_for_status()
        needed = _runs_needed(workflow)
        runs = resp.json()["workflow_runs"][:needed]
        if len(runs) == needed and all(r["conclusion"] != "success" for r in runs):
            red[workflow] = {"name": runs[0]["name"], "url": runs[0]["html_url"]}
    for repo in OTHER_REPOS:
        red |= _read_other(repo)
    return red


def _said(needed: int) -> str:
    return "run" if needed == 1 else f"{needed} scheduled runs"


def _red(now: datetime) -> dict[str, dict]:
    last = cache.get(READING)
    if last is not None and now - last["at"] < EVERY:
        return last["red"]
    if cache.add(ASKED, True, RETRY_AFTER.total_seconds()):
        try:
            last = {"at": now, "red": _read()}
            cache.set(READING, last, KEEP.total_seconds())
        except (requests.RequestException, ValueError, KeyError):
            logger.warning("nightly_red: could not read the scheduled runs of %s", REPO, exc_info=True)
    if last is None:
        raise Unread(REPO)
    return last["red"]


def reconcile(now) -> list[Raise]:
    from apps.products.models import Product  # noqa: PLC0415 — cycle: products -> auto_debug -> alerts

    canopy = Product.own()
    keeper = auto_debug.debugger_for(canopy.workspace_id) if canopy is not None else None
    if keeper is None or keeper.workspace_id is None:
        return []
    return [Raise(
        subject_key=f"{KIND}:{workflow}", workspace=keeper.workspace_id,
        title=f"{run['name']}: its last {_said(run.get('needed') or _runs_needed(workflow))} failed", url="",
        body="Canopy checks its own code on a schedule, and this check keeps failing. Nothing you use has stopped.",
        details=(f"{run.get('repo', REPO)}, .github/workflows/{workflow.rpartition('/')[2]}, on main. Newest run: {run['url']} "
                 "(`gh run view <id> --log-failed`). Fix the cause; it closes with the next "
                 f"{'run' if workflow in WEEKLY else 'scheduled run'} on main that passes."),
        scopes=(f"agent:{keeper.slug}", f"workspace:{keeper.workspace_id}"), fingerprint=workflow,
    ) for workflow, run in _red(now).items()]


def actions(alert, user) -> list[Action]:
    if not auto_debug.can_handle(user, alert.workspace_id):
        return []
    repo, _, workflow = alert.subject_key.partition(":")[2].rpartition("/")
    repo = f"{REPO.partition('/')[0]}/{repo}" if repo else REPO
    return [Action("open", "Open its runs", False, href=f"https://github.com/{repo}/actions/workflows/{workflow}"),
            DISMISS]


def perform(alert, user, action_id) -> None:
    """`open` is a link and `dismiss` is the framework's; nothing runs here."""
    raise ValueError(f"{KIND} has no handler for {action_id!r}")

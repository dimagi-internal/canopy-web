"""Alert source `nightly_red`: a scheduled check of canopy-web's own code keeps failing on main.

A scheduled run blocks nobody's merge, so a red one is only an issue or a line in GitHub until someone
looks. This puts one that has not passed in its last `RED_RUNS` runs (one, for a check in `WEEKLY`) in front of the agent that keeps
canopy running (the one canopy's own organisation named for failures, `auto_debug.debugger_for`), one alert per workflow, in that agent's workspace. The
alert framework starts that agent's work on it (`alert_work`). No person is told.

`WORKFLOWS` is every workflow with a `schedule:` (held by a test). Their runs are read from GitHub with no
login, as the repository is public, at most once per `EVERY`. A run that was cancelled or ran out of
time proved nothing, so it counts as red. Only a scheduled run counts, so the alert closes with the next one
that passes. For a check in `WEEKLY` a run started by hand on main counts too: a fix is shown to work the same
day, not left open for a week.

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
RED_RUNS = 3
#: A week between runs is long enough to wait: the first red one counts.
WEEKLY = frozenset({"contract-nightly.yml"})
#: GitHub allows 60 requests an hour without a login, and one reading takes one per workflow.
EVERY = timedelta(hours=3)
RETRY_AFTER = timedelta(minutes=30)
KEEP = timedelta(days=7)
TIMEOUT = 3.0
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


def _read() -> dict[str, dict]:
    """The workflows that are red: file -> its name and its newest run's page."""
    red = {}
    for workflow in WORKFLOWS:
        resp = _raw_get(workflow)
        resp.raise_for_status()
        needed = _runs_needed(workflow)
        runs = resp.json()["workflow_runs"][:needed]
        if len(runs) == needed and all(r["conclusion"] != "success" for r in runs):
            red[workflow] = {"name": runs[0]["name"], "url": runs[0]["html_url"]}
    return red


def _said(workflow: str) -> str:
    needed = _runs_needed(workflow)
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
        title=f"{run['name']}: its last {_said(workflow)} failed", url="",
        body="Canopy checks its own code on a schedule, and this check keeps failing. Nothing you use has stopped.",
        details=(f"{REPO}, .github/workflows/{workflow}, on main. Newest run: {run['url']} "
                 "(`gh run view <id> --log-failed`). Fix the cause; it closes with the next "
                 f"{'run' if workflow in WEEKLY else 'scheduled run'} on main that passes."),
        scopes=(f"agent:{keeper.slug}", f"workspace:{keeper.workspace_id}"), fingerprint=workflow,
    ) for workflow, run in _red(now).items()]


def actions(alert, user) -> list[Action]:
    if not auto_debug.can_handle(user, alert.workspace_id):
        return []
    workflow = alert.subject_key.partition(":")[2]
    return [Action("open", "Open its runs", False, href=f"https://github.com/{REPO}/actions/workflows/{workflow}"),
            DISMISS]


def perform(alert, user, action_id) -> None:
    """`open` is a link and `dismiss` is the framework's; nothing runs here."""
    raise ValueError(f"{KIND} has no handler for {action_id!r}")

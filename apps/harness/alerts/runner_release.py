"""Alert source `runner_release`: the laptop version canopy is running has no build for some kind of computer.

A release is published without a platform whose build failed or never got a machine from GitHub, so
nothing else waits for it (`.github/workflows/runner-release.yml`). Those computers then find no update and nothing to
install, and learned of it only by trying. The release retries itself; this says so when it has not worked in
`GRACE`. It puts it in front of the agent that keeps canopy running, as `nightly_red` does. No person is told.

What is out is read from the release's own manifest. Storage that does not answer says nothing about it:
`reconcile` raises, which leaves the alert as it is (`alerts.tick`).
"""
from __future__ import annotations

from datetime import UTC, datetime, timedelta

from django.conf import settings

from apps.attention.alerts import DISMISS, Action, Raise

from .. import auto_debug, runner_releases

KIND = "runner_release"
SEVERITY = "action"
HANDLER = "agent"
CONFIRM_WITHIN = None
CLOSING_ACTION_IDS = ("dismiss",)

#: From the commit: its way through the merge queue, a build of about half an hour, and one retry.
GRACE = timedelta(minutes=90)
RUNS = "https://github.com/dimagi-internal/canopy-web/actions/workflows/runner-release.yml"


def reconcile(now) -> list[Raise]:
    from apps.products.models import Product  # noqa: PLC0415 — cycle: products -> auto_debug -> alerts

    sha, committed = runner_releases.deployed_sha(), settings.RUNNER_CODE_COMMITTED_AT
    if not sha or not committed or now - datetime.fromtimestamp(committed, tz=UTC) < GRACE:
        return []
    canopy = Product.own()
    keeper = auto_debug.debugger_for(canopy.workspace_id) if canopy is not None else None
    if keeper is None or keeper.workspace_id is None:
        return []
    try:
        missing = runner_releases.missing(sha)
    except runner_releases.NotConfigured:
        return []
    if not missing:
        return []
    names = ", ".join(runner_releases.PLATFORMS[p] for p in missing)
    return [Raise(
        subject_key=KIND, workspace=keeper.workspace_id, title=f"No Canopy update to install for {names}", url="",
        body="Canopy's newest version for people's own computers is not out for these. They keep the version they have.",
        details=(f"Runner release {sha} has no {', '.join(missing)}. {RUNS}: a job that never got a machine is retried by "
                 "runner-release-retry.yml (its log says why it does not); one that ran and failed needs its cause fixed. "
                 "It closes when the release has every platform."),
        scopes=(f"agent:{keeper.slug}", f"workspace:{keeper.workspace_id}"), fingerprint=" ".join(missing),
    )]


def actions(alert, user) -> list[Action]:
    if not auto_debug.can_handle(user, alert.workspace_id):
        return []
    return [Action("open", "Open its runs", False, href=RUNS), DISMISS]


def perform(alert, user, action_id) -> None:
    """`open` is a link and `dismiss` is the framework's; nothing runs here."""
    raise ValueError(f"{KIND} has no handler for {action_id!r}")

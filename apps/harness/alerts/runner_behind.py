"""Alert source `runner_behind`: a live box has stayed behind the canopy release too long.

The runner page and the runners table show how far behind a box is, and since when
(`runner_behind.signal`). Its runner CODE behind is already the `runner_code` alert's,
two hours after a deploy. The canopy CLI is not: canopy asks a box behind the release
to refresh once (`canopy_release.refresh_owed`), and a box whose bootstrap could not
get there, or a laptop that never refreshes, stays behind with nothing raised. This
source raises it once the box has been SEEN behind (`Runner.canopy_behind_since`) for
longer than its kind's `THRESHOLDS`: a cloud box re-bootstraps daily, so a day is
already wrong; a laptop sleeps and lags, so a week.

Only a box that is heartbeating raises it (`live_status` online, degraded or paused),
for the reason `runner_code` gives: a quiet box's version is only its last report.
A laptop that goes quiet KEEPS the alert it has (open or dismissed) for `ASLEEP`: it
sleeps many times a day, and closing each time would bring the alert back at every wake,
to whoever handles it or has dismissed it.
`action`: the box still runs turns. One fix, the runner's page (its Refresh, its
`canopy.cli` check), plus Dismiss for a box someone means to leave as it is. The
fingerprint is the version the box runs, so each new release is not news; the box
moving (still behind) is. Private runners (no workspace) are skipped.
"""
from __future__ import annotations

import uuid
from datetime import timedelta

from django.db.models import Q

from apps.attention.alerts import DISMISS, Action, Raise
from apps.attention.models import Alert

from .. import runner_behind
from ..models import HEARTBEAT_ONLINE_WINDOW, Runner
from ..routing import agents_routed_to
from ..runners import can_administer_runner
from .runner_credential import runner_path

KIND = "runner_behind"
SEVERITY = "action"
HANDLER = "agent"
CONFIRM_WITHIN = timedelta(hours=2)
CLOSING_ACTION_IDS = ("open", "dismiss")

#: How long a live box may stay behind the canopy release before it is a problem, by kind.
THRESHOLDS = {Runner.CLOUD: timedelta(hours=24)}
LAPTOP_THRESHOLD = timedelta(days=7)

#: How long a laptop that stopped reporting keeps the alert it already has.
ASLEEP = timedelta(days=7)

LIVE = (Runner.ONLINE, Runner.DEGRADED, Runner.PAUSED)


def threshold(runner) -> timedelta:
    return THRESHOLDS.get(runner.kind, LAPTOP_THRESHOLD)


def age(delta: timedelta) -> str:
    days = delta.days
    if days >= 14:
        return f"{days // 7} weeks"
    if days >= 1:
        return f"{days} day{'s' if days != 1 else ''}"
    hours = max(1, int(delta.total_seconds() // 3600))
    return f"{hours} hour{'s' if hours != 1 else ''}"


def _raise(runner, behind: runner_behind.Behind, now) -> Raise:
    cli = next(p for p in behind.parts if p.name == runner_behind.CANOPY)
    far = f" ({cli.how_far()} behind)" if cli.how_far() else ""
    title = f"{runner.name} has not updated Canopy for {age(now - cli.since)}"
    body = ("It still works, but it misses recent fixes. Press Refresh on its page. If it is still behind "
            "after that, ask your agent to look into it.")
    others = [p.line() for p in behind.parts if p.name != runner_behind.CANOPY]
    details_fix = ("A Refresh on its page re-runs its bootstrap, which installs the current canopy CLI. "
                   if runner.kind == Runner.CLOUD else
                   "A Refresh on its page updates its plugins and the canopy CLI in place. ")
    details = (f"It runs canopy {cli.have}; {cli.want} has shipped{far}. "
               f"Behind since {cli.since:%d %b %H:%M} UTC. {details_fix}"
               "If it refreshed after the release and is still behind, its canopy.cli check says why."
               + (f" Also behind: {'; '.join(others)}." if others else ""))
    slugs = agents_routed_to(runner).values_list("slug", flat=True)
    return Raise(
        subject_key=f"{KIND}:{runner.pk}",
        workspace=runner.workspace_id,
        title=title,
        url=runner_path(runner),
        scopes=(f"runner:{runner.pk}", f"workspace:{runner.workspace_id}", *[f"agent:{s}" for s in slugs]),
        body=body,
        details=details,
        fingerprint=f"canopy:{cli.have}",
    )


def reconcile(now) -> list[Raise]:
    fresh = now - HEARTBEAT_ONLINE_WINDOW
    held = set(Alert.objects.filter(kind=KIND, status__in=[Alert.OPEN, Alert.DISMISSED])
               .values_list("subject_key", flat=True))
    rows = (Runner.objects.exclude(status=Runner.RETIRED)
            .filter(Q(last_heartbeat_at__gte=fresh)
                    | (Q(last_heartbeat_at__gte=now - ASLEEP) & ~Q(kind=Runner.CLOUD)),
                    workspace_id__isnull=False, canopy_behind_since__isnull=False))
    out: list[Raise] = []
    for runner in rows:
        asleep = runner.live_status not in LIVE
        if asleep and (runner.kind == Runner.CLOUD or f"{KIND}:{runner.pk}" not in held):
            continue
        if now - runner.canopy_behind_since < threshold(runner):
            continue
        behind = runner_behind.signal(runner)
        if behind is None or not any(p.name == runner_behind.CANOPY and p.since for p in behind.parts):
            continue
        out.append(_raise(runner, behind, now))
    return out


def _runner_of(alert):
    prefix, _, pk = alert.subject_key.partition(":")
    if prefix != KIND:
        return None
    try:
        pk = uuid.UUID(pk)
    except ValueError:
        return None
    return Runner.objects.filter(pk=pk).select_related("owner").first()


def default_person(alert):
    """Its owner: a laptop, or a box, only they can reach."""
    runner = _runner_of(alert)
    return runner.owner if runner is not None else None


def actions(alert, user) -> list[Action]:
    if not getattr(user, "is_authenticated", False):
        return []
    runner = _runner_of(alert)
    if runner is None or not can_administer_runner(user, runner):
        return []
    return [Action("open", "Open this computer", True, href=runner_path(runner)), DISMISS]


def perform(alert, user, action_id) -> None:
    """`open` is a link and `dismiss` is the framework's; nothing runs here."""
    raise ValueError(f"runner_behind has no handler for {action_id!r}")

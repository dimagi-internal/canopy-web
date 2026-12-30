"""How long each of a runner's health checks has been failing.

A box reports its checks on every beat (`Runner.health["checks"]`) and keeps no history,
so nothing knew a check had been red for weeks. `stamp` keeps, per check that is wrong now,
when it was first seen so, when last, and what it said (`Runner.checks_failing`); the
`runner_check` alert reads it through `lasting`.

A check MISSING from a report says nothing: a box re-runs its bootstrap at every deploy and
reports the later checks minutes after it is back, and starting the count again each time would
mean no check ever lasted a day. Only `ok` clears one (or `FORGET_AFTER` without a word of it).

A FLEET replaces its machine every day, so a count kept by the machine alone never reaches a day:
a check new on a member goes on from the count of a machine of its fleet that still said so
`HANDED_ON_WITHIN` ago (`_fleet_since`). A machine that reports `ok` starts its own next time.

A fleet machine that is NOT IN SERVICE (`counts`) counts nothing and is told about to nobody. A spare is
up only for the minutes of its first setup, when checks are still red because the setup is not over,
and each new spare would go on from the last one's count. What it held before it was switched off is
dropped as it comes into service (`fleets._set_power`): its first reports there repeat the old result.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from django.utils.dateparse import parse_datetime

#: Checks whose `warn` means the machine is stuck on something old, which nobody sees as an outage.
#: Any other `warn` is a note (an account at its cap, a check still to run).
STUCK_WHEN_AMBER = frozenset({"claude.version", "shared_env", "acp_adapter"})
FORGET_AFTER = timedelta(days=2)
#: A replaced machine is emptied and deleted within this of its last word on a check.
HANDED_ON_WITHIN = timedelta(hours=2)
_DETAIL_MAX = 400


@dataclass(frozen=True)
class Failing:
    name: str
    since: datetime
    seen: datetime
    detail: str


def counts(runner) -> bool:
    """False for a spare, one on its way into service, or a machine being deleted."""
    return runner.fleet_id is None or runner.power not in (runner.POWER_STOPPED, runner.POWER_WAKING)


def is_wrong(check: dict) -> bool:
    status = check.get("status")
    return status == "fail" or (status == "warn" and check.get("name") in STUCK_WHEN_AMBER)


def _read(held) -> dict[str, Failing]:
    out = {}
    for name, row in (held or {}).items():
        try:
            since, seen = parse_datetime(row["since"]), parse_datetime(row["seen"])
        except (KeyError, TypeError, ValueError):
            continue
        if since and seen:
            out[name] = Failing(name, since, seen, str(row.get("detail") or ""))
    return out


def _fleet_since(runner, names: set[str], now) -> dict[str, datetime]:
    """Since when machines of `runner`'s fleet (and tree) have been saying each of `names` is wrong."""
    if runner.fleet_id is None or not names:
        return {}
    out: dict[str, datetime] = {}
    others = (type(runner).objects.filter(fleet_id=runner.fleet_id, fleet_tree_id=runner.fleet_tree_id,
                                          last_heartbeat_at__gte=now - HANDED_ON_WITHIN)
              .exclude(pk=runner.pk).values_list("checks_failing", flat=True))
    for held in others:
        for name, f in _read(held).items():
            if name in names and now - f.seen <= HANDED_ON_WITHIN:
                out[name] = min(f.since, out.get(name, f.since))
    return out


def stamp(runner, now) -> list[str]:
    """Called by the heartbeat when it carries a health report. Returns the fields it changed."""
    if not counts(runner):
        return []
    held = _read(runner.checks_failing)
    kept = {n: f for n, f in held.items() if now - f.seen < FORGET_AFTER}
    checks = (runner.health or {}).get("checks") or []
    inherited = _fleet_since(runner, {str(c.get("name") or "") for c in checks if is_wrong(c)} - set(kept), now)
    for check in checks:
        name = str(check.get("name") or "")
        if is_wrong(check):
            since = kept[name].since if name in kept else inherited.get(name, now)
            kept[name] = Failing(name, since, now, str(check.get("detail") or "")[:_DETAIL_MAX])
        elif check.get("status") == "ok":
            kept.pop(name, None)
    new = {n: {"since": f.since.isoformat(), "seen": f.seen.isoformat(), "detail": f.detail}
           for n, f in kept.items()}
    if new == (runner.checks_failing or {}):
        return []
    runner.checks_failing = new
    return ["checks_failing"]


def lasting(runner, now, at_least: timedelta, *, seen_within: timedelta) -> list[Failing]:
    """The checks that have been wrong for `at_least` and were still wrong `seen_within` ago."""
    if not counts(runner):
        return []
    return sorted((f for f in _read(runner.checks_failing).values()
                   if now - f.since >= at_least and now - f.seen <= seen_within), key=lambda f: f.name)

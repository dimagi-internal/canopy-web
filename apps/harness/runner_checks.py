"""How long each of a runner's health checks has been failing.

A box reports its checks on every beat (`Runner.health["checks"]`) and keeps no history,
so nothing knew a check had been red for weeks. `stamp` keeps, per check that is wrong now,
when it was first seen so, when last, and what it said (`Runner.checks_failing`); the
`runner_check` alert reads it through `lasting`.

A check MISSING from a report says nothing: a box re-runs its bootstrap at every deploy and
reports the later checks minutes after it is back, and starting the count again each time would
mean no check ever lasted a day. Only `ok` clears one (or `FORGET_AFTER` without a word of it).
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

from django.utils.dateparse import parse_datetime

#: Checks whose `warn` means the machine is stuck on something old, which nobody sees as an outage.
#: Any other `warn` is a note (an account at its cap, a check still to run).
STUCK_WHEN_AMBER = frozenset({"claude.version", "shared_env", "acp_adapter"})
FORGET_AFTER = timedelta(days=2)
_DETAIL_MAX = 400


@dataclass(frozen=True)
class Failing:
    name: str
    since: datetime
    seen: datetime
    detail: str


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


def stamp(runner, now) -> list[str]:
    """Called by the heartbeat when it carries a health report. Returns the fields it changed."""
    held = _read(runner.checks_failing)
    kept = {n: f for n, f in held.items() if now - f.seen < FORGET_AFTER}
    for check in (runner.health or {}).get("checks") or []:
        name = str(check.get("name") or "")
        if is_wrong(check):
            since = kept[name].since if name in kept else now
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
    return sorted((f for f in _read(runner.checks_failing).values()
                   if now - f.since >= at_least and now - f.seen <= seen_within), key=lambda f: f.name)

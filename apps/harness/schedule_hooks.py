"""What a schedule may be besides "enqueue a turn for its agent", without naming it.

A project check-in's schedule (`apps/huddles`) makes a run and announces it instead of
enqueuing a turn; so does a learning target's (`apps/brain`, a brain run). The harness owns
schedules and firing; the app that owns the thing a schedule fires registers one announcer
from `AppConfig.ready()` and the harness asks each. A schedule is owned by at most one; with
none owning it a schedule enqueues a turn.

An announcer has three methods:
  `owns(schedule)` -> bool          this schedule is not an ordinary agent turn;
  `announce(schedule, slot, manual=False)` -> (run, created)   make/announce its run (run may be None);
  `run_for(schedule, slot)` -> run | None   the run that slot made, if any.

An app may also know that a slot of an ordinary schedule has nothing to do (a coaching pass with
nobody enrolled) before an agent turn is spent finding out: it registers a check
(`register_idle_check`), `check(schedule) -> why` in words, "" when the turn is needed.
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)
_announcers: list = []
_idle_checks: dict = {}


def register_idle_check(name: str, check) -> None:
    """Ask `check(schedule)` before each slot fires; the same name again replaces it."""
    _idle_checks[name] = check


def nothing_to_do(schedule) -> str:
    """Why this slot needs no turn, or "". A check that fails counts as "": the turn then finds out."""
    for name, check in _idle_checks.items():
        try:
            why = check(schedule)
        except Exception:  # noqa: BLE001 — a broken check never stops a schedule
            logger.exception("idle check %s failed for schedule %s", name, schedule.pk)
            continue
        if why:
            return why
    return ""


def register(announcer) -> None:
    """Add an announcer; registering one of the same type again replaces it (a reload stays one)."""
    _announcers[:] = [a for a in _announcers if type(a) is not type(announcer)] + [announcer]


def _owner(schedule):
    if not schedule.pk:
        return None
    return next((a for a in _announcers if a.owns(schedule)), None)


def owns(schedule) -> bool:
    return _owner(schedule) is not None


def announce(schedule, slot, *, manual: bool = False):
    return _owner(schedule).announce(schedule, slot, manual=manual)


def announced_run(schedule, slot):
    """The run `slot` of `schedule` made, or None (also None when no announcer owns it)."""
    owner = _owner(schedule)
    return owner.run_for(schedule, slot) if owner is not None else None

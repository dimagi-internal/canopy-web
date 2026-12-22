"""Which way a measure is heading, and the agents behind it: decided once here, so the Pulse page, a dynamic view, an
agent and an email all say the same word about the same numbers.

A trend is never one week against another: it is the average of the newest whole weeks (up to `SPAN`) against as many
before them, and the week still growing never counts. It is `steady` unless the move clears its unit's floor and, for
anything but a share, a tenth of where it was.
"""
from __future__ import annotations

from . import areas
from .measures import COUNT, DAYS, NEUTRAL, NUMBER, PERCENT, RATIO, UP, Lens, Measure
from .weeks import Week

RISING, FALLING, STEADY = "rising", "falling", "steady"
GOOD, BAD, NO_TONE = "good", "bad", ""
#: Whole weeks averaged on each side, at most.
SPAN = 3
#: The smallest move worth naming, by unit: below it a change is noise.
FLOOR = {COUNT: 2, PERCENT: 1, DAYS: 2, RATIO: 0.5, NUMBER: 0.01}
#: The smallest move worth naming, as a share of where it was (a percent moves by points, so it is exempt).
MIN_RELATIVE = 0.1
#: Agents named behind a measure, at most.
DRIVERS = 3

#: The measures an agent's own numbers add up to, and which of its numbers (`areas.Area`) each is.
DRIVEN_BY = {"failed_pct": "failed", "runs_failed": "failed", "runs": "work",
             "people_active": "people", "people_regular": "people"}


def _mean(values: list[float], digits: int) -> float:
    return round(sum(values) / len(values), digits)


def of(values: list[float | int | None], partial: list[bool], *, unit: str, better: str) -> dict | None:
    """{verdict, tone, recent, before, span} of a weekly series (oldest first), or None with fewer than two whole weeks
    that have a value."""
    whole = [v for v, p in zip(values, partial, strict=True) if v is not None and not p]
    span = min(SPAN, len(whole) // 2)
    if span < 1:
        return None
    digits = 3 if unit == NUMBER else 1
    recent, before = _mean(whole[-span:], digits), _mean(whole[-2 * span:-span], digits)
    delta = round(recent - before, digits)
    relative = abs(delta) / abs(before) if before else float(delta != 0)
    if abs(delta) < FLOOR[unit] or (unit != PERCENT and relative < MIN_RELATIVE):
        return {"verdict": STEADY, "tone": NO_TONE, "recent": recent, "before": before, "span": span}
    tone = NO_TONE if better == NEUTRAL else GOOD if (delta > 0) == (better == UP) else BAD
    return {"verdict": RISING if delta > 0 else FALLING, "tone": tone, "recent": recent, "before": before,
            "span": span}


def lead(lens: Lens, measures: list[dict]) -> str:
    """The key of the measure `lens` opens with: its first headline that has a trend to tell, else its first measure
    with a better way that does, else its first headline."""
    told = [m for m in measures if m["trend"] is not None and m["better"]]
    heads = [m for m in measures if m["headline"]]
    return next(iter([m for m in told if m["headline"]] or told or heads or measures))["key"]


def whole_spans(weeks: list[Week]) -> tuple[list[str], list[str]]:
    """(the newest whole weeks, as many before them) as week keys: the two sides a trend compares."""
    keys = [w.key for w in weeks if not w.partial]
    span = min(SPAN, len(keys) // 2)
    return (keys[-span:], keys[-2 * span:-span]) if span else ([], [])


def agents_behind(measure: Measure, counted: dict[tuple[str, str], areas.Area], weeks: list[Week],
                  names: dict[str, tuple[str, str]]) -> list[dict]:
    """The agents most of `measure` came from lately, heaviest first: each one's average a week over the newest whole
    weeks and over as many before them. Empty for a measure no agent's own numbers add up to (`DRIVEN_BY`)."""
    number = DRIVEN_BY.get(measure.key)
    recent, before = whole_spans(weeks)
    if number is None or not recent:
        return []

    def per_week(a: areas.Area, keys: list[str]) -> float:
        by_week = getattr(a, number)
        return round(sum(len(by_week[k]) if number == "people" else by_week[k] for k in keys) / len(keys), 1)

    rows = [(per_week(a, recent), a) for (kind, _), a in counted.items() if kind == areas.AGENT]
    rows = sorted((r for r in rows if r[0] > 0), key=lambda r: (-r[0], r[1].key))[:DRIVERS]
    return [{"agent": a.key, "name": names.get(a.key, (a.key, ""))[0], "href": names.get(a.key, ("", ""))[1],
             "recent": value, "before": per_week(a, before)} for value, a in rows]

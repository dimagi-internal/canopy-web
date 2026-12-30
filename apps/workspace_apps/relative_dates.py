"""Dates in an app's made-up data that count from today, so a test copy never looks old.

A text that is, whole, `$today`, `$today+14` or `$today-3` (days) stands for that date, and with a time after it
(`$today+1T09:00:00Z`) for that moment. It works in a manifest's `fixtures`, `samples` and `scenarios`, at any depth, and
only there: the manifest keeps the words, and a reader of it (a maintainer, a digest) sees them.

**Today is the day the test copy was made** (UTC, as an action's `$today`), for its records and its answers alike:
`services.seed` writes the records then, and what is answered later (`samples`, the page's encrypted records) counts
from the same day (`day_of`), so the two never disagree. A new draft or practice starts from its own day.
"""
from __future__ import annotations

import datetime as dt
import re

from django.utils import timezone

_TOKEN = re.compile(r"\$today(?:([+-][0-9]{1,4}))?(T\S+)?")
SAID = "$today, $today+14 or $today-3 (at most 9999 days), or with a time after it: $today+1T09:00:00Z"


def _read(value: str, day: dt.date) -> str | None:
    m = _TOKEN.fullmatch(value)
    if m is None:
        return None
    text = (day + dt.timedelta(days=int(m[1] or 0))).isoformat() + (m[2] or "")
    if m[2]:
        try:
            dt.datetime.fromisoformat(text)
        except ValueError:
            return None
    return text


def check(where: str, value, *, date_only: bool = False) -> None:
    """ValueError for a text that starts as a relative date and is not one, naming where it is."""
    if isinstance(value, dict):
        for k, v in value.items():
            check(f"{where}.{k}", v)
    elif isinstance(value, list):
        for i, v in enumerate(value):
            check(f"{where}[{i}]", v)
    elif isinstance(value, str) and value.startswith("$today"):
        text = _read(value, dt.date(2026, 1, 1))
        if text is None:
            raise ValueError(f"{where}: '{value[:60]}' is not a date counted from today: write {SAID}")
        if date_only and "T" in text:
            raise ValueError(f"{where}: is a date, so it takes no time: write $today, $today+14 or $today-3")


def resolve(value, day: dt.date):
    """A copy of `value` with every relative date in it written out, counted from `day`."""
    if isinstance(value, dict):
        return {k: resolve(v, day) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve(v, day) for v in value]
    if isinstance(value, str) and value.startswith("$today"):
        return _read(value, day) or value
    return value


def day_of(copy) -> dt.date:
    """The day a test copy (an `AppVersion` draft or an `AppPractice`) counts from: the day it was made."""
    return timezone.localdate(copy.created_at)

"""Log a line that would repeat, at most once per period.

A fault on a path that runs every few seconds (a runner's heartbeat) is worth one line
an hour, not one a beat. Per process, so a fault still shows once from each server.
"""
from __future__ import annotations

import time

#: More distinct keys than this and the memory starts again: a line too many, never a leak.
_MAX_KEYS = 1000
_last: dict[str, float] = {}


def due(key: str, seconds: float = 3600) -> bool:
    """Whether `key` has not been logged in the last `seconds`; counts as logging it."""
    now = time.monotonic()
    last = _last.get(key)
    if last is not None and now - last < seconds:
        return False
    if len(_last) >= _MAX_KEYS:
        _last.clear()
    _last[key] = now
    return True

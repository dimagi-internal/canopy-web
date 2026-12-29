"""How long a test may let something take: tight on a quiet machine, five times that on a busy one.

A test that pins a speed is there to catch time that runs away (a pattern that rescans, a wait nobody ends), which goes
past any limit. A CI runner or a machine with other work on it is only a few times slower, in processor time
too, and that is no reason to hold up somebody else's change.
"""
import os

BUSY = 5


def slack(environ=os.environ, load=None) -> int:
    if environ.get("CI"):
        return BUSY
    load = load or getattr(os, "getloadavg", lambda: (0.0,))
    return BUSY if load()[0] > (os.cpu_count() or 1) / 2 else 1


def limit(seconds: float) -> float:
    """`seconds` is several times what it takes on a quiet machine."""
    return seconds * slack()

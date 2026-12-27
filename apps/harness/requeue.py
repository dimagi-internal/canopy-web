"""What a turn loses when it goes back in the queue, as itself.

Every UPDATE that queues a turn again writes `back_in_queue(...)`, so none leaves a claim, a lease or a
CLI behind for the next runner. What else it changes (the attempt count, its session, its note) is the
caller's reason, and so is the WHERE that proves the run it is about is still the turn's.
"""
from __future__ import annotations

from .models import Turn


def back_in_queue(**also) -> dict:
    """The fields of a turn no runner holds. `cli`: picked again at the next claim (`clis.allowed`)."""
    return {"status": Turn.QUEUED, "claimed_by": None, "claimed_at": None, "lease_expires_at": None,
            "started_at": None, "cli": "", **also}

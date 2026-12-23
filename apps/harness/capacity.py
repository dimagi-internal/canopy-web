"""Is a runner full: up and signed in, but taking no more work until something on it ends?

A cloud box decides that for itself (`cloud_runner.py::claim_gate`) and says so once a
minute (`MachineSample.not_claiming`). The heartbeat's `claim` check says it too, but a
box under load can leave that report unsent for many minutes, so it is not read here.
Turns are counted from canopy's own rows, which are current to the second.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from django.utils import timezone

from .models import MachineSample, Runner, Turn
from .routing_orders import EXECUTING

#: An older sample says nothing about now (a box sends one a minute).
FRESH = dt.timedelta(minutes=3)

TURNS, MEMORY, DISK = "turns", "memory", "disk"


@dataclass(frozen=True)
class Full:
    #: What it ran out of: `turns` (its cap), `memory` or `disk`.
    by: str
    #: Its cap on turns at once, when that is what it reached.
    cap: int | None = None


def full(runner: Runner, now: dt.datetime | None = None) -> Full | None:
    """What stops this runner taking a turn now, or None when nothing is known to.
    Always None for a person's own computer, which reports no samples."""
    if runner.kind != Runner.CLOUD:
        return None
    now = now or timezone.now()
    last = (MachineSample.objects.filter(runner=runner, at__gte=now - FRESH)
            .order_by("-at").values("turn_cap", "not_claiming").first())
    if last is None:
        return None
    if last["not_claiming"] in (MEMORY, DISK):
        return Full(last["not_claiming"])
    cap = last["turn_cap"]
    # A turn that rode into another runs no process of its own.
    if cap and Turn.objects.filter(claimed_by=runner, status__in=EXECUTING,
                                   rides_turn__isnull=True).count() >= cap:
        return Full(TURNS, cap)
    return None


def has_room(runner: Runner, now: dt.datetime | None = None) -> bool:
    """This box SAYS it is taking work, and is under its cap. Not the opposite of `full`:
    a box that has said nothing lately is neither."""
    now = now or timezone.now()
    last = (MachineSample.objects.filter(runner=runner, at__gte=now - FRESH)
            .order_by("-at").values_list("not_claiming", flat=True).first())
    return last == "" and full(runner, now) is None


def all_full(runners) -> Full | None:
    """The first runner's reason when EVERY one of these is full, else None: while one
    has room, nobody is waiting on the others."""
    first = None
    for r in runners:
        why = full(r)
        if why is None:
            return None
        first = first or why
    return first

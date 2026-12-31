"""Is a runner full: up and signed in, but taking no more work until something on it ends?

A cloud box decides that for itself (`cloud_runner.py::claim_gate`) and says so once a
minute (`MachineSample.not_claiming`). The heartbeat's `claim` check says it too, but a
box under load can leave that report unsent for many minutes, so it is not read here.
Turns are counted from canopy's own rows, which are current to the second.

`Room` is the finer question: which of several machines should take the next piece of work,
and is there a machine that could take a heavy one? It is MEASURED (free memory, and how long
work waited for a processor), never a number of turns: most turns hold about half a GiB, one
in twenty peaks near 4 GiB and the largest near 15, so no count of turns says how loaded a
machine is. The claim, placement, moves and the scaler all read this one answer.
"""
from __future__ import annotations

import datetime as dt
import math
from dataclasses import dataclass

from django.db.models import F, Q
from django.utils import timezone

from .models import MachineSample, Runner, Turn
from .routing_orders import EXECUTING

#: An older sample says nothing about now (a box sends one a minute).
FRESH = dt.timedelta(minutes=3)

TURNS, MEMORY, DISK = "turns", "memory", "disk"
#: What else a machine can be short of (`Room.short_of`).
PROCESSOR = "processor"
#: Memory, if the turns just claimed turn out to hold what one is taken to (`NEW_TURN_MB`).
EXPECTED = "memory, by what the turns just claimed may use"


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


# -- room, measured -------------------------------------------------------------
#: A machine has room while this much memory is free: the 2 GiB a box keeps back before it
#: refuses a turn (`cloud_runner.claim_gate`), and one heavy turn's peak (the 95th percentile
#: is about 4 GiB).
ROOM_MB = 6 * 1024
#: ... and while work on it waited for a processor less than this share of the last minute.
BUSY_CPU_WAIT_PCT = 50.0
#: Badly short of processors: work already there runs slowly or times out, so a new turn is held
#: for a moment while another machine can have it (`routing_orders._spared`).
STARVED_CPU_WAIT_PCT = 80.0
#: What a turn claimed since the box's last sample is taken to hold, as that sample cannot
#: show it (the 95th percentile of a turn's average). So a burst inside one minute spreads.
NEW_TURN_MB = 1024
#: A fleet machine with less of its disk free than this takes no new work while another machine can ...
LOW_DISK = 0.10
#: ... until this much is free again. Between the two it is as it last was, so it does not go back and forth.
DISK_BACK = 0.15
#: How far back "as it last was" looks: a fleet machine lives about a day.
DISK_LOOK_BACK = dt.timedelta(days=1)
#: What a page says of such a machine: others take its new work, or none can and it still does.
HELD, ONLY = "held", "only"
#: Processors assumed for a box that has not said.
CPUS = 4


@dataclass(frozen=True)
class Room:
    """One machine now, whichever of its runners is asked. `known` False: it said nothing
    lately, so nothing below is a measurement."""

    known: bool = False
    full: bool = False
    #: It says it is asking for work.
    claiming: bool = False
    #: A fleet machine whose disk is nearly full (`LOW_DISK`). It still takes work no other can.
    low_disk: bool = False
    free_mb: int | None = None
    #: Of what `free_mb` leaves out, what no sample has shown: `NEW_TURN_MB` for each turn
    #: claimed since the last one.
    expected_mb: int = 0
    cpu_wait_pct: float | None = None
    #: Turns executing on the machine, every runner's.
    turns: int = 0
    turns_mb: int = 0
    cpus: int = CPUS

    @property
    def has_memory(self) -> bool:
        """It is taking work and could hold a heavy turn, however busy its processors are."""
        return self.known and not self.full and (self.free_mb is None or self.free_mb >= ROOM_MB)

    @property
    def measured_short(self) -> bool:
        """It has no memory for a heavy turn, and its own numbers say so: not only the guess at
        what the turns it has just claimed will hold."""
        return not self.has_memory and (
            self.full or self.free_mb is None or self.free_mb + self.expected_mb < ROOM_MB)

    @property
    def has(self) -> bool:
        """It could take a heavy turn now."""
        return self.has_memory and (self.cpu_wait_pct or 0) < BUSY_CPU_WAIT_PCT

    @property
    def taking_work(self) -> bool:
        """It says it takes work now, and its disk is not nearly full: a machine on that short of
        disk leaves its new work to this one."""
        return self.known and self.claiming and not self.full and not self.low_disk

    @property
    def starved(self) -> bool:
        """Its own numbers say work there waits badly for a processor. Never a guess: a machine
        that said nothing lately is not."""
        return self.known and (self.cpu_wait_pct or 0) >= STARVED_CPU_WAIT_PCT

    def short_of(self, other: Room) -> str:
        """What it would lack for a heavy turn with everything `other` runs now on it too
        (DISK, MEMORY or PROCESSOR), "" when nothing. Never a number of turns: most of a turn is
        waiting (for a model, a build, a deploy), and what it does hold is measured."""
        if self.low_disk:
            return DISK
        if not self.has_memory or (self.free_mb is not None and self.free_mb - other.turns_mb < ROOM_MB):
            return MEMORY
        busy = (self.cpu_wait_pct or 0) + (other.cpu_wait_pct or 0)
        return PROCESSOR if busy >= BUSY_CPU_WAIT_PCT else ""

    def could_absorb(self, other: Room) -> bool:
        """It would still have room with everything `other` runs now on it too."""
        return not self.short_of(other)

    def order(self, name: str) -> tuple:
        """Sorts machines, the one to take the next work first: not full, then not nearly out of
        disk, then with room, then
        one turn per processor before any gets a second, then by name. By name rather than the
        emptiest, so light work gathers on one machine and the others can be removed."""
        return (self.full, self.low_disk, self.known and not self.has, math.floor(self.turns / max(1, self.cpus)), name)

    def said(self) -> dict:
        """As a record (a claim's event, the fleet's minutes) keeps it."""
        return {"known": self.known, "full": self.full, "room": self.has, "free_mb": self.free_mb,
                "cpu_wait_pct": self.cpu_wait_pct, "turns": self.turns}


def _machine(r: Runner):
    return r.instance_id or r.pk


def _low_disks(shares: dict, machine_of: dict, now: dt.datetime) -> set:
    """Which machines' disks are nearly full. `shares`: {machine: the free share it last said}."""
    low = {m for m, share in shares.items() if share < LOW_DISK}
    for m, share in shares.items():
        if LOW_DISK <= share < DISK_BACK:
            # As its last sample outside the two levels said.
            last = (MachineSample.objects.filter(runner__in=[pk for pk, of in machine_of.items() if of == m],
                                                 at__gte=now - DISK_LOOK_BACK, disk_total_mb__gt=0)
                    .annotate(share=F("disk_free_mb") * 1.0 / F("disk_total_mb"))
                    .filter(Q(share__lt=LOW_DISK) | Q(share__gte=DISK_BACK))
                    .order_by("-at").values_list("share", flat=True).first())
            if last is not None and last < LOW_DISK:
                low.add(m)
    return low


def unless_low(runners: list, room: dict) -> list:
    """`runners` without those nearly out of disk, while one of the others is not full; else all."""
    others = [r for r in runners if not room[r.pk].low_disk]
    return others if any(not room[r.pk].full for r in others) else runners


def low_disk_said(runners, room: dict) -> str:
    """What to say of one machine (`runners`: its own) whose disk is nearly full: HELD when a
    machine of its fleet can take the new work of each of its runners, else ONLY; "" when it is not."""
    from .routing_orders import _comes_first, _peers  # noqa: PLC0415 — as EXECUTING: it reads this module

    low = [r for r in runners if room[r.pk].low_disk and r.status != Runner.RETIRED]
    if not low:
        return ""
    fleet = list(Runner.objects.filter(fleet_id__in={r.fleet_id for r in low}).exclude(status=Runner.RETIRED)
                 .select_related("fleet", "leave"))
    found = rooms(fleet)
    return HELD if all(any(_peers(o, r) and _comes_first(o) and found[o.pk].taking_work for o in fleet)
                       for r in low) else ONLY


def rooms(runners, now: dt.datetime | None = None) -> dict:
    """{runner pk: Room} in three queries, however many (one more for a machine
    whose disk is between the two levels). The runners of one machine get the
    same machine's numbers; whether each is FULL is its own."""
    now = now or timezone.now()
    cloud = [r for r in runners if r.kind == Runner.CLOUD]
    out = {r.pk: Room() for r in runners}
    if not cloud:
        return out
    ids = [r.instance_id for r in cloud if r.instance_id]
    # Every runner of these machines: another organisation's turns fill the same memory.
    machine_of = {r.pk: _machine(r) for r in cloud}
    if ids:
        machine_of |= {pk: iid for pk, iid in Runner.objects.filter(instance_id__in=ids)
                       .exclude(status=Runner.RETIRED).values_list("pk", "instance_id")}
    newest: dict = {}
    disk: dict = {}
    for s in (MachineSample.objects.filter(runner__in=machine_of, at__gte=now - FRESH).order_by("at").values(
            "runner_id", "at", "mem_available_mb", "cpu_wait_pct", "cpus", "turn_cap", "not_claiming", "turns_mb",
            "disk_free_mb", "disk_total_mb")):
        newest[s["runner_id"]] = s
        if s["disk_total_mb"] and s["disk_free_mb"] is not None:
            disk[machine_of[s["runner_id"]]] = s["disk_free_mb"] / s["disk_total_mb"]
    members = {machine_of[r.pk] for r in cloud if r.fleet_id is not None}
    low = _low_disks({m: disk[m] for m in members if m in disk}, machine_of, now)
    running: dict = {}
    for by, at in Turn.objects.filter(claimed_by__in=machine_of, status__in=EXECUTING,
                                      rides_turn__isnull=True).values_list("claimed_by_id", "claimed_at"):
        running.setdefault(by, []).append(at)
    for r in cloud:
        mine = newest.get(r.pk)
        same = [pk for pk, m in machine_of.items() if m == machine_of[r.pk]]
        turns = [at for pk in same for at in running.get(pk, ())]
        if mine is None:
            out[r.pk] = Room(turns=len(turns), low_disk=machine_of[r.pk] in low)
            continue
        since = sum(at is not None and at > mine["at"] for at in turns)
        free = mine["mem_available_mb"]
        cap = mine["turn_cap"]
        out[r.pk] = Room(
            known=True, claiming=mine["not_claiming"] == "", low_disk=machine_of[r.pk] in low,
            full=mine["not_claiming"] in (MEMORY, DISK) or bool(cap and len(running.get(r.pk, ())) >= cap),
            free_mb=None if free is None else max(0, free - since * NEW_TURN_MB),
            expected_mb=0 if free is None else min(free, since * NEW_TURN_MB),
            cpu_wait_pct=mine["cpu_wait_pct"], turns=len(turns),
            turns_mb=sum(newest[pk]["turns_mb"] or 0 for pk in same if pk in newest) + since * NEW_TURN_MB,
            cpus=mine["cpus"] or CPUS)
    return out


class _Shared:
    """The rooms of the runners loaded together, read once, when the first is asked for."""

    def __init__(self, runners):
        self.runners, self.found = runners, None

    def of(self, runner: Runner) -> Room:
        if self.found is None:
            self.found = rooms(self.runners)
        return self.found[runner.pk]


def prime(runners) -> None:
    """Let `room_of` answer for all of `runners` with one read, made only if it is asked."""
    runners = list({r.pk: r for r in runners}.values()) if runners else []
    shared = _Shared(runners)
    for r in runners:
        r._shared_room = shared


def room_of(runner: Runner) -> Room:
    shared = getattr(runner, "_shared_room", None)
    if shared is None:
        shared = runner._shared_room = _Shared([runner])
    return shared.of(runner)

"""What each fleet's scaler saw and decided, minute by minute (`RunnerFleetMinute`), and the
report over it: were there enough machines, too many, and are they the right size?

The boxes' own minutes (`MachineSample`) say how loaded each machine was. These say what the
FLEET did about it: how many machines had room for a heavy turn, who waited and for how long,
and why the number of machines changed or did not. Kept `KEEP_DAYS`, longer than the samples,
so a change of size can be judged against the months before it.
"""
from __future__ import annotations

import bisect
import datetime as dt
import math
from collections import Counter

from django.db.models import Exists, F, Max, OuterRef, Q, Sum
from django.utils import timezone

from . import capacity, turn_access
from .models import MachineSample, Runner, RunnerFleet, RunnerFleetMinute, RunnerFleetReplacement, Turn

KEEP_DAYS = 180
#: One row a minute, whatever the tick's own pace; a tick that did something always has one.
EVERY = dt.timedelta(seconds=55)
#: A gap longer than this in the record is not "nothing happened": nobody was looking.
GAP = dt.timedelta(minutes=3)


def prune(now: dt.datetime | None = None) -> int:
    now = now or timezone.now()
    return RunnerFleetMinute.objects.filter(at__lt=now - dt.timedelta(days=KEEP_DAYS)).delete()[0]


def note(fleet: RunnerFleet, now: dt.datetime, *, view, desired: int, want: int, coming: int,
         starving: set, stuck: set, short: str, no_room: bool, did: list[str]) -> RunnerFleetMinute | None:
    """Write this tick down, when a minute has passed or it changed something."""
    from . import fleet_replacements  # noqa: PLC0415 — fleet_replacements reads this module

    last = fleet.minutes.order_by("-at").values_list("at", flat=True).first()
    if not did and last is not None and now - last < EVERY:
        return None
    machines = view.in_service
    rooms = {i: view.rooms[i] for i in machines if i in view.rooms}
    row = fleet.replacements.filter(status__in=fleet_replacements.Row.ACTIVE, set_aside=False).first()
    leaving = fleet_replacements.emptying(fleet)
    idle = row is not None and row.reason in (fleet_replacements.Row.IDLE, fleet_replacements.Row.UNJOINED)
    spare = fleet_replacements.spare(view) if not view.starving and row is None else ""
    unready = fleet_replacements.kept_by(view) if row is None and not spare and want <= desired else ""
    if want > desired:
        decision = RunnerFleetMinute.GROW
        why = (f"{len(starving)} turn(s) waited with no machine to take them" if starving else
               f"no machine had room for a heavy turn ({short})")
    elif row is not None:
        decision = RunnerFleetMinute.SHRINK if idle else RunnerFleetMinute.REPLACE
        why = row.problem or row.note
    else:
        decision = RunnerFleetMinute.HOLD
        if starving or no_room:
            why = (f"more is needed, but all {fleet.max_members} machines the fleet may run are asked for"
                   if desired >= fleet.max_members else "more is needed, and it is on its way")
        elif short:
            why = (f"no machine has room ({short}), for a moment so far" if short == capacity.EXPECTED else
                   "every machine's processors are busy, for a moment so far")
        elif spare:
            why = f"could do without {spare}: it goes if that lasts"
        elif unready:
            why = f"a machine it does not need stays, because no other is ready to take over: {unready}"
        elif len(machines) <= fleet.min_members:
            why = "the fewest machines the fleet may run"
        else:
            why = f"every machine is needed: {fleet_replacements.why_none_spare(view)}"
    waiting = set().union(*(view.facts[r.pk].starving for rs in view.machines.values() for r in rs)) | stuck
    oldest = (Turn.objects.filter(pk__in=waiting).order_by("created_at").values_list("created_at", flat=True).first()
              if waiting else None)
    return RunnerFleetMinute.objects.create(
        fleet=fleet, at=now, decision=decision, why=why[:300], did=did[:20],
        desired=max(want, desired), in_service=len(machines), coming=coming,
        unready=unready[:300],
        with_room=sum(r.has for r in rooms.values()), spare=bool(spare),
        turns=sum(r.turns for r in rooms.values()),
        queued=max((view.facts[r.pk].queued for rs in view.machines.values() for r in rs), default=0),
        starving=len(starving), stuck=len(stuck),
        oldest_wait_s=max(0, int((now - oldest).total_seconds())) if oldest else 0,
        machines=[{"machine": i, **rooms[i].said(), "emptying": i in leaving} for i in sorted(rooms)])


def grew_since(fleet: RunnerFleet, at: dt.datetime) -> bool:
    return fleet.minutes.filter(at__gte=at, decision=RunnerFleetMinute.GROW).exists()


def spare_throughout(fleet: RunnerFleet, now: dt.datetime, span: dt.timedelta) -> bool:
    """Could the fleet have done without a machine in every minute of the last `span`? False
    when the record does not reach back that far, or has a hole."""
    return _throughout(fleet, now, span, "spare", bool)


def unready_since(fleet: RunnerFleet, now: dt.datetime, span: dt.timedelta) -> tuple[dt.datetime, str] | None:
    """(since when, why) a machine has been kept only because an organisation is not ready on any other, once that has
    lasted `span` without a break; None before that. `why` is the last minute's."""
    if not _throughout(fleet, now, span, "unready", bool):
        return None
    before = fleet.minutes.filter(at__lte=now, unready="").order_by("-at").values_list("at", flat=True).first()
    kept = fleet.minutes.filter(at__lte=now).exclude(unready="")
    kept = (kept.filter(at__gt=before) if before is not None else kept).order_by("at")
    return kept.first().at, kept.last().unready


def busy_throughout(fleet: RunnerFleet, now: dt.datetime, span: dt.timedelta) -> bool:
    """Had every machine taking work no room in every minute of the last `span`? As
    `spare_throughout`, a hole in the record is a no."""
    def no_room(machines: list) -> bool:
        taking = [m for m in machines if not m.get("emptying")]
        return bool(taking) and all(m["known"] and not m["room"] for m in taking)

    return _throughout(fleet, now, span, "machines", no_room)


def _throughout(fleet: RunnerFleet, now: dt.datetime, span: dt.timedelta, column: str, holds) -> bool:
    rows = list(fleet.minutes.filter(at__gte=now - span - GAP, at__lte=now).order_by("at").values_list("at", column))
    since = None
    before = None
    for at, value in rows:
        true = holds(value)
        if not true or (before is not None and at - before > GAP):
            since = None
        if true and since is None:
            since = at
        before = at
    return since is not None and now - before <= GAP and now - since >= span


# -- the report -------------------------------------------------------------------
#: (name, processors, memory in MB as the machine reports it): what the work is replayed on.
SHAPES = (("4 processors, 16 GB", 4, 15_700), ("8 processors, 16 GB", 8, 15_400),
          ("8 processors, 32 GB", 8, 31_400), ("16 processors, 64 GB", 16, 63_000))
#: The most of a machine's processors the replay fills: past this, work waits for one.
FILL = 0.7


def _at(values: list, share: float):
    """The value `share` of the way through `values`, None for none."""
    return sorted(values)[min(len(values) - 1, int(share * len(values)))] if values else None


def _spread(values: list) -> dict:
    return {"median": _at(values, .5), "p90": _at(values, .9), "p99": _at(values, .99), "most": _at(values, 1)}


def _replay(minutes: list[tuple[float, float]], cpus: int, mem_mb: int, base_mb: float) -> dict:
    """How many machines of one shape each recorded minute's work needs, keeping `ROOM_MB`
    free on each and `FILL` of its processors at most. An estimate: it packs work freely,
    and a machine that was already out of processor hides how much more it wanted."""
    fits = max(1.0, mem_mb - base_mb - capacity.ROOM_MB)
    by_mem = [max(1, math.ceil(m / fits)) for m, _ in minutes]
    by_cpu = [max(1, math.ceil(c / (cpus * FILL))) for _, c in minutes]
    need = [max(a, b) for a, b in zip(by_mem, by_cpu)]
    n = len(need)
    return {"machines": _spread(need), "average": round(sum(need) / n, 2),
            "processor_hours": round(sum(need) * cpus / 60, 1),
            "limited_by_processor": round(sum(c > m for m, c in zip(by_mem, by_cpu)) / n, 3),
            "limited_by_memory": round(sum(m > c for m, c in zip(by_mem, by_cpu)) / n, 3)}


#: A run that started later than this after it was sent is a late start.
LATE = dt.timedelta(seconds=60)
#: How many of the longest waits are named.
LONGEST = 5
#: A machine whose disk is this full clears old files (`cloud_runner.DISK_WARN_PCT`).
DISK_FULL = 0.8


def _longest(late: list[tuple], reader) -> list[dict]:
    """The longest waits of `late`, (seconds, why, turn id) each, naming the run and what canopy last said it waited
    for. To a `reader` who may not read that run's log, only that there is one."""
    top = sorted(late, key=lambda w: w[0], reverse=True)[:LONGEST]
    turns = Turn.objects.select_related("agent", "chat_session", "claimed_by").in_bulk([pk for *_, pk in top])
    out, memo = [], {}
    for waited, why, pk in top:
        turn = turns.get(pk)
        may = reader is not None and turn is not None and turn_access.can_read_turn_log(reader, turn, memo)
        last = (turn.events.filter(kind="waiting", payload__has_key="why").order_by("-seq")
                .values_list("payload", flat=True).first()) if may else None
        out.append({"turn_id": pk if may else None, "sent_at": turn.created_at if may else None, "waited_s": waited,
                    "why": why, "said": str((last or {}).get("why") or ""), "withheld": not may})
    return out


def _late_starts(ran, rows: list[RunnerFleetMinute], reader=None) -> dict:
    """Why runs started late. Only `no_machine` is about the number of machines: more of them
    does nothing for a message sent while its own chat was still working on the one before."""
    # A run an agent was sent on, or a scheduled one, names its chat in `canopy_session`, not in
    # `chat_session`. One that ended within `LATE` of the message did not make it late.
    before = Turn.objects.filter(
        Q(finished_at__isnull=True) | Q(finished_at__gt=OuterRef("created_at") + LATE),
        created_at__lt=OuterRef("created_at"), claimed_at__isnull=False)
    late = (ran.filter(claimed_at__gt=F("created_at") + LATE)
            .annotate(behind=Exists(before.filter(chat_session=OuterRef("chat_session")))
                      | Exists(before.filter(canopy_session=OuterRef("chat_session"))))
            .values_list("pk", "created_at", "claimed_at", "behind"))
    short = [r.at for r in rows if r.starving or r.stuck]
    out = {"runs": 0, "own_chat_busy": 0, "no_machine": 0, "other": 0, "longest_no_machine_s": 0}
    waits = []
    for pk, made, claimed, behind in late:
        waited = int((claimed - made).total_seconds())
        i = bisect.bisect_left(short, made)
        why = ("own_chat_busy" if behind else
               "no_machine" if i < len(short) and short[i] <= claimed else "other")
        out["runs"] += 1
        out[why] += 1
        if why == "no_machine":
            out["longest_no_machine_s"] = max(out["longest_no_machine_s"], waited)
        waits.append((waited, why, pk))
    return out | {"longest": _longest(waits, reader)}


def _added(fleet: RunnerFleet, since: dt.datetime, until: dt.datetime) -> dict:
    """The machines removed because the fleet had no work for them, and how many of those never
    ran anything: they were started for work that had passed by the time they were up."""
    gone = set(fleet.replacements.filter(
        reason=RunnerFleetReplacement.IDLE, status=RunnerFleetReplacement.DONE,
        ended_at__gte=since, ended_at__lte=until).values_list("instance_id", flat=True))
    used = set(Turn.objects.filter(claimed_by__fleet=fleet, claimed_by__instance_id__in=gone)
               .values_list("claimed_by__instance_id", flat=True).distinct())
    return {"removed": len(gone), "never_used": len(gone - used)}


def _disk(iid: dict, since: dt.datetime, until: dt.datetime) -> dict:
    """How full the machines' disks got: the fullest, and how many cleared files to make room."""
    most: dict[str, float] = {}
    for pk, used in (
            MachineSample.objects.filter(runner__in=iid, at__gte=since, at__lte=until, disk_total_mb__gt=0,
                                         disk_free_mb__isnull=False)
            .values("runner_id").annotate(used=Max(1 - F("disk_free_mb") * 1.0 / F("disk_total_mb")))
            .values_list("runner_id", "used")):
        most[iid[pk]] = max(most.get(iid[pk], 0), used)
    return {"fullest": round(max(most.values()), 3) if most else None,
            "machines": len(most), "nearly_full": sum(v >= DISK_FULL for v in most.values())}


def report(fleet: RunnerFleet, since: dt.datetime, until: dt.datetime, reader=None) -> dict:
    """Were there enough machines, too many, and are they the right size? Names a run only to a
    `reader` who may read its log."""
    rows = list(fleet.minutes.filter(at__gte=since, at__lte=until).order_by("at"))
    n = len(rows)
    share = lambda k: round(k / n, 3) if n else None  # noqa: E731
    members = list(Runner.objects.filter(fleet=fleet).values_list("pk", "instance_id"))
    iid = dict(members)

    # The boxes' minutes, one per machine: runners of one machine each read the same numbers.
    work: dict = {}
    idle_mb: list = []
    for s in (MachineSample.objects.filter(runner__in=iid, at__gte=since, at__lte=until).values_list(
            "runner_id", "at", "mem_total_mb", "mem_available_mb", "cpu_pct", "cpus", "turns").iterator()):
        pk, at, total, free, cpu, cpus, turns = s
        if total is None or free is None or cpu is None:
            continue
        minute = work.setdefault(at.replace(second=0, microsecond=0), {})
        was = minute.get(iid[pk])
        minute[iid[pk]] = (total - free, cpu / 100 * (cpus or capacity.CPUS), turns + (was[2] if was else 0))
    for minute in work.values():
        idle_mb += [used for used, _cpu, turns in minute.values() if not turns]
    base = _at(idle_mb, .5) or 1800
    minutes = [(sum(max(0.0, used - base) for used, _c, _t in m.values()), sum(c for _u, c, _t in m.values()))
               for m in work.values()]

    ran = Turn.objects.filter(claimed_by__in=iid, claimed_at__gte=since, claimed_at__lte=until,
                              rides_turn__isnull=True)
    waits, uses = [], []
    for made, claimed, use in ran.values_list("created_at", "claimed_at", "memory_use").iterator():
        waits.append(max(0, int((claimed - made).total_seconds())))
        uses.append(use or {})
    killed = MachineSample.objects.filter(runner__in=iid, at__gte=since, at__lte=until, oom_kills__gt=0)
    ooms = killed.values("runner__instance_id", "at").annotate(k=Max("oom_kills")).aggregate(n=Sum("k"))["n"] or 0
    facts = {k: [u[k] for u in uses if u.get(k) is not None]
             for k in ("peak_mb", "average_mb", "cpu_seconds", "peak_cores_pct")}
    whys = Counter(r.why for r in rows if r.decision == RunnerFleetMinute.HOLD)
    changes = [{"at": r.at, "decision": r.decision, "why": r.why, "did": r.did, "desired": r.desired}
               for r in rows if r.did]
    return {
        "since": since, "until": until, "minutes": n, "work_minutes": len(minutes),
        "recorded_since": rows[0].at if rows else None,
        "machines": {"most_allowed": fleet.max_members, "fewest_allowed": fleet.min_members,
                     **_spread([r.in_service for r in rows])},
        "no_room": share(sum(r.in_service > 0 and r.with_room == 0 for r in rows)),
        "at_most_and_no_room": share(sum(r.with_room == 0 and r.desired >= fleet.max_members for r in rows)),
        "spare": share(sum(r.spare for r in rows)),
        "stuck": share(sum(r.stuck > 0 for r in rows)),
        "wait_seconds": _spread(waits), "turns": len(waits), "oom_kills": ooms,
        "last_oom_at": killed.aggregate(at=Max("at"))["at"],
        "late_starts": _late_starts(ran, rows, reader), "added": _added(fleet, since, until), "disk": _disk(iid, since, until),
        "turn_peak_mb": _spread(facts["peak_mb"]), "turn_average_mb": _spread(facts["average_mb"]),
        "turn_cpu_seconds": _spread(facts["cpu_seconds"]), "turn_peak_cores_pct": _spread(facts["peak_cores_pct"]),
        "shapes": [{"shape": name, "processors": c, "memory_mb": mb, **_replay(minutes, c, mb, base)}
                   for name, c, mb in SHAPES] if minutes else [],
        "holds": [{"why": why, "share": round(k / n, 3)} for why, k in whys.most_common(8)],
        "changes": changes[-200:], "changes_total": len(changes),
    }

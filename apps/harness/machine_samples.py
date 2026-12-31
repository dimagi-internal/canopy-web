"""The cloud machines' history: what each box reports about itself once a minute
(`models.MachineSample`), and the two reads over it: every machine at a glance, and one
machine with the turns that ran on it. Only cloud runners report; nobody's own computer is
measured.

Who sees what: a runner's rows follow the runner (`runner_queries.machine_runners`), its
turns follow the turn rules (`visible_turns_qs`, then `turn_access.redact`). The machine's
totals are the whole box's, so work of a runner the caller cannot see shows only as memory
that is not theirs.
"""
from __future__ import annotations

import datetime as dt
import logging
import math
from collections import defaultdict

from django.db.models import Avg, Count, FloatField, Func, IntegerField, Max, Min, OuterRef, Q, Subquery, Sum
from django.utils import timezone

from . import capacity, fleet_replacements, machine_disk, machine_names, turn_access
from .models import MachineSample, Runner, Turn
from .runner_requirements import is_sensitive_data_box
from .turn_queries import visible_turns_qs

runner_log = logging.getLogger("canopy.runner")

KEEP_DAYS = 30
#: A box buffers what it could not send; older than this it is not history but a wrong clock.
LATE = dt.timedelta(days=2)
EARLY = dt.timedelta(minutes=5)
#: About this many steps are drawn, whatever the range.
STEPS = 240
STEP_CHOICES = (60, 120, 300, 600, 1800, 3600, 10800)
#: One turn's own line is served up to this range; past it the rows are too many.
TURN_LINES_MAX = dt.timedelta(days=2)
TURNS_LISTED = 300


# -- the box writes -----------------------------------------------------------
def record(runner: Runner, samples, now=None) -> int:
    """Keep a box's samples; one it already sent is kept once. Returns how many were in time."""
    if runner.kind != Runner.CLOUD:
        return 0
    now = now or timezone.now()
    rows = []
    for s in samples:
        try:
            at = dt.datetime.fromtimestamp(s.at, dt.UTC).replace(microsecond=0)
        except (ValueError, OverflowError, OSError):
            continue
        if not now - LATE <= at <= now + EARLY:
            continue
        facts = s.model_dump(exclude={"at", "turn_memory", "outside_turns", "disk_use"})
        rows.append(MachineSample(
            runner=runner, at=at, **facts,
            turn_memory=[[str(t.turn), t.mb] for t in s.turn_memory],
            outside_turns=[[p.name, p.mb] for p in s.outside_turns],
            disk_use=s.disk_use and s.disk_use.model_dump(mode="json")))
    MachineSample.objects.bulk_create(rows, ignore_conflicts=True)
    return len(rows)


def log_warnings(runner: Runner, warnings) -> None:
    """Write what a box's runner warned of to canopy-web's log, which outlives the box. Nothing
    from a computer, which is its owner's, or from a box for sensitive data."""
    if runner.kind != Runner.CLOUD or is_sensitive_data_box(runner):
        return
    for w in warnings:
        runner_log.warning("%s", w.said or w.where, extra={
            "runner": runner.name, "where": w.where, "error": w.error, "count": w.count})


def prune(now=None) -> int:
    now = now or timezone.now()
    return MachineSample.objects.filter(at__lt=now - dt.timedelta(days=KEEP_DAYS)).delete()[0]


# -- reads ----------------------------------------------------------------------
class _Step(Func):
    """The start of the step a sample falls in, as epoch seconds."""

    template = "(FLOOR(EXTRACT(EPOCH FROM %(expressions)s) / %(step)s) * %(step)s)::bigint"
    output_field = IntegerField()

    def __init__(self, field: str, step: int):
        super().__init__(field, step=int(step))

    def as_sqlite(self, compiler, connection, **extra):
        return super().as_sql(compiler, connection, **extra, template=(
            "(CAST(strftime('%%%%s', %(expressions)s) AS INTEGER) / %(step)s * %(step)s)"))


def step_for(since, until) -> int:
    want = (until - since).total_seconds() / STEPS
    return next((s for s in STEP_CHOICES if s >= want), STEP_CHOICES[-1])


def key_of(runner: Runner) -> str:
    return runner.instance_id or str(runner.pk)


def _name(runners) -> str:
    r = runners[0]
    if r.fleet_id:
        return machine_names.runner_label(r)
    named = machine_names.machine_of(r) or r.name
    return machine_names.machine_label(named, r.instance_id) if r.instance_id else named


def group(runners) -> dict[str, list[Runner]]:
    """{machine key: its runners}, in name order."""
    out: dict[str, list[Runner]] = defaultdict(list)
    for r in sorted(runners, key=lambda r: r.name):
        out[key_of(r)].append(r)
    return out


def _whole(v) -> int | None:
    return None if v is None else int(round(v))


def _most(values):
    return max((v for v in values if v is not None), default=None)


def _least(values):
    return min((v for v in values if v is not None), default=None)


def _mean(values):
    vals = [v for v in values if v is not None]
    return sum(vals) / len(vals) if vals else None


def _total(values):
    vals = [v for v in values if v is not None]
    return sum(vals) if vals else None


def _merge(at: int, rows: list[dict]) -> dict:
    """One step of a machine from its runners' rows: the machine's own facts were read by
    each of them, so they are combined, never added; the turns are each runner's, so they are."""
    mem_total = _most(r["mem_total"] for r in rows)
    available = _mean(r["mem_available"] for r in rows)
    return {
        "at": dt.datetime.fromtimestamp(at, dt.UTC),
        "mem_total_mb": mem_total,
        "mem_used_mb": None if mem_total is None or available is None else _whole(mem_total - available),
        "mem_available_min_mb": _least(r["mem_min"] for r in rows),
        "turns_mb": _whole(_total(r["turns_mem"] for r in rows)),
        "swap_used_mb": _most(r["swap"] for r in rows),
        "cpu_pct": _mean(r["cpu"] for r in rows),
        "cpu_wait_pct": _most(r["cpu_wait"] for r in rows),
        "memory_wait_pct": _most(r["memory_wait"] for r in rows),
        "io_wait_pct": _most(r["io_wait"] for r in rows),
        "disk_free_mb": _least(r["disk_free"] for r in rows),
        "disk_total_mb": _most(r["disk_total"] for r in rows),
        "oom_kills": _most(r["ooms"] for r in rows) or 0,
        "turns": _total(r["most_turns"] for r in rows) or 0,
        "turn_cap": _total(r["cap"] for r in rows),
        "blocked_minutes": _most(r["blocked"] for r in rows) or 0,
    }


def _series(runner_ids, since, until, step: int) -> dict:
    """{runner id: {step: its row}}, and how many samples each step holds."""
    rows = (MachineSample.objects.filter(runner_id__in=runner_ids, at__gte=since, at__lt=until)
            .annotate(step=_Step("at", step)).values("runner_id", "step")
            .annotate(n=Count("pk"), mem_total=Max("mem_total_mb"),
                      mem_available=Avg("mem_available_mb", output_field=FloatField()),
                      mem_min=Min("mem_available_min_mb"),
                      turns_mem=Avg("turns_mb", output_field=FloatField()),
                      swap=Max("swap_used_mb"), cpu=Avg("cpu_pct"), cpu_wait=Max("cpu_wait_pct"),
                      memory_wait=Max("memory_wait_pct"), io_wait=Max("io_wait_pct"),
                      disk_free=Min("disk_free_mb"), disk_total=Max("disk_total_mb"),
                      ooms=Sum("oom_kills"), most_turns=Max("turns"), cap=Max("turn_cap"),
                      blocked=Count("pk", filter=~Q(not_claiming=""))))
    out: dict = defaultdict(dict)
    for r in rows:
        out[r["runner_id"]][r["step"]] = r
    return out


def _sample_row(s: MachineSample) -> dict:
    return {"mem_total": s.mem_total_mb, "mem_available": s.mem_available_mb,
            "mem_min": s.mem_available_min_mb, "turns_mem": s.turns_mb, "swap": s.swap_used_mb,
            "cpu": s.cpu_pct, "cpu_wait": s.cpu_wait_pct, "memory_wait": s.memory_wait_pct,
            "io_wait": s.io_wait_pct, "disk_free": s.disk_free_mb, "disk_total": s.disk_total_mb,
            "ooms": s.oom_kills, "most_turns": s.turns, "cap": s.turn_cap,
            "blocked": int(bool(s.not_claiming))}


def _newest(runner_ids) -> dict:
    last = (MachineSample.objects.filter(runner_id=OuterRef("runner_id")).order_by("-at").values("at")[:1])
    return {s.runner_id: s for s in MachineSample.objects.filter(runner_id__in=runner_ids, at=Subquery(last))}


def _first(runner_ids) -> dict:
    return dict(MachineSample.objects.filter(runner_id__in=runner_ids)
                .values_list("runner_id").annotate(Min("at")))


def _runner_row(r: Runner) -> dict:
    retired = r.status == Runner.RETIRED
    return {"id": r.pk, "name": machine_names.display_name(r), "workspace": r.workspace_id or "",
            "status": Runner.RETIRED if retired else r.live_status, "paused": r.paused,
            "last_heartbeat_at": r.last_heartbeat_at}


def _machine(key, runners, states, series, newest, first, since, until, turns: int, room: dict) -> dict:
    by_step: dict[int, list[dict]] = defaultdict(list)
    recorded = 0
    for r in runners:
        mine = series.get(r.pk) or {}
        recorded = max(recorded, sum(row["n"] for row in mine.values()))
        for step, row in mine.items():
            by_step[step].append(row)
    points = [_merge(step, rows) for step, rows in sorted(by_step.items())]
    latest = [newest[r.pk] for r in runners if r.pk in newest]
    # Runners sharing a box report at different seconds: "now" is each one's newest, and
    # one that went silent long before the others is not part of it.
    fresh = max((s.at for s in latest), default=None)
    latest = [s for s in latest if (fresh - s.at).total_seconds() <= 300]
    began = min((first[r.pk] for r in runners if r.pk in first), default=None)
    expected = 0
    if began is not None:
        gone = all(r.status == Runner.RETIRED for r in runners)
        end = min(until, fresh) if gone else until
        expected = max(0, math.floor((end - max(since, began)).total_seconds() / 60))
    now_row = None
    if latest:
        now_row = _merge(int(fresh.timestamp()), [_sample_row(s) for s in latest])
    return {
        "key": key, "name": _name(runners),
        "state": next((states[r.pk] for r in runners if r.pk in states), ""),
        "runners": [_runner_row(r) for r in runners],
        "now": now_row, "cpus": _most(s.cpus for s in latest),
        "not_claiming": sorted({s.not_claiming for s in latest if s.not_claiming}),
        "low_disk": capacity.low_disk_said(runners, room),
        "points": points, "turns": turns,
        "oom_kills": sum(p["oom_kills"] for p in points),
        "lowest_available_mb": _least(p["mem_available_min_mb"] for p in points),
        "recorded_minutes": min(recorded, expected) if expected else recorded,
        "expected_minutes": expected, "first_sample_at": began,
    }


def _ran_in(qs, runner_ids, since, until):
    """The turns that were running on these runners at some moment of the range. One that
    rode into another turn (`rides_turn`) ran no process of its own."""
    return (qs.filter(claimed_by_id__in=runner_ids, rides_turn__isnull=True, started_at__lt=until)
            .filter(Q(finished_at__isnull=True) | Q(finished_at__gte=since)))


def _agent_of(turn_values) -> str:
    return turn_values["agent__slug"] or turn_values["chat_session__agent__slug"] or ""


def _percentile(ordered: list[int], q: float) -> int:
    """Nearest rank: always a peak some turn really had."""
    return ordered[max(0, math.ceil(q * len(ordered)) - 1)]


def _agents(rows) -> list[dict]:
    peaks: dict[str, list[int]] = defaultdict(list)
    count: dict[str, int] = defaultdict(int)
    for r in rows:
        slug = _agent_of(r)
        count[slug] += 1
        peak = (r["memory_use"] or {}).get("peak_mb")
        if peak:
            peaks[slug].append(int(peak))
    out = []
    for slug, n in count.items():
        got = sorted(peaks[slug])
        out.append({"agent": slug, "turns": n, "measured": len(got),
                    "median_peak_mb": _percentile(got, 0.5) if got else None,
                    "p90_peak_mb": _percentile(got, 0.9) if got else None,
                    "max_peak_mb": got[-1] if got else None})
    return sorted(out, key=lambda a: (-(a["p90_peak_mb"] or 0), a["agent"]))


def _servers(rows) -> dict:
    """What the turns' plugins started with them, and how many of the turns called it."""
    said = [u["servers"] for r in rows if "servers" in (u := r["memory_use"] or {})]
    held: dict[tuple[str, str], list[int]] = defaultdict(list)
    used: dict[tuple[str, str], int] = defaultdict(int)
    for servers in said:
        for s in servers:
            held[s["plugin"], s["name"]].append(s["mb"])
            used[s["plugin"], s["name"]] += bool(s["calls"])
    unused = sorted(sum(s["mb"] for s in servers if not s["calls"]) for servers in said)
    return {
        "turns": len(said), "median_unused_mb": _percentile(unused, 0.5) if unused else None,
        "servers": sorted(({"plugin": p, "name": n, "started": len(mbs), "used": used[p, n],
                            "median_mb": _percentile(sorted(mbs), 0.5)} for (p, n), mbs in held.items()),
                          key=lambda s: (-s["started"] * s["median_mb"], s["plugin"], s["name"])),
    }


def fleet(request, runners, since, until) -> dict:
    """Every machine of `runners` that is alive, or recorded something in the range."""
    ids = [r.pk for r in runners]
    step = step_for(since, until)
    series = _series(ids, since, until, step)
    newest, first = _newest(ids), _first(ids)
    turns = list(_ran_in(visible_turns_qs(request, own_chats=True), ids, since, until)
                 .order_by().values("claimed_by_id", "memory_use", "agent__slug", "chat_session__agent__slug"))
    ran: dict = defaultdict(int)
    for t in turns:
        ran[t["claimed_by_id"]] += 1
    states = fleet_replacements.machine_states([r for r in runners if r.status != Runner.RETIRED])
    disks, seen = machine_disk.newest(ids), machine_disk.visible_agents(request)
    machines, room = [], capacity.rooms(runners)
    for key, members in group(runners).items():
        if all(r.status == Runner.RETIRED and r.pk not in series for r in members):
            continue
        row = _machine(key, members, states, series, newest, first, since, until,
                       sum(ran[r.pk] for r in members), room)
        row["disk_largest"] = machine_disk.largest([disks[r.pk] for r in members if r.pk in disks], seen)
        machines.append(row)
    return {"since": since, "until": until, "step_seconds": step, "keep_days": KEEP_DAYS,
            "machines": machines, "agents": _agents(turns), "servers": _servers(turns)}


def _turn_lines(runner_ids, turn_ids: set[str], since, until, step: int) -> dict[str, list[list[int]]]:
    """{turn id: [[epoch, MB], ...]}: its highest in each step."""
    if until - since > TURN_LINES_MAX:
        return {}
    lines: dict[str, dict[int, int]] = defaultdict(dict)
    rows = (MachineSample.objects.filter(runner_id__in=runner_ids, at__gte=since, at__lt=until)
            .values_list("at", "turn_memory"))
    for at, held in rows.iterator(chunk_size=2000):
        t = int(at.timestamp()) // step * step
        for turn_id, mb in held or ():
            if turn_id in turn_ids:
                lines[turn_id][t] = max(mb, lines[turn_id].get(t, 0))
    return {k: [[t, mb] for t, mb in sorted(v.items())] for k, v in lines.items()}


def _turn_row(t: Turn, lines: dict) -> dict:
    session = t.chat_session if t.chat_session_id else t.canopy_session if t.canopy_session_id else None
    agent = t.agent or (t.chat_session.agent if t.chat_session_id else None)
    shown = session is not None and not t.content_hidden
    return {
        "id": t.pk, "agent": agent.slug if agent else "", "runner_id": t.claimed_by_id,
        "status": t.status, "origin": t.origin, "started_at": t.started_at,
        "finished_at": t.finished_at,
        "session_id": session.pk if shown else None,
        "session_workspace": (session.workspace_id or "") if shown else "",
        "title": session.title if shown else "", "content_hidden": t.content_hidden,
        "memory_use": t.memory_use or {}, "memory": lines.get(str(t.pk), []),
    }


def detail(request, key: str, runners, since, until) -> dict:
    """One machine over the range, with the turns that ran on it, newest first."""
    ids = [r.pk for r in runners]
    step = step_for(since, until)
    newest = _newest(ids)
    qs = _ran_in(visible_turns_qs(request, own_chats=True), ids, since, until)
    total = qs.count()
    turns = list(qs.order_by("-started_at")[:TURNS_LISTED])
    turn_access.redact(turns, request.user)
    lines = _turn_lines(ids, {str(t.pk) for t in turns}, since, until, step)
    outside: dict[str, int] = {}
    for s in newest.values():
        for name, mb in s.outside_turns or ():
            outside[name] = max(mb, outside.get(name, 0))
    return {
        "since": since, "until": until, "step_seconds": step,
        "machine": _machine(key, runners,
                            fleet_replacements.machine_states([r for r in runners if r.status != Runner.RETIRED]),
                            _series(ids, since, until, step), newest, _first(ids), since, until, total,
                            capacity.rooms(runners)),
        "disk": machine_disk.detail(request, ids, since, until, step),
        "turns": [_turn_row(t, lines) for t in turns], "turns_cut": total > len(turns),
        "outside_turns": [{"name": n, "mb": mb}
                          for n, mb in sorted(outside.items(), key=lambda kv: -kv[1])],
    }

"""Did the numbers move: a finding's outcome signal, and whether it improved after the fix. No model, no labels.

A finding may name ONE outcome signal from a closed list (`body.outcome_signal`, `SIGNALS`), checked at emit
(`check_signal`, called from `emit`) and when a fixer marks it done (`findings.set_status`, `findings.add_refs`):

  agent_failed_runs:<agent slug>   of that agent's finished runs (`turn.finished` done, failed or lost), the share
                                   that failed or were lost
  mcp_tool_errors:<tool>           of the MCP calls to that tool (`mcp.call`), the share that came back an error;
                                   `<prefix>*` takes every tool whose name starts with the prefix
  area_metric:<product>/<area>:<metric>
                                   one weekly number of a product's area (`products.AreaWeek`: requests, actions,
                                   people, sessions, errors, p95_ms, views), read in the direction that is better for
                                   it (`products.vocabulary.BETTER`: errors and slowness down, use up)

A finding that names none, done, whose `body.fix_belongs.agent` is an agent that exists, is read as that agent's
`agent_failed_runs` (`signal_of`, `derived`). Both rates are counted from the analytics fact log alone (`Activity`),
in the finding's workspace and the ones below it (`checks`), or in the workspaces Pulse counts (`apps/pulse/counts.py`).

The check (`check`), in whole UTC days: BEFORE is the `WINDOW_DAYS` days before the day the finding was marked done,
AFTER the `WINDOW_DAYS` days starting the day after it (the day of the fix is in neither). The verdict (`verdict`):

  waiting    the after window has not ended
  too_few    either window holds fewer than `MIN_N` runs or calls
  improved   the after rate is lower, by a two-proportion z-test at |z| >= `Z` (pooled, two-sided 5%)
  worse      the after rate is higher, by the same test
  no_change  anything else, both rates zero included

An area metric is weekly, so its windows hold the whole weeks (Monday to Monday) inside them, and its verdict compares
the counts per week by a Poisson test (|z| >= `Z`), `too_few` under `MIN_N` in all; `p95_ms`, a time and not a count, by
its ratio (`P95_RATIO`). `errors` are the product's own problems (`products.problem_counts`), taken per request when
every week compared has its requests, counted one way, and a side has `MIN_N` of them: one request can have several, and a background job
none, so it is a rate and not a share. Only weeks counted whole, and counted the same way as the newest
week after the fix (`AreaReport.definitions`), are compared: with none of those on a side it is `too_few`. Its numbers
are the product's (every workspace's use of it), not the finding's workspace's.

The rates are a few counts, never a word of what was said, so a finding's reader sees them (`checks`)."""
from __future__ import annotations

import datetime as dt
import math
import re
from collections import defaultdict

from django.db.models import Count, Q
from django.db.models.functions import TruncDate
from django.utils import timezone

from apps.agents.models import Agent
from apps.events import activity
from apps.events.models import Activity
from apps.products import problem_counts
from apps.products import vocabulary as pv
from apps.products import usage as area_usage
from apps.products.models import AreaWeek, ProductArea
from apps.workspaces import services as wsvc

AGENT_FAILED_RUNS, MCP_TOOL_ERRORS, AREA_METRIC = "agent_failed_runs", "mcp_tool_errors", "area_metric"
SIGNALS = (AGENT_FAILED_RUNS, MCP_TOOL_ERRORS, AREA_METRIC)
#: The area metrics a signal may name: the ones a week sums (`top_share_pct` and error classes are not outcomes).
AREA_METRICS = (pv.REQUESTS, pv.ACTIONS, pv.PEOPLE, pv.SESSIONS, pv.ERRORS, pv.P95_MS, pv.VIEWS)
_AREA_ARG = re.compile(r"^([a-z][a-z0-9-]{0,63})/([a-z][a-z0-9-]{0,63}):([a-z0-9_]{1,16})$")
#: The body field a learner or fixer names it in (`body.signal` is the problem's category word, a different thing).
FIELD = "outcome_signal"
WINDOW_DAYS = 14
#: The fewest runs or calls in each window for a verdict.
MIN_N = 20
#: |z| of a two-sided 5% test.
Z = 1.96
#: A 95th percentile time moved when its weekly mean changed by at least this factor.
P95_RATIO = 1.25
IMPROVED, NO_CHANGE, WORSE, TOO_FEW, WAITING = "improved", "no_change", "worse", "too_few", "waiting"
VERDICTS = (IMPROVED, NO_CHANGE, WORSE, TOO_FEW, WAITING)
_ARG = re.compile(r"^[\w.-]{1,100}\*?$")
#: The statuses of a finished run, and of them the ones that count as failed (a stopped run is neither).
_FINISHED, _FAILED = ("done", "failed", "lost"), ("failed", "lost")


def parse(value) -> tuple[str, str] | None:
    """`(name, arg)` of a signal written `<name>:<arg>`, or None if it is not one of `SIGNALS` in that form. An agent
    slug is folded to lower case."""
    name, _, arg = str(value or "").strip().partition(":")
    if name == AREA_METRIC:
        m = _AREA_ARG.match(arg)
        return (name, arg) if m and m.group(3) in AREA_METRICS else None
    if name not in SIGNALS or not _ARG.match(arg) or (name == AGENT_FAILED_RUNS and arg.endswith("*")):
        return None
    return name, arg.lower() if name == AGENT_FAILED_RUNS else arg


def check_signal(value) -> str:
    """`value` as a stored signal; ValueError, saying what is allowed, if it is not one (or names no agent)."""
    got = parse(value)
    if got is None:
        raise ValueError(f"{FIELD} is one of {AGENT_FAILED_RUNS}:<agent slug>, {MCP_TOOL_ERRORS}:<tool name, or a "
                         f"prefix ending in *> or {AREA_METRIC}:<product>/<area>:<{'|'.join(AREA_METRICS)}>, not "
                         f"{str(value)[:80]!r}")
    name, arg = got
    if name == AGENT_FAILED_RUNS and not Agent.objects.filter(slug=arg).exists():
        raise ValueError(f"{FIELD}: no agent {arg!r}")
    if name == AREA_METRIC:
        product, key, _metric = _area_parts(arg)
        if not ProductArea.objects.filter(product__slug=product, key=key).exclude(
                status=ProductArea.RETIRED).exists():
            raise ValueError(f"{FIELD}: no product area {product}/{key}")
    return f"{name}:{arg}"


def stated(body) -> str:
    """The signal `body` states, if it is a valid form ("" otherwise: an emit refuses an invalid one before it is
    stored)."""
    raw = body.get(FIELD) if isinstance(body, dict) else None
    got = parse(raw) if raw else None
    return f"{got[0]}:{got[1]}" if got else ""


def named_agent(body) -> str:
    """The agent slug a finding's `fix_belongs.agent` names, folded to lower case, or ""."""
    fb = body.get("fix_belongs") if isinstance(body, dict) else None
    return str(fb.get("agent") or "").strip().lower() if isinstance(fb, dict) else ""


def derived(body, agents: set[str]) -> str:
    """The signal a finding that states none is read as: its `fix_belongs.agent`'s failed runs, when that is one of
    `agents` (the slugs that exist); "" otherwise."""
    slug = named_agent(body)
    return f"{AGENT_FAILED_RUNS}:{slug}" if slug and slug in agents else ""


def signal_of(body, agents: set[str]) -> tuple[str, bool]:
    """(signal, whether it was derived) for a finding with `body`; ("", False) when it has none."""
    if got := stated(body):
        return got, False
    got = derived(body, agents)
    return got, bool(got)


def _area_parts(arg: str) -> tuple[str, str, str]:
    m = _AREA_ARG.match(arg)
    return (m.group(1), m.group(2), m.group(3)) if m else ("", "", "")


def windows(at: dt.datetime) -> tuple[dt.date, dt.date, dt.date, dt.date]:
    """(before from, before to, after from, after to) as UTC days, each `to` exclusive, around a fix at `at`."""
    day = at.astimezone(dt.UTC).date()
    span = dt.timedelta(days=WINDOW_DAYS)
    return day - span, day, day + dt.timedelta(days=1), day + dt.timedelta(days=1) + span


def verdict(bad_before: int, n_before: int, bad_after: int, n_after: int) -> str:
    """The rule in the module doc, for complete windows."""
    if n_before < MIN_N or n_after < MIN_N:
        return TOO_FEW
    p = (bad_before + bad_after) / (n_before + n_after)
    if p in (0.0, 1.0):
        return NO_CHANGE
    z = (bad_after / n_after - bad_before / n_before) / math.sqrt(p * (1 - p) * (1 / n_before + 1 / n_after))
    return IMPROVED if z <= -Z else WORSE if z >= Z else NO_CHANGE


def _midnight(day: dt.date) -> dt.datetime:
    return dt.datetime.combine(day, dt.time.min, tzinfo=dt.UTC)


def _matches(arg: str, tool: str) -> bool:
    return tool.startswith(arg[:-1]) if arg.endswith("*") else tool == arg


def tally(workspaces, signals, since: dt.date, until: dt.date) -> dict[str, dict[dt.date, list[int]]]:
    """{signal: {day: [bad, total]}} for `signals` over `workspaces`, days `since` to `until` (exclusive): at most two
    grouped reads, one per kind of signal."""
    parsed = {s: got for s in signals if (got := parse(s)) is not None}
    out: dict[str, dict[dt.date, list[int]]] = {s: defaultdict(lambda: [0, 0]) for s in parsed}
    if not parsed or not workspaces:
        return out
    facts = (Activity.objects.filter(workspace_id__in=sorted(workspaces), at__gte=_midnight(since),
                                     at__lt=_midnight(until)).order_by().annotate(day=TruncDate("at", tzinfo=dt.UTC)))
    agents = {arg: s for s, (name, arg) in parsed.items() if name == AGENT_FAILED_RUNS}
    if agents:
        for row in (facts.filter(kind=activity.TURN_FINISHED, agent_slug__in=sorted(agents),
                                 meta__status__in=_FINISHED)
                    .values("agent_slug", "day", "meta__status").annotate(n=Count("id"))):
            cell = out[agents[row["agent_slug"]]][row["day"]]
            cell[1] += row["n"]
            cell[0] += row["n"] if row["meta__status"] in _FAILED else 0
    areas = {s: _area_parts(arg) for s, (name, arg) in parsed.items() if name == AREA_METRIC}
    if areas:
        _tally_areas(out, areas, since, until)
    tools = {s: arg for s, (name, arg) in parsed.items() if name == MCP_TOOL_ERRORS}
    if tools:
        which = Q()
        for arg in tools.values():
            which |= Q(meta__tool__startswith=arg[:-1]) if arg.endswith("*") else Q(meta__tool=arg)
        for row in (facts.filter(which, kind=activity.MCP_CALL).values("meta__tool", "day", "meta__ok")
                    .annotate(n=Count("id"))):
            for s, arg in tools.items():
                if _matches(arg, str(row["meta__tool"] or "")):
                    cell = out[s][row["day"]]
                    cell[1] += row["n"]
                    cell[0] += row["n"] if row["meta__ok"] is False else 0
    return out


def _tally_areas(out, areas: dict[str, tuple[str, str, str]], since: dt.date, until: dt.date) -> None:
    """Area signals into `out`: {monday: [value, requests, how]} (requests only for `errors`, what it is a rate of, 0
    when not known, and after `how` the version they were counted by; `how`, the versions of what was counted). Weeks not counted whole are left out. A product's own
    report wins over canopy's count of the same number."""
    keys = {(p, k) for p, k, _ in areas.values()}
    metrics = {m for _, _, m in areas.values()} | {pv.REQUESTS}
    which = Q()
    for p, k in keys:
        which |= Q(product__slug=p, area_key=k)
    got: dict = {}
    for p, k, week, metric, value, source in (AreaWeek.objects.filter(
            which, metric__in=sorted(metrics), dim="", actor=pv.EVERYONE, week_start__gte=since - dt.timedelta(days=6),
            week_start__lt=until).values_list("product__slug", "area_key", "week_start", "metric", "value", "source")):
        cell = (p, k, week, metric)
        if source == AreaWeek.PRODUCT or cell not in got:
            got[cell] = value
    reports = area_usage.reports({p for p, _ in keys}, {week for _, _, week, _ in got})
    failing = {s: (p, k) for s, (p, k, metric) in areas.items() if metric == pv.ERRORS}
    if failing:
        first = since - dt.timedelta(days=since.weekday())
        mondays = [first + dt.timedelta(weeks=i) for i in range((until - first).days // 7 + 1)]
        failures = problem_counts.weeks({p for p, _ in failing.values()}, mondays)
        for s, (p, k) in failing.items():
            for (gp, week), found in failures.items():
                if gp == p:
                    report = reports.get((p, week))
                    asked = got.get((p, k, week, pv.REQUESTS), 0) if report is None or report.complete else 0
                    out[s][week] = [sum(found.get(k, {}).values()), asked, (),
                                    report.version(pv.REQUESTS) if report is not None else 0]
    for s, (p, k, metric) in areas.items():
        if s in failing:
            continue
        for (gp, gk, week, gm), value in got.items():
            report = reports.get((p, week))
            if (gp, gk, gm) != (p, k, metric) or (report is not None and not report.complete):
                continue
            out[s][week] = [value, 0, (report.version(metric) if report is not None else 0,)]


def _area_check(signal: str, at: dt.datetime, weeks: dict[dt.date, list], today: dt.date) -> dict:
    """The check of an area metric: whole weeks inside each window, compared per week (module doc)."""
    _p, _k, metric = _area_parts(parse(signal)[1])
    b0, b1, a0, a1 = windows(at)
    seven = dt.timedelta(days=7)
    before = [w for w in weeks if w >= b0 and w + seven <= b1]
    after = [w for w in weeks if w >= a0 and w + seven <= a1]
    if after:
        how = weeks[max(after)][2]
        before, after = ([w for w in side if weeks[w][2] == how] for side in (before, after))
    vb, va = sum(weeks[w][0] for w in before), sum(weeks[w][0] for w in after)
    rb, ra = sum(weeks[w][1] for w in before), sum(weeks[w][1] for w in after)
    both = [weeks[w] for w in (*before, *after)]
    rated = rb >= MIN_N and ra >= MIN_N and all(w[1] for w in both) and len({w[3] for w in both}) == 1
    if today < a1:
        word = WAITING
    elif not before or not after or (metric != pv.P95_MS and vb + va < MIN_N):
        word = TOO_FEW
    elif metric == pv.P95_MS:
        mb, ma = vb / len(before), va / len(after)
        word = IMPROVED if ma * P95_RATIO <= mb else WORSE if ma >= mb * P95_RATIO and ma > mb else NO_CHANGE
    else:
        over_b, over_a = (rb, ra) if rated else (len(before), len(after))
        mb, ma = vb / over_b, va / over_a
        z = (ma - mb) / math.sqrt(mb / over_b + ma / over_a)
        up = pv.BETTER.get(metric) == "up"
        word = (IMPROVED if (z >= Z if up else z <= -Z) else WORSE if (z <= -Z if up else z >= Z) else NO_CHANGE)

    def side(v, n, r, start, end):
        total = r if rated else n
        return {"bad": v, "total": total, "rate": round(v / total, 4) if total else None, "start": start, "end": end}

    return {"signal": signal, "before": side(vb, len(before), rb, b0, b1), "after": side(va, len(after), ra, a0, a1),
            "verdict": word}


def _sum(days: dict[dt.date, list[int]], start: dt.date, end: dt.date) -> tuple[int, int]:
    bad = total = 0
    for day, (b, n) in days.items():
        if start <= day < end:
            bad, total = bad + b, total + n
    return bad, total


def check(signal: str, at: dt.datetime, days: dict[dt.date, list[int]], *, now=None) -> dict:
    """The check of one fix at `at` from `tally(...)[signal]`: both windows' counts and rates, and the verdict."""
    if signal.startswith(AREA_METRIC + ":"):
        return _area_check(signal, at, days, (now or timezone.now()).astimezone(dt.UTC).date())
    b0, b1, a0, a1 = windows(at)
    bad_b, n_b = _sum(days, b0, b1)
    bad_a, n_a = _sum(days, a0, a1)
    today = (now or timezone.now()).astimezone(dt.UTC).date()
    word = WAITING if today < a1 else verdict(bad_b, n_b, bad_a, n_a)

    def side(bad, n, start, end):
        return {"bad": bad, "total": n, "rate": round(bad / n, 4) if n else None, "start": start, "end": end}

    return {"signal": signal, "before": side(bad_b, n_b, b0, b1), "after": side(bad_a, n_a, a0, a1),
            "verdict": word}


def checks(rows, *, now=None) -> dict[int, dict]:
    """{output id: its check} for the done findings among `rows` that have a signal (stated, or derived from
    `fix_belongs.agent`), each counted in its workspace and the ones below it. Two reads per workspace at most."""
    done = [o for o in rows if o.kind == "finding" and o.status == "done" and o.status_at]
    if not done:
        return {}
    named = {n for o in done if (n := named_agent(o.body))}
    agents = set(Agent.objects.filter(slug__in=sorted(named)).values_list("slug", flat=True)) if named else set()
    by_ws: dict[str, list] = defaultdict(list)
    for o in done:
        sig, was_derived = signal_of(o.body, agents)
        if sig:
            by_ws[o.workspace_id].append((o, sig, was_derived))
    out: dict[int, dict] = {}
    for ws, items in by_ws.items():
        spans = [windows(o.status_at) for o, _, _ in items]
        got = tally(wsvc.descendant_slugs({ws}) | {ws}, {s for _, s, _ in items}, min(s[0] for s in spans),
                    max(s[3] for s in spans))
        for o, sig, was_derived in items:
            out[o.pk] = {**check(sig, o.status_at, got.get(sig, {}), now=now), "derived": was_derived}
    return out

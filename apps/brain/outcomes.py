"""Did the numbers move: a finding's outcome signal, and whether it improved after the fix. No model, no labels.

A finding may name ONE outcome signal from a closed list (`body.outcome_signal`, `SIGNALS`), checked at emit
(`check_signal`, called from `emit`) and when a fixer marks it done (`findings.set_status`, `findings.add_refs`):

  agent_failed_runs:<agent slug>   of that agent's finished runs (`turn.finished` done, failed or lost), the share
                                   that failed or were lost
  mcp_tool_errors:<tool>           of the MCP calls to that tool (`mcp.call`), the share that came back an error;
                                   `<prefix>*` takes every tool whose name starts with the prefix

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
from apps.workspaces import services as wsvc

AGENT_FAILED_RUNS, MCP_TOOL_ERRORS = "agent_failed_runs", "mcp_tool_errors"
SIGNALS = (AGENT_FAILED_RUNS, MCP_TOOL_ERRORS)
#: The body field a learner or fixer names it in (`body.signal` is the problem's category word, a different thing).
FIELD = "outcome_signal"
WINDOW_DAYS = 14
#: The fewest runs or calls in each window for a verdict.
MIN_N = 20
#: |z| of a two-sided 5% test.
Z = 1.96
IMPROVED, NO_CHANGE, WORSE, TOO_FEW, WAITING = "improved", "no_change", "worse", "too_few", "waiting"
VERDICTS = (IMPROVED, NO_CHANGE, WORSE, TOO_FEW, WAITING)
_ARG = re.compile(r"^[\w.-]{1,100}\*?$")
#: The statuses of a finished run, and of them the ones that count as failed (a stopped run is neither).
_FINISHED, _FAILED = ("done", "failed", "lost"), ("failed", "lost")


def parse(value) -> tuple[str, str] | None:
    """`(name, arg)` of a signal written `<name>:<arg>`, or None if it is not one of `SIGNALS` in that form. An agent
    slug is folded to lower case."""
    name, _, arg = str(value or "").strip().partition(":")
    if name not in SIGNALS or not _ARG.match(arg) or (name == AGENT_FAILED_RUNS and arg.endswith("*")):
        return None
    return name, arg.lower() if name == AGENT_FAILED_RUNS else arg


def check_signal(value) -> str:
    """`value` as a stored signal; ValueError, saying what is allowed, if it is not one (or names no agent)."""
    got = parse(value)
    if got is None:
        raise ValueError(f"{FIELD} is one of {AGENT_FAILED_RUNS}:<agent slug> or {MCP_TOOL_ERRORS}:<tool name, or a "
                         f"prefix ending in *>, not {str(value)[:80]!r}")
    name, arg = got
    if name == AGENT_FAILED_RUNS and not Agent.objects.filter(slug=arg).exists():
        raise ValueError(f"{FIELD}: no agent {arg!r}")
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


def _sum(days: dict[dt.date, list[int]], start: dt.date, end: dt.date) -> tuple[int, int]:
    bad = total = 0
    for day, (b, n) in days.items():
        if start <= day < end:
            bad, total = bad + b, total + n
    return bad, total


def check(signal: str, at: dt.datetime, days: dict[dt.date, list[int]], *, now=None) -> dict:
    """The check of one fix at `at` from `tally(...)[signal]`: both windows' counts and rates, and the verdict."""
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

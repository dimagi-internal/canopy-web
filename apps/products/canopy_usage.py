"""Canopy's own area analytics: the weekly numbers of product `canopy`'s areas, counted inside canopy-web.

Canopy is a product like the others, so its areas get the same numbers (CONTRACT §2), but it needs no endpoint: they
are counted from the analytics fact log (`events.Activity`, never content) and the sessions' footprints, across every
workspace (a product's own analytics are product-wide, like any product's; counts only), each mapped to an area by its
matchers (`vocabulary.matches`, `route_matches`):

  requests  canopy MCP calls (`mcp.call`) to a tool the area's `mcp_tools` names
  actions   of those calls, the ones that change something (`canopy_sessions.activity` read verbs excepted); runs
            of an agent its `agents` names (`turn.enqueued`); facts of a kind its `events` names
  views     page views (`page.view`) of a page its `routes` claims: the route PATTERN, never a URL
  errors    calls that came back an error, and runs that failed or were lost
  people    distinct people behind any of them (a count)
  sessions  chat sessions begun that week whose footprint (`Session.activity.mcp_tools`) called the area's tools
            through a canopy MCP server
  top_share_pct  the share of the area's use (requests, actions, views) from its busiest person: one power user

Each total is split (`_Area.add`): a person using canopy's own pages, or asking an agent for a run themselves, is
`person`; every call over MCP, and what an agent, a schedule or canopy starts, is `agent`. `people` is split the same
way, so an agent working for someone counts them on the agents' side only.

A metric an area has no matcher for is not sent (it cannot be measured), never a 0. `refresh` stores the result as
`AreaWeek` rows of source `canopy` (`usage.store`); a tick runs it (`scheduler`)."""
from __future__ import annotations

import datetime as dt
from collections import Counter

from django.db.models import Count
from django.utils import timezone

from apps.canopy_sessions.models import Session
from apps.events import activity
from apps.events.models import Activity

from . import usage
from . import vocabulary as v
from .models import AreaReport, AreaWeek, Product, ProductArea

CANOPY = "canopy"
#: Verbs of a tool that only reads (`canopy_sessions.activity._READ_VERBS`, the footprint's rule).
READ_VERBS = ("get_", "list_", "query_", "read_", "kb_", "open_", "count_", "search_", "preview_", "why_",
              "who_", "project_file", "project_skill", "projects", "detail", "explain_", "me", "who_is_asking",
              "knowledge_about", "knowledge_search", "knowledge_counts", "knowledge_health", "knowledge_proposals",
              "brain_read", "brain_state", "brain_levels", "brain_scorecard", "brain_run_area_usage", "workspace_pulse",
              "workspace_analytics", "workspace_health", "system_pulse", "agent_access", "agent_roster", "overview")
#: The weeks a first refresh fills.
FIRST_WEEKS = 12
#: What canopy's own numbers count (`AreaReport.definitions`): raise a version with the way its number is counted.
DEFINITIONS = {
    v.REQUESTS: {"version": 1, "means": "Calls to its MCP tools, by a person's own AI client or a canopy agent."},
    v.ACTIONS: {"version": 1, "means": "MCP calls that change something, runs of its agents, and its own events."},
    v.VIEWS: {"version": 1, "means": "Opens of its pages in the canopy web app."},
    v.ERRORS: {"version": 1, "means": "MCP calls that came back an error, and runs that failed or were lost."},
    v.PEOPLE: {"version": 1, "means": "Different people behind any of its use; agents are not people."},
    v.SESSIONS: {"version": 1, "means": "Chat sessions begun that week that called its MCP tools."},
    v.TOP_SHARE_PCT: {"version": 1, "means": "The share of its calls, runs and views from its busiest person."},
}


def bare_tool(name: str) -> tuple[str, str]:
    """(server, tool) of a tool name as a client sees it: `mcp__plugin_canopy_canopy-web__brain_read` ->
    ("plugin_canopy_canopy-web", "brain_read"); a bare name has no server."""
    if name.startswith("mcp__"):
        parts = name.split("__", 2)
        if len(parts) == 3:
            return parts[1], parts[2]
    return "", name


def is_canopy_server(server: str) -> bool:
    return "canopy" in server.lower()


def is_write(tool: str) -> bool:
    return not tool.startswith(READ_VERBS)


class _Area:
    def __init__(self, area: ProductArea):
        m = area.matchers or {}
        self.key = area.key
        self.tools = m.get("mcp_tools") or []
        self.agents = m.get("agents") or []
        self.routes = [r for r in (m.get("routes") or []) if not r.startswith("/api/")]
        self.events = m.get("events") or []
        self.n: Counter = Counter()                      # (metric, actor) -> count
        self.people: Counter = Counter()                 # person -> how much of the use is theirs
        self.sides: dict[str, set] = {a: set() for a in v.ACTORS}
        self.sessions = 0

    def tool(self, name: str) -> bool:
        return any(v.matches(p, name) for p in self.tools)

    def agent(self, slug: str) -> bool:
        return any(v.matches(p, slug) for p in self.agents)

    def route(self, route: str) -> bool:
        return any(v.route_matches(p, route) for p in self.routes)

    def event(self, kind: str) -> bool:
        return any(v.matches(p, kind) for p in self.events)

    def add(self, metric: str, row, n: int, *, over_mcp: bool = False) -> None:
        """`n` of `metric`, on the side of whoever did it."""
        self.n[(metric, _side(row, over_mcp))] += n

    def by(self, row, n: int, *, over_mcp: bool = False) -> None:
        if row["actor_kind"] == Activity.USER and row["actor_id"]:
            self.people[row["actor_id"]] += n
            self.sides[_side(row, over_mcp)].add(row["actor_id"])

    def rows(self) -> list[usage.Row]:
        measured = {v.ACTIONS: self.tools or self.agents or self.events, v.REQUESTS: self.tools,
                    v.ERRORS: self.tools or self.agents, v.VIEWS: self.routes}
        out: list[usage.Row] = []
        for metric, has in measured.items():
            if has:
                parts = {a: self.n[(metric, a)] for a in v.ACTORS}
                out.append(usage.Row(self.key, metric, sum(parts.values())))
                out += [usage.Row(self.key, metric, n, actor=a) for a, n in parts.items()]
        if self.tools:
            out.append(usage.Row(self.key, v.SESSIONS, self.sessions))
        out.append(usage.Row(self.key, v.PEOPLE, len(self.people)))
        out += [usage.Row(self.key, v.PEOPLE, len(who), actor=a) for a, who in self.sides.items()]
        total = sum(self.people.values())
        if total:
            out.append(usage.Row(self.key, v.TOP_SHARE_PCT, round(100 * max(self.people.values()) / total)))
        return out


def _side(row, over_mcp: bool) -> str:
    themselves = row["actor_kind"] in (Activity.USER, Activity.CONTACT) and not over_mcp
    return v.PERSON if themselves else v.AGENT


def count_week(areas: list[ProductArea], start: dt.datetime, end: dt.datetime) -> list[usage.Row]:
    """The rows of `areas` for the week [start, end): four grouped reads of the fact log and one of sessions."""
    held = [_Area(a) for a in areas]
    if not held:
        return []
    facts = Activity.objects.filter(at__gte=start, at__lt=end).order_by()
    who = ("actor_id", "actor_kind")
    if any(a.tools for a in held):
        for row in (facts.filter(kind=activity.MCP_CALL).values("meta__tool", "meta__ok", *who)
                    .annotate(n=Count("id"))):
            tool = bare_tool(str(row["meta__tool"] or ""))[1]
            for a in held:
                if tool and a.tool(tool):
                    a.add(v.REQUESTS, row, row["n"], over_mcp=True)
                    a.add(v.ACTIONS, row, row["n"] if is_write(tool) else 0, over_mcp=True)
                    a.add(v.ERRORS, row, row["n"] if row["meta__ok"] is False else 0, over_mcp=True)
                    a.by(row, row["n"], over_mcp=True)
    if any(a.agents for a in held):
        for row in (facts.filter(kind__in=(activity.TURN_ENQUEUED, activity.TURN_FINISHED)).exclude(agent_slug="")
                    .values("kind", "agent_slug", "meta__status", *who).annotate(n=Count("id"))):
            for a in held:
                if a.agent(row["agent_slug"]):
                    if row["kind"] == activity.TURN_ENQUEUED:
                        a.add(v.ACTIONS, row, row["n"])
                        a.by(row, row["n"])
                    elif row["meta__status"] in ("failed", "lost"):
                        a.add(v.ERRORS, row, row["n"])
    if any(a.routes for a in held):
        for row in (facts.filter(kind=activity.PAGE_VIEW).values("meta__route", "meta__n", *who)
                    .annotate(c=Count("id"))):
            route = str(row["meta__route"] or "")
            each = row["meta__n"] if isinstance(row["meta__n"], int) and row["meta__n"] > 0 else 1
            for a in held:
                if a.route(route):
                    a.add(v.VIEWS, row, each * row["c"])
                    a.by(row, each * row["c"])
    if any(a.events for a in held):
        skip = (activity.MCP_CALL, activity.TURN_ENQUEUED, activity.TURN_FINISHED, activity.PAGE_VIEW)
        for row in facts.exclude(kind__in=skip).values("kind", *who).annotate(n=Count("id")):
            for a in held:
                if a.event(row["kind"]):
                    a.add(v.ACTIONS, row, row["n"])
                    a.by(row, row["n"])
    if any(a.tools for a in held):
        for tools in (Session.objects.filter(created_at__gte=start, created_at__lt=end).exclude(activity={})
                      .values_list("activity__mcp_tools", flat=True)):
            if not isinstance(tools, dict):
                continue
            names = {bare_tool(t)[1] for t in tools if is_canopy_server(bare_tool(t)[0])}
            for a in held:
                if any(a.tool(t) for t in names):
                    a.sessions += 1
    return [r for a in held for r in a.rows()]


def _midnight(day: dt.date) -> dt.datetime:
    return dt.datetime.combine(day, dt.time.min, tzinfo=dt.UTC)


def refresh(*, now=None, weeks: int | None = None) -> int:
    """Count and store canopy's area weeks: the week the clock is in and the one before it (a finished week does not
    change, but facts arrive late), or `FIRST_WEEKS` when no count is recorded yet. Returns rows stored; 0 when there is no
    `canopy` product or it has no live area."""
    product = Product.objects.filter(slug=CANOPY).first()
    if product is None:
        return 0
    areas = list(ProductArea.objects.filter(product=product).exclude(status=ProductArea.RETIRED))
    if not areas:
        return 0
    now = now or timezone.now()
    this = usage.monday_of(now.astimezone(dt.UTC).date())
    if weeks is None:
        weeks = 2 if AreaReport.objects.filter(product=product, source=AreaWeek.CANOPY).exists() else FIRST_WEEKS
    stored = 0
    for n in range(max(1, weeks)):
        monday = this - dt.timedelta(weeks=n)
        rows = count_week(areas, _midnight(monday), _midnight(monday + dt.timedelta(weeks=1)))
        usage.store(product, monday, AreaWeek.CANOPY, rows, now=now,
                    counted=usage.Counted(counted_from=("activity",), definitions=DEFINITIONS))
        stored += len(rows)
    return stored

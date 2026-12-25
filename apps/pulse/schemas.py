"""Pulse's API shapes. A screen draws a lens's measures in order and needs nothing else to name them."""
from __future__ import annotations

import datetime as dt
from typing import Literal

from apps.brain.schemas import BrainOutputOut
from apps.common.schemas import StrictModel
from apps.products.schemas import AreaMetricOut, AreaReportOut
from apps.workspaces.schemas import AnalyticsAgentOut, AnalyticsUserOut


class PulseWeekOut(StrictModel):
    # Monday 00:00 UTC, and the next Monday.
    start: dt.date
    end: dt.date
    # The week the clock is in: its numbers still grow.
    partial: bool


class PulseTrendOut(StrictModel):
    # Heading up, down, or neither: a move below its unit's floor is steady (`apps/pulse/trends.py`).
    verdict: Literal["rising", "falling", "steady"]
    # Whether that is good news, by the measure's `better`; "" when steady or when neither way is better.
    tone: Literal["good", "bad", ""]
    # The average of the newest `span` whole weeks, and of the `span` weeks before them.
    recent: float
    before: float
    span: int


class PulseMeasureAgentOut(StrictModel):
    agent: str
    name: str
    # Its page, from the site root; "" when it is gone.
    href: str
    # Its own runs, failed runs or people, averaged a week over the same weeks the trend compares.
    recent: float
    before: float


class PulseMeasureOut(StrictModel):
    key: str
    label: str
    # "ratio" reads as times (2.5×); "number" is a plain decimal.
    unit: Literal["count", "percent", "days", "ratio", "number"]
    # Which way is better; "" when neither is (activity, read beside other measures).
    better: Literal["up", "down", ""]
    help: str
    # One of the few the lens leads with.
    headline: bool = False
    # Where to look into it, relative to the workspace (`/w/<ws>/<href>`); "" when no page says more.
    href: str = ""
    # One value per week, oldest first; null where the week has nothing to divide by.
    values: list[float | None]
    # Which way it is heading; null with fewer than two whole weeks that have a value.
    trend: PulseTrendOut | None = None
    # The agents most of it came from lately, heaviest first: only for someone who runs every workspace counted, and
    # only for a measure agents' own numbers add up to.
    agents: list[PulseMeasureAgentOut] = []


class PulseLensOut(StrictModel):
    key: Literal["org", "builder", "learning", "you"]
    label: str
    question: str
    # The key of the measure to open with: a headline that has a trend to tell.
    lead: str
    measures: list[PulseMeasureOut]


class PulseTablesOut(StrictModel):
    # The week the tables cover: the newest one that is over.
    week: dt.date
    agents: list[AnalyticsAgentOut]
    people: list[AnalyticsUserOut]


class PulseScopeOut(StrictModel):
    # Workspaces in the tree the viewer is a member of (the adoption and "you" lenses).
    workspaces: int
    # Of those, the ones they run (`logs.read`): the platform lens and the tables. 0 without it.
    admin_workspaces: int


class PulseAreaFlagOut(StrictModel):
    # The week flagged (its Monday) and how: far above its baseline, rising week on week, or far below it; or, for a
    # product's foundation, failing more than it did (`value` and `baseline` are then errors per 100 uses).
    week: dt.date
    kind: Literal["spike", "growth", "drop", "failing"]
    value: int
    # The mean of the weeks before it it was judged against (`areas.BASELINE_WEEKS`).
    baseline: float


class PulseAreaOut(StrictModel):
    kind: Literal["agent", "tool", "project", "area"]
    # An agent's slug, a tool family (`areas.tool_family`), a project's id or a product area (`<product>/<key>`).
    key: str
    label: str
    # Its page, from the site root (`/w/<ws>/agents/<slug>`); "" when it is gone.
    href: str
    # The learners aimed at it (a system learner `about_agent`, a project learner); null for a tool family, which no
    # learner can be aimed at.
    learners: list[str] | None
    # One per shown week, oldest first: runs (calls for a tool; a product area's requests, actions or views),
    # distinct people, failures.
    work: list[int]
    people: list[int]
    failed: list[int]
    flags: list[PulseAreaFlagOut]


class PulseAreasOut(StrictModel):
    # The rule every flag follows (`apps/pulse/areas.py`), so a screen can say it.
    baseline_weeks: int
    spike_ratio: float
    min_change: int
    min_people: int
    growth_weeks: int
    # Areas flagged in a shown week, the most recently flagged first.
    areas: list[PulseAreaOut]


class WorkspacePulseOut(StrictModel):
    workspace: str
    name: str
    weeks: list[PulseWeekOut]
    lenses: list[PulseLensOut]
    # Per agent and per person for the newest week that is over; only for someone who runs the workspace.
    tables: PulseTablesOut | None = None
    # Agents, tool families and projects far busier (or quieter) than their recent weeks; with the tables only.
    areas: PulseAreasOut | None = None
    scope: PulseScopeOut


class PulseOpportunityOut(StrictModel):
    # What it is, why it matters, the fix, and what you may do with it.
    finding: BrainOutputOut
    # The measure the numbers show it in (`runs_failed`, `open_stale`), and that said in a sentence; "" when none does.
    measure: str
    because: str


class PulsePlaceOut(StrictModel):
    # A repository fixes belong in; "" for findings that name none.
    repo: str
    open: int


class PulseOpportunitiesOut(StrictModel):
    workspace: str
    # Every open finding you may decide here, and where their fixes belong, most first.
    open: int
    places: list[PulsePlaceOut]
    # The best of them, best first.
    opportunities: list[PulseOpportunityOut]


class PulseOrganisationOut(StrictModel):
    workspace: str
    name: str
    # Workspaces in its tree (teams are never counted here).
    workspaces: int
    lenses: list[PulseLensOut]


class SystemPulseOut(StrictModel):
    weeks: list[PulseWeekOut]
    organisations: list[PulseOrganisationOut]


class PulseAreaUsageOut(StrictModel):
    # Which number `work` is: requests, actions or views (the first the area reports); "" with none.
    unit: str
    # One per shown week, oldest first; null where the week did not report it (`work` is then 0: read `reports`).
    work: list[int]
    # How much people used it themselves, and how much agents did: each side's largest of requests, actions and views,
    # so the two are compared with each other, not with `work`. Null where the product does not tell them apart.
    by_people: list[int | None]
    by_agents: list[int | None]
    people: list[int | None]
    errors: list[int | None]
    # The share (0-100) of the week's use from the area's busiest person: one power user, never named.
    top_share_pct: list[int | None]
    # The newest shown week's error classes (class name -> count).
    error_classes: dict[str, int]
    # One per shown week: item key -> its counts (`opened`, `stayed`, `blocked`), for an area that is a list people pick
    # from. An item or a count that is missing was not reported, which is not zero.
    items: list[dict[str, dict[str, int]]]
    # Who counted it: canopy (its own fact log) and/or the product (its report).
    sources: list[str]
    flags: list[PulseAreaFlagOut]


class PulseProductAreaOut(StrictModel):
    key: str
    name: str
    description: str
    # A feature people choose to use, or a foundation the others stand on, judged by whether it works.
    kind: Literal["feature", "foundation"]
    provenance: str
    evidence: list[str]
    entity: str
    usage: PulseAreaUsageOut | None = None


class PulseProductOut(StrictModel):
    slug: str
    name: str
    workspace: str
    repos: list[str]
    description: str
    may_manage: bool
    areas: list[PulseProductAreaOut]
    # Requests no area claims, per shown week (the product's `unmapped`), when it reports them.
    unmapped: list[int] | None = None
    # How each shown week was counted, and what each metric counts.
    reports: list[AreaReportOut]
    metrics: list[AreaMetricOut]


class PulseAreaRuleOut(StrictModel):
    baseline_weeks: int
    spike_ratio: float
    min_change: int
    min_people: int
    growth_weeks: int


class PulseProductsOut(StrictModel):
    workspace: str
    weeks: list[PulseWeekOut]
    products: list[PulseProductOut]
    # Whether the viewer may add a product to this workspace (an owner or admin of it).
    may_add: bool
    rule: PulseAreaRuleOut

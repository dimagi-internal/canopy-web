"""Pulse's API shapes. A screen draws a lens's measures in order and needs nothing else to name them."""
from __future__ import annotations

import datetime as dt
from typing import Literal

from apps.common.schemas import StrictModel
from apps.workspaces.schemas import AnalyticsAgentOut, AnalyticsUserOut


class PulseWeekOut(StrictModel):
    # Monday 00:00 UTC, and the next Monday.
    start: dt.date
    end: dt.date
    # The week the clock is in: its numbers still grow.
    partial: bool


class PulseMeasureOut(StrictModel):
    key: str
    label: str
    unit: Literal["count", "percent", "days", "ratio"]
    # Which way is better; "" when neither is (activity, read beside other measures).
    better: Literal["up", "down", ""]
    help: str
    # One of the few the lens leads with.
    headline: bool = False
    # Where to look into it, relative to the workspace (`/w/<ws>/<href>`); "" when no page says more.
    href: str = ""
    # One value per week, oldest first; null where the week has nothing to divide by.
    values: list[float | None]


class PulseLensOut(StrictModel):
    key: Literal["org", "builder", "learning", "you"]
    label: str
    question: str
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


class WorkspacePulseOut(StrictModel):
    workspace: str
    name: str
    weeks: list[PulseWeekOut]
    lenses: list[PulseLensOut]
    # Per agent and per person for the newest week that is over; only for someone who runs the workspace.
    tables: PulseTablesOut | None = None
    scope: PulseScopeOut


class PulseOrganisationOut(StrictModel):
    workspace: str
    name: str
    # Workspaces in its tree (teams are never counted here).
    workspaces: int
    lenses: list[PulseLensOut]


class SystemPulseOut(StrictModel):
    weeks: list[PulseWeekOut]
    organisations: list[PulseOrganisationOut]

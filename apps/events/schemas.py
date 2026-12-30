"""Pydantic v2 schemas for /api/events."""
from __future__ import annotations

import datetime as dt
from typing import Any, Literal

from pydantic import Field

from apps.common.schemas import StrictModel

Level = Literal["info", "warn", "error"]


class EventIn(StrictModel):
    # The `Event` columns' widths.
    source: str = Field(max_length=64)
    kind: str = Field(default="", max_length=64)
    level: Level = "info"
    key: str = Field(default="", max_length=200)
    summary: str = Field(default="", max_length=500)
    payload: dict = {}


class EventBatchIn(StrictModel):
    """Batch on purpose: a runner reports every failure streak it holds in one
    call per tick, atomically, rather than one request per fault."""

    items: list[EventIn]


class EventOut(StrictModel):
    id: int
    workspace: str
    source: str
    kind: str
    level: str
    key: str
    summary: str
    payload: dict
    count: int
    first_seen_at: str
    last_seen_at: str


class EventListOut(StrictModel):
    items: list[EventOut]


class EventRecordOut(StrictModel):
    created: int
    coalesced: int


class SettingChangeOut(StrictModel):
    id: int
    created_at: str
    workspace: str
    actor_email: str
    via: str
    credential: dict[str, Any]
    client: str
    mcp_tool: str
    request_id: str
    operation: str
    method: str
    path: str
    target: str
    summary: str
    request: dict[str, Any]
    changes: list[dict[str, Any]]


class SettingChangeListOut(StrictModel):
    items: list[SettingChangeOut]


# ---- usage (apps/events/metering.py) ------------------------------------------


class UsageCountsOut(StrictModel):
    # Calls to a model.
    messages: int
    input_tokens: int
    output_tokens: int
    cache_read_tokens: int
    cache_creation_tokens: int
    # The part of `cache_creation_tokens` kept an hour, which costs more.
    cache_1h_tokens: int
    web_searches: int
    # Millionths of a dollar at Anthropic's list price; null on a record whose model has none.
    list_price_microusd: int | None


class UsageSumOut(UsageCountsOut):
    list_price_microusd: int
    # Calls to models with no list price, so not in it.
    unpriced_messages: int


class UsageTotalsOut(UsageSumOut):
    turns: int
    # When any of it last changed.
    updated_at: dt.datetime | None = None


class UsageDayTotalOut(UsageSumOut):
    day: dt.date


class UsageGroupOut(UsageSumOut):
    key: str
    label: str
    # What the row is. By person: `visitor` (of `site`, `key` its own id), `member`, `agent` or `none`.
    kind: str
    site: str
    last_day: dt.date


class UsageSummaryOut(StrictModel):
    since: dt.date
    until: dt.date
    group_by: str
    totals: UsageTotalsOut
    days: list[UsageDayTotalOut]
    groups: list[UsageGroupOut]


class UsageRecordOut(UsageCountsOut):
    id: int
    # `session` (a turn's) or `site_call` (a host site's own call to Claude).
    source: str
    workspace: str
    day: dt.date
    started_at: dt.datetime
    updated_at: dt.datetime
    agent: str
    model: str
    # The host site a visitor came from, and that site's id for them.
    site: str
    sub: str
    person: str
    asked_by_agent: str
    conversation: str
    turn: str
    # False when the machine reported only the day, so a shared day may name the wrong person.
    precise: bool


class UsageRecordsOut(StrictModel):
    records: list[UsageRecordOut]
    # Pass it back as `after`.
    next_cursor: str
    more: bool

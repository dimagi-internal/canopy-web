"""Schemas of the cloud machines' history (`api_machines.py`)."""
from __future__ import annotations

import datetime as dt
import uuid

from ninja import Schema
from pydantic import Field


class TurnMemoryIn(Schema):
    turn: uuid.UUID
    mb: int = Field(ge=0, le=10**8)


class ProgramMemoryIn(Schema):
    name: str = Field(max_length=64)
    mb: int = Field(ge=0, le=10**8)


class MachineSampleIn(Schema):
    """One minute of a box (`models.MachineSample`). A fact it could not read is left out."""

    at: float  # epoch seconds
    mem_total_mb: int | None = Field(None, ge=0, le=10**8)
    mem_available_mb: int | None = Field(None, ge=0, le=10**8)
    mem_available_min_mb: int | None = Field(None, ge=0, le=10**8)
    swap_used_mb: int | None = Field(None, ge=0, le=10**8)
    cpus: int | None = Field(None, ge=0, le=10**4)
    cpu_pct: float | None = Field(None, ge=0, le=100)
    load1: float | None = Field(None, ge=0, le=10**5)
    disk_total_mb: int | None = Field(None, ge=0, le=10**9)
    disk_free_mb: int | None = Field(None, ge=0, le=10**9)
    cpu_wait_pct: float | None = Field(None, ge=0, le=100)
    memory_wait_pct: float | None = Field(None, ge=0, le=100)
    io_wait_pct: float | None = Field(None, ge=0, le=100)
    oom_kills: int | None = Field(None, ge=0, le=10**6)
    turns: int = Field(0, ge=0, le=10**4)
    turn_cap: int | None = Field(None, ge=0, le=10**4)
    not_claiming: str = Field("", max_length=32)
    turns_mb: int | None = Field(None, ge=0, le=10**8)
    turn_memory: list[TurnMemoryIn] = Field(default=[], max_length=200)
    outside_turns: list[ProgramMemoryIn] = Field(default=[], max_length=20)


class RunnerWarningIn(Schema):
    """A warning this box's runner logged since its last send, and how often. The runner's own
    fixed words, never what an error said (`runner/ec2/cloud_runner.py::_keep_warning`)."""

    where: str = Field(max_length=100)  # file:line
    said: str = Field("", max_length=400)
    error: str = Field("", max_length=80)  # the exception's class
    count: int = Field(1, ge=1, le=10**9)


class MachineSamplesIn(Schema):
    samples: list[MachineSampleIn] = Field(max_length=500)
    warnings: list[RunnerWarningIn] = Field(default=[], max_length=500)


class MachineSamplesOut(Schema):
    kept: int


class MachinePointOut(Schema):
    """One step of a machine's history. Memory, processor and disk are the whole machine's;
    turns and their memory are those of the runners the caller sees on it. A step nothing
    was recorded in is left out, so a gap is a gap."""

    at: dt.datetime
    mem_total_mb: int | None = None
    mem_used_mb: int | None = None  # the step's average
    mem_available_min_mb: int | None = None  # the step's worst moment
    turns_mb: int | None = None
    swap_used_mb: int | None = None
    cpu_pct: float | None = None
    cpu_wait_pct: float | None = None  # the waits are the step's highest
    memory_wait_pct: float | None = None
    io_wait_pct: float | None = None
    disk_free_mb: int | None = None
    disk_total_mb: int | None = None
    oom_kills: int = 0
    turns: int = 0  # the step's most at once
    turn_cap: int | None = None
    blocked_minutes: int = 0  # minutes a runner here was not asking for work


class MachineRunnerOut(Schema):
    id: uuid.UUID
    name: str
    workspace: str
    status: str  # Runner.live_status, or "retired"
    paused: bool = False
    last_heartbeat_at: dt.datetime | None = None


class MachineOut(Schema):
    """One cloud machine: its runners the caller sees, the newest sample and its history."""

    key: str  # the EC2 instance id, or the runner's id for a box that names none
    name: str
    state: str = ""  # a fleet's machine: `RunnerFleetMachineOut.state` (a spare is stopped, not silent)
    runners: list[MachineRunnerOut]
    now: MachinePointOut | None = None
    cpus: int | None = None
    not_claiming: list[str] = []
    points: list[MachinePointOut] = []
    turns: int = 0  # that ran in the range
    oom_kills: int = 0
    lowest_available_mb: int | None = None
    # How complete the record is: minutes recorded of the minutes there were since the
    # range began (or since this machine first reported).
    recorded_minutes: int = 0
    expected_minutes: int = 0
    first_sample_at: dt.datetime | None = None


class MachineAgentOut(Schema):
    """What an agent's turns held at their peak, over the range ("" = turns of no agent)."""

    agent: str
    turns: int
    measured: int
    median_peak_mb: int | None = None
    p90_peak_mb: int | None = None
    max_peak_mb: int | None = None


class PluginServerOut(Schema):
    """One MCP server a plugin starts with a session, over the turns that said (`memory_use`)."""

    plugin: str
    name: str
    started: int  # turns that started it
    used: int  # of those, the turns that called it
    median_mb: int  # the most it held, in the turn in the middle


class PluginServersOut(Schema):
    turns: int  # that said what they started
    median_unused_mb: int | None = None  # what the turn in the middle held for servers it never called
    servers: list[PluginServerOut] = []


class MachineFleetOut(Schema):
    since: dt.datetime
    until: dt.datetime
    step_seconds: int
    keep_days: int
    machines: list[MachineOut]
    agents: list[MachineAgentOut]
    servers: PluginServersOut


class MachineTurnOut(Schema):
    id: uuid.UUID
    agent: str = ""
    runner_id: uuid.UUID
    status: str
    origin: str = ""
    started_at: dt.datetime
    finished_at: dt.datetime | None = None
    # Blank unless the caller may read the turn.
    session_id: uuid.UUID | None = None
    session_workspace: str = ""
    title: str = ""
    content_hidden: bool = False
    memory_use: dict = {}
    # [epoch seconds, MB] while it ran; empty when the range is longer than two days.
    memory: list[list[int]] = []


class ProgramMemoryOut(Schema):
    name: str
    mb: int


class MachineDetailOut(Schema):
    since: dt.datetime
    until: dt.datetime
    step_seconds: int
    machine: MachineOut
    turns: list[MachineTurnOut]
    turns_cut: bool = False  # more ran than are listed
    outside_turns: list[ProgramMemoryOut] = []  # as of the newest sample

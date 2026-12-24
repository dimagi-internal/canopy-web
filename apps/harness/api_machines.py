"""/api/harness: the cloud machines, minute by minute (`machine_samples`)."""
from __future__ import annotations

import datetime as dt
import uuid

from django.http import HttpRequest
from django.utils import timezone
from ninja import Query
from ninja.errors import HttpError

from apps.api.route_gates import gate

from . import machine_samples
from .api import router
from .runner_queries import machine_runners, runner_or_404
from .schemas import MachineDetailOut, MachineFleetOut, MachineSamplesIn, MachineSamplesOut

#: The longest range a caller may ask for: as far back as samples are kept.
MAX_HOURS = machine_samples.KEEP_DAYS * 24


@router.post("/runners/{runner_id}/machine-samples", response=MachineSamplesOut)
@gate("runner", kind="runner-protocol")
def post_machine_samples(request: HttpRequest, runner_id: uuid.UUID, payload: MachineSamplesIn):
    """What this cloud runner's machine was doing, one entry a minute: memory, processor,
    disk, and what its turns held. Numbers and program names, never content. A sample sent
    twice is kept once; one from a computer, or with a clock far off, is not kept. `warnings`
    are the runner's own warnings since the last send, for canopy-web's log."""
    runner = runner_or_404(request, runner_id)
    machine_samples.log_warnings(runner, payload.warnings)
    return MachineSamplesOut(kept=machine_samples.record(runner, payload.samples))


def _range(hours: float, until: dt.datetime | None) -> tuple[dt.datetime, dt.datetime]:
    now = timezone.now()
    if until is not None and timezone.is_naive(until):
        until = until.replace(tzinfo=dt.UTC)
    end = min(until, now) if until is not None else now
    return end - dt.timedelta(hours=hours), end


@router.get("/machines/", response=MachineFleetOut, summary="Every cloud machine I can see, now and over time")
@gate("member")  # runner_queries.machine_runners: the tenant's fleet; turns by visible_turns_qs
def list_machines(request: HttpRequest, hours: float = Query(24, gt=0, le=MAX_HOURS), until: dt.datetime | None = None):
    """Each cloud machine: its runners, how it is now, and its memory, processor, disk and
    turns over the last `hours` (up to 720), ending `until` (default now). `agents` says what
    each agent's turns held at their peak. `recorded_minutes` of `expected_minutes` says how
    complete the record is. People's own computers are not measured."""
    since, end = _range(hours, until)
    return machine_samples.fleet(request, list(machine_runners(request)), since, end)


@router.get("/machines/{key}/", response=MachineDetailOut, summary="One cloud machine, and the turns that ran on it")
@gate("member")  # as the list; each turn's words by turn_access.redact
def get_machine(request: HttpRequest, key: str, hours: float = Query(24, gt=0, le=MAX_HOURS), until: dt.datetime | None = None):
    """One machine by its `key` from `GET /machines/`: the same history, and every turn that
    ran on it in the range with its memory over time and the session it belongs to (named
    only to a caller who may read it)."""
    since, end = _range(hours, until)
    members = machine_samples.group(machine_runners(request)).get(key)
    if not members:
        raise HttpError(404, "machine not found")
    return machine_samples.detail(request, key, members, since, end)

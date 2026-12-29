"""The routes of a plain job's own login (`job_access`), but for its mail (`apps/mail/job_mail_api.py`).

`POST /api/harness/runners/{rid}/turns/{tid}/job-login`: the machine running the job collects it.
`POST /api/job-access/schedules/{id}/run-now`: the job itself, with that token, starts a schedule it was named.
"""
from __future__ import annotations

import uuid

from django.conf import settings
from django.http import HttpRequest
from ninja import Router, Schema
from ninja.errors import HttpError

from apps.agents.holding import runner_may_hold_agent
from apps.api.auth import session_auth
from apps.api.errors import TYPE_CONFLICT, ProblemError
from apps.api.route_gates import gate
from apps.events import services as events

from . import job_access, triggers
from .schemas.schedules import JobAccess

runner_router = Router(auth=session_auth, tags=["schedules"])
job_router = Router(tags=["schedules"])


class JobLoginOut(Schema):
    #: Where the job's routes are, and the header its token goes in.
    url: str
    header: str
    token: str
    may: JobAccess


class JobRunNowOut(Schema):
    #: False when a run of it was already waiting or going, or this job already started it.
    started: bool


@runner_router.post("/{runner_id}/turns/{turn_id}/job-login", response=JobLoginOut,
                    summary="A plain job's own limited login, for the machine running it")
# only the box's own runner token (a PAT is 403), turn claimed by it and executing
@gate("runner", "runner-holds-agent", kind="runner-protocol", step_up="runner protocol")
def turn_job_login(request: HttpRequest, runner_id: uuid.UUID, turn_id: uuid.UUID) -> JobLoginOut:
    """The login an agent admin gave the job this runner is executing. It opens what `may` names,
    for as long as the job runs. Only with this runner's own runner token. 404 for any other turn,
    and for a job that was given none."""
    rtok = getattr(request, "runner_token", None)
    if rtok is None:
        raise ProblemError(403, "A runner token is required",
                           detail="only a runner, signed in with its device key, may ask for a job's login")
    h = job_access.running(turn_id, runner_id=rtok.runner_id) if str(rtok.runner_id) == str(runner_id) else None
    if h is None or not runner_may_hold_agent(rtok.runner, h.agent):
        raise HttpError(404, "turn not found")
    events.record([{
        "source": "harness.jobs", "kind": "job.login", "level": "info", "key": f"job-login:{turn_id}",
        "summary": f"{h.agent.slug}'s job {h.schedule.name!r} was given its login on {rtok.runner.name}"[:500],
        "payload": {"trigger_id": h.schedule.pk, "turn": str(turn_id), "runner": str(rtok.runner_id),
                    "may": job_access.shape(h.schedule)}}], workspace=h.agent.workspace)
    base = getattr(settings, "CANOPY_PUBLIC_BASE_URL", "").rstrip("/")
    return JobLoginOut(url=f"{base}/api/job-access", header=job_access.HEADER, token=job_access.token(h),
                       may=JobAccess(**job_access.shape(h.schedule)))


@job_router.post("/job-access/schedules/{schedule_id}/run-now", response=JobRunNowOut, auth=None,
                 summary="A running job starts a schedule it was named")
@gate("signed-link", kind="action")
def job_run_now(request: HttpRequest, schedule_id: int) -> JobRunNowOut:
    """With the job's token in `X-Canopy-Job`. Works on a schedule that is switched off. 404 for any
    schedule the job was not named, and once the job is over; 409 when whoever set the schedule up
    may no longer direct the agent."""
    h = job_access.holder(request)
    if h is None or not h.may_run_now(schedule_id):
        raise HttpError(404, "not found")
    try:
        return JobRunNowOut(started=job_access.run_now(h, schedule_id))
    except LookupError:
        raise HttpError(404, "not found") from None
    except triggers.TriggerRefused as exc:
        raise ProblemError(409, "Trigger stopped", type_=TYPE_CONFLICT,
                           detail=f"this trigger may not fire: {exc.reason}") from None

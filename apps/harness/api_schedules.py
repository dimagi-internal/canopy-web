"""Django Ninja router for /api/agents/{slug}/schedules — the human-facing CRUD
for recurring turns.

Deliberately separate from api.py: that module is the machine control plane
(runner pairing, claim, lease), this one is the supervisor's editing surface.
Mounted on the /agents namespace exactly as agent_runs already is, so the
tenant path /api/w/{ws}/agents/... works via WorkspaceResolveMiddleware.

The handlers are thin: they resolve + serialize via schedule_services (the
request-free layer the MCP tools also call, so the two surfaces can't drift),
mapping its domain exceptions to HTTP — ScheduleNotFound -> 404,
ScheduleForbidden -> 403, and DuplicateScheduleName -> the repo's 409
uniqueness convention. The savepoint +
supersede logic lives in the service, so these handlers no longer touch the ORM.
"""
from __future__ import annotations

import datetime as dt
from functools import partial

from django.http import HttpRequest
from ninja import Router, Status
from ninja.errors import HttpError

from apps.api.auth import session_auth
from apps.api.errors import TYPE_CONFLICT, ProblemError, refusals
from apps.api.pagination import Page, clamp_limit, paginate
from apps.api.route_gates import gate
from apps.workspaces import services as wsvc

from . import schedule_services as ss
from . import sent_to_fix, trigger_modes
from .schemas import (
    OwnershipFields,
    ScheduledFireOut,
    ScheduleIn,
    ScheduleOut,
    SchedulePatch,
    SchedulePreviewIn,
    SchedulePreviewOut,
    ScheduleWeekOut,
    TriggerChoicesOut,
    TriggerIn,
    TriggerOut,
    TriggerPatch,
)

router = Router(auth=session_auth, tags=["schedules"])


def _pin(request: HttpRequest) -> str | None:
    return getattr(request, "workspace_slug", None)


def _not_found(exc: ss.ScheduleNotFound) -> HttpError:
    return HttpError(404, "not found")


def _forbidden(exc: ss.ScheduleForbidden) -> HttpError:
    """A member holding too low a role. 403, and it says which role is needed —
    a refusal a viewer cannot act on is a refusal they will report as a bug."""
    if exc.job:
        return HttpError(403, f"Only an admin of {exc.agent_slug} can change a job.")
    if exc.required == ss.UNLIMITED:
        return HttpError(403, "this turn is for one person's sessions, and may not set up, change or start a schedule")
    if exc.required == "agent admin":
        return HttpError(403, "this action requires the agent's owner or an admin")
    return HttpError(403, f"this action requires the {exc.required} or owner role")


def _invalid(exc: ss.InvalidSchedule) -> HttpError:
    """Timing that cannot fire (e.g. a one-off in the past) -> 422, like any
    other payload the schema rejects."""
    return HttpError(422, str(exc))


def _stopped(exc: ss.TriggerStopped) -> ProblemError:
    """Run now on a trigger whose creator lost the right to it -> 409, saying why."""
    return ProblemError(409, "Trigger stopped", type_=TYPE_CONFLICT,
                        detail=f"this trigger may not fire: {exc.reason}")


def _job_running(exc: ss.JobStillRunning) -> ProblemError:
    """Run now on a job still running -> 409, in the sentence the person reads."""
    return ProblemError(409, "Job still running", type_=TYPE_CONFLICT, detail=str(exc))


def _duplicate_name(name: str) -> ProblemError:
    """uniq_agent_schedule_name -> 409, the repo's convention for a uniqueness
    violation (apps/projects/api.py, apps/workspaces/api.py)."""
    return ProblemError(
        409,
        "Schedule name already exists",
        type_=TYPE_CONFLICT,
        detail=f"A schedule named '{name}' already exists for this agent.",
    )


def _changes(payload: SchedulePatch) -> dict:
    """The fields a PATCH changes. A null is dropped: the validators let one past, and only
    `paused_until`, where it ends the pause, is a nullable column a PATCH may clear."""
    fields = payload.dict(exclude_unset=True, exclude_none=True)
    if "paused_until" in payload.model_fields_set:
        fields["paused_until"] = payload.paused_until
    return fields


def _sending(request: HttpRequest) -> ss.Sending:
    """What a finding named by `checks` is judged by: the rule of a dispatch that names it."""
    return partial(sent_to_fix.assign, request, name="checks")


def _visible_workspace_ids(request: HttpRequest) -> set[str]:
    """The workspaces whose agents this caller may see — pinned to one (tenant
    URL) or spanning every membership (flat/personal) — the same set
    `apps.agents.gates.listed_agent_workspaces` returns. Purely membership:
    `Agent.workspace` is NOT NULL, so there is no NULL to admit."""
    # The week view is a LIST: the read rule, so a caller whose workspaces sit
    # in more than one tenant tree must pin one (422 otherwise).
    return wsvc.request_workspace_slugs(request)


# Route-ordering invariant: this literal "/schedules/week" route must stay
# declared BEFORE the "/{slug}/schedules/..." routes below — the same defensive
# ordering the "preview" route relies on. Ninja compiles path params with no
# int: converter and Django resolves method-agnostically, so once a {slug}
# pattern exists first, "agents/schedules/week" would bind {"slug": "schedules"}
# and this route would be unreachable. Declaration order keeps "schedules"
# literal.
@router.get("/schedules/week", response=ScheduleWeekOut,
            summary="A week of scheduled fires across the visible fleet",)
@gate("member")
def schedule_week(request: HttpRequest, start: dt.datetime, mine: bool = False) -> ScheduleWeekOut:
    """Every enabled schedule the caller can see, each with its fires in
    [start, start+7d). Scope is the URL: flat → all my workspaces; /w/{ws}/ →
    that one (WorkspaceResolveMiddleware sets request.workspace_slug).

    `mine=true` narrows to schedules the CALLER created — the actually-personal
    calendar, vs. the default 'everything in my workspaces'."""
    creator = request.user if (mine and request.user.is_authenticated) else None
    rows = ss.week_schedules(_visible_workspace_ids(request), start, created_by=creator)
    return ScheduleWeekOut(start=start, items=[ScheduledFireOut(**r) for r in rows])


@router.get("/{slug}/schedules/", response=Page[ScheduleOut],
            summary="List an agent's recurring schedules",)
@gate("member")
def list_schedules(request: HttpRequest, slug: str, limit: int = 100) -> Page[ScheduleOut]:
    try:
        schedules = ss.list_schedules(request.user, slug, workspace_slug=_pin(request))
    except ss.ScheduleNotFound as exc:
        raise _not_found(exc) from None
    return paginate(schedules, offset=0, limit=clamp_limit(limit),
                    map=lambda s: ScheduleOut(**ss.serialize_schedule(s)))


@router.post("/{slug}/schedules/", response={201: ScheduleOut, **refusals(422)},
             summary="Create a recurring schedule",)
@gate("agent.work", setting=True)  # enforced in schedule_services._resolve_agent
def create_schedule(request: HttpRequest, slug: str, payload: ScheduleIn) -> Status:
    """422 unless: `cron` is a valid cron expression and `timezone` an IANA zone;
    exactly one of `cron` and `run_once_at`; a non-blank `name`; and a `prompt`,
    or a `job` with its `job_repo` (`owner/name`, or a bare name for a repo of the agent's
    own GitHub organisation).

    `checks` names the one finding whose fix it checks, `{"kind": "finding", "id": n}`: in each turn the clock starts
    from it the agent may open that finding and record the result (`set_output_status`: `done` with proof, or `open`
    with `why`), also when no person answers for the schedule. You must be able to set the finding's status yourself
    (else 403 or 404), and the agent must be a member of its workspace (422)."""
    try:
        schedule = ss.create_schedule(request.user, slug, payload.dict(), workspace_slug=_pin(request),
                                      sending=_sending(request))
    except ss.ScheduleNotFound as exc:
        raise _not_found(exc) from None
    except ss.ScheduleForbidden as exc:
        raise _forbidden(exc) from None
    except ss.DuplicateScheduleName as exc:
        raise _duplicate_name(exc.name) from None
    except ss.InvalidSchedule as exc:
        raise _invalid(exc) from None
    return Status(201, ScheduleOut(**ss.serialize_schedule(schedule)))


# Route-ordering invariant: this literal "preview" route must stay declared
# BEFORE the "/{slug}/schedules/{schedule_id}" routes below. Django Ninja
# compiles path params with no int: converter, so "agents/echo/schedules/preview"
# resolves as {"schedule_id": "preview"} once a {schedule_id} pattern exists —
# and Django's URL resolution is method-agnostic (POST vs PATCH/DELETE doesn't
# disambiguate), so only declaration order keeps this route reachable. Moving
# this block below PATCH/DELETE would silently shadow it.
@router.post("/{slug}/schedules/preview", response={200: SchedulePreviewOut, **refusals(422)},
             summary="Preview the next fire times for a cron expression",)
@gate("member", kind="action", viewer_write="POST but read-only: computes next fire times, writes nothing")
def preview_cron(
    request: HttpRequest, slug: str, payload: SchedulePreviewIn
) -> SchedulePreviewOut:
    """Answer 'when would this actually run?' at edit time. Computed with the same
    next_slots() the firing path uses — the client must never re-implement cron.
    A `cron` that is not a valid cron expression, or a `timezone` that is not an
    IANA zone, is a 422."""
    try:
        runs = ss.preview_cron(
            request.user, slug, payload.cron, payload.timezone, workspace_slug=_pin(request)
        )
    except ss.ScheduleNotFound as exc:
        raise _not_found(exc) from None
    return SchedulePreviewOut(next_runs=runs)


@router.patch("/{slug}/schedules/{schedule_id}", response={200: ScheduleOut, **refusals(422)},
              summary="Update a recurring schedule",)
@gate("agent.work", setting=True)
def update_schedule(
    request: HttpRequest, slug: str, schedule_id: int, payload: SchedulePatch
) -> ScheduleOut:
    """The create's rules apply to the fields sent (422). `paused_until` pauses a
    repeating schedule until a date, when it resumes by itself; null ends the pause. The finding it `checks` cannot be
    changed here (422), and is dropped (`notice` says so) when you change more than its pause or notices with a login
    that could not have made it with `checks`."""
    fields = _changes(payload)
    try:
        schedule = ss.update_schedule(request.user, slug, schedule_id, fields, workspace_slug=_pin(request),
                                      sending=_sending(request))
    except ss.ScheduleNotFound as exc:
        raise _not_found(exc) from None
    except ss.ScheduleForbidden as exc:
        raise _forbidden(exc) from None
    except ss.DuplicateScheduleName as exc:
        raise _duplicate_name(exc.name) from None
    except ss.InvalidSchedule as exc:
        raise _invalid(exc) from None
    return ScheduleOut(**ss.serialize_schedule(schedule))


@router.delete("/{slug}/schedules/{schedule_id}", response={204: None},
               summary="Delete a recurring schedule",)
@gate("agent.work", setting=True)
def delete_schedule(request: HttpRequest, slug: str, schedule_id: int) -> Status:
    try:
        ss.delete_schedule(request.user, slug, schedule_id, workspace_slug=_pin(request))
    except ss.ScheduleNotFound as exc:
        raise _not_found(exc) from None
    except ss.ScheduleForbidden as exc:
        raise _forbidden(exc) from None
    return Status(204, None)


def _asked(payload: OwnershipFields | None) -> dict:
    from apps.canopy_sessions import ownership  # noqa: PLC0415 — canopy_sessions imports harness

    return ownership.requested(payload)


@router.post("/{slug}/schedules/{schedule_id}/run-now", response={202: ScheduleOut, **refusals(422)},
             summary="Trigger a schedule off-cycle, now",)
@gate("agent.work", kind="action")
def run_schedule_now(request: HttpRequest, slug: str, schedule_id: int,
                     payload: OwnershipFields | None = None) -> Status:
    """Fire a schedule now, off its cadence. An agent says who owns the session this makes
    (`ownership`, else 422 `ownership_required`); a person need not send a body."""
    try:
        schedule = ss.run_schedule_now(request.user, slug, schedule_id, workspace_slug=_pin(request),
                                        asked=_asked(payload))
    except ss.ScheduleNotFound as exc:
        raise _not_found(exc) from None
    except ss.ScheduleForbidden as exc:
        raise _forbidden(exc) from None
    except ss.TriggerStopped as exc:
        raise _stopped(exc) from None
    except ss.JobStillRunning as exc:
        raise _job_running(exc) from None
    return Status(202, ScheduleOut(**ss.serialize_schedule(schedule)))


# ---- triggers: every kind on one list. The /schedules/ routes above are the cron subset the runner,
# the calendar and existing tools drive; these are the agent's whole list. Both call
# the same services, so they cannot drift. Each write is gated in
# `schedule_services._check_may_set_up` (`triggers.may_set_up`): `agent.work` for a
# cron trigger, an agent admin for an inbound_mail or auto one.


@router.get("/{slug}/triggers/", response=Page[TriggerOut],
            summary="List an agent's triggers (schedules and mail)")
@gate("member")
def list_triggers(request: HttpRequest, slug: str, limit: int = 100) -> Page[TriggerOut]:
    """Every trigger of the agent: `cron` (a schedule), `inbound_mail` (mail from
    a bound sender) and `mailbox` (anybody's mail to one of its addresses). `stopped` says why one may not fire — its creator lost the
    right to it — and an alert stays open on the agent until that is fixed."""
    try:
        rows = ss.list_schedules(request.user, slug, workspace_slug=_pin(request), kind=None)
    except ss.ScheduleNotFound as exc:
        raise _not_found(exc) from None
    modes = trigger_modes.Modes(rows[0].agent) if rows else None
    return paginate(rows, offset=0, limit=clamp_limit(limit),
                    map=lambda t: TriggerOut(**ss.serialize_trigger(t, modes=modes)))


@router.get("/{slug}/triggers/choices", response=TriggerChoicesOut,
            summary="The addresses and schedules a trigger of the agent can name")
@gate("member")
def list_trigger_choices(request: HttpRequest, slug: str, sender: str = "") -> TriggerChoicesOut:
    """`addresses`: the agent's own that canopy hosts, for a `mailbox` trigger or a job's `read_mail`.
    `schedules`: the ones a job's `run_now` may name. `own_rules`: per kind, what a trigger you set up with
    `turn_mode` "" would do now, `manual` (asks a person first) or `auto`; `sender` is the address an
    `inbound_mail` one would be bound to, as a rule may name it."""
    try:
        return TriggerChoicesOut(**ss.trigger_choices(request.user, slug, sender=sender,
                                                      workspace_slug=_pin(request)))
    except ss.ScheduleNotFound as exc:
        raise _not_found(exc) from None


@router.post("/{slug}/triggers/", response={201: TriggerOut, **refusals(422)}, summary="Create a trigger")
@gate("agent.work", "agent-admin", setting=True)  # per kind, in schedule_services
def create_trigger(request: HttpRequest, slug: str, payload: TriggerIn) -> Status:
    """A cron trigger needs `agent.work` (editor); one started by mail, one that runs a job, or any
    trigger with `turn_mode: auto`, needs an admin of the agent. You become its
    creator: it fires with no more authority than yours on the agent. The shape
    rules (a valid `cron` and IANA `timezone`, a non-blank `name`, a cron trigger's
    one `cron` or `run_once_at` and its prompt or job, an inbound_mail trigger's
    `sender_address`) answer 422, and so does `checks`, which only `create_schedule` takes."""
    try:
        trigger = ss.create_schedule(request.user, slug, payload.dict(), workspace_slug=_pin(request))
    except ss.ScheduleNotFound as exc:
        raise _not_found(exc) from None
    except ss.ScheduleForbidden as exc:
        raise _forbidden(exc) from None
    except ss.DuplicateScheduleName as exc:
        raise _duplicate_name(exc.name) from None
    except ss.InvalidSchedule as exc:
        raise _invalid(exc) from None
    return Status(201, TriggerOut(**ss.serialize_trigger(trigger)))


@router.patch("/{slug}/triggers/{trigger_id}", response={200: TriggerOut, **refusals(422)},
              summary="Update a trigger")
@gate("agent.work", "agent-admin", setting=True)
def update_trigger(request: HttpRequest, slug: str, trigger_id: int,
                   payload: TriggerPatch) -> TriggerOut:
    """Its kind and its creator are fixed; the rest may change, by anyone who may
    set up the trigger both as it is and as it will be. The create's shape rules
    apply to what changes (422). `paused_until` pauses a repeating schedule until a
    date, when it resumes by itself; null ends the pause."""
    fields = _changes(payload)
    try:
        trigger = ss.update_schedule(request.user, slug, trigger_id, fields,
                                     workspace_slug=_pin(request), kind=None, sending=_sending(request))
    except ss.ScheduleNotFound as exc:
        raise _not_found(exc) from None
    except ss.ScheduleForbidden as exc:
        raise _forbidden(exc) from None
    except ss.DuplicateScheduleName as exc:
        raise _duplicate_name(exc.name) from None
    except ss.InvalidSchedule as exc:
        raise _invalid(exc) from None
    return TriggerOut(**ss.serialize_trigger(trigger))


@router.delete("/{slug}/triggers/{trigger_id}", response={204: None}, summary="Delete a trigger")
@gate("agent.work", "agent-admin", setting=True)
def delete_trigger(request: HttpRequest, slug: str, trigger_id: int) -> Status:
    try:
        ss.delete_schedule(request.user, slug, trigger_id, workspace_slug=_pin(request), kind=None)
    except ss.ScheduleNotFound as exc:
        raise _not_found(exc) from None
    except ss.ScheduleForbidden as exc:
        raise _forbidden(exc) from None
    return Status(204, None)


@router.post("/{slug}/triggers/{trigger_id}/run-now", response={202: TriggerOut, **refusals(422)},
             summary="Fire a cron trigger off-cycle, now")
@gate("agent.work", "agent-admin", kind="action")
def run_trigger_now(request: HttpRequest, slug: str, trigger_id: int,
                    payload: OwnershipFields | None = None) -> Status:
    """Cron triggers only — mail is what fires an inbound_mail trigger (404 here).
    409 when its creator lost the right to it, or when it is a job still running. An agent
    says who owns the session this makes (`ownership`, else 422 `ownership_required`)."""
    try:
        trigger = ss.run_schedule_now(request.user, slug, trigger_id, workspace_slug=_pin(request),
                                       asked=_asked(payload))
    except ss.ScheduleNotFound as exc:
        raise _not_found(exc) from None
    except ss.ScheduleForbidden as exc:
        raise _forbidden(exc) from None
    except ss.TriggerStopped as exc:
        raise _stopped(exc) from None
    except ss.JobStillRunning as exc:
        raise _job_running(exc) from None
    return Status(202, TriggerOut(**ss.serialize_trigger(trigger)))

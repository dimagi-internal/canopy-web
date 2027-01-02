"""Request-free schedule service layer.

The MCP invariant (apps/mcp/api_tools.py: every tool IS its REST route) is that tools call the SAME
service functions as the REST views, so the two surfaces can't drift. Schedules
had no such layer — create/update/delete were inline in the Ninja handlers — so
this module extracts them. It takes a `user` (not a `request`) and raises domain
exceptions (not HttpError), so both the REST routes and the MCP tools can call
it. REST maps the exceptions to HTTP; the MCP re-raises them after auditing.

Reuses apps.harness.services for the turn-lifecycle operations
(supersede_open_turns / run_schedule_now / latest_occurrence_turn).
"""
from __future__ import annotations

import copy
import datetime as dt
import re
from collections.abc import Callable
from zoneinfo import ZoneInfo

from canopy_cron import next_slots, slots_between, validate_timezone
from django.db import IntegrityError, transaction
from django.utils import timezone
from ninja.errors import HttpError

from apps.agents import mailbox
from apps.agents.models import Agent
from apps.workspaces import permissions as perms
from apps.workspaces import services as wsvc

from . import (
    clis,
    job_access,
    job_repos,
    mailbox_trigger,
    schedule_hooks,
    schedule_turns,
    sent_to_fix,
    trigger_modes,
    triggers,
    turn_asker,
)
from .models import AgentSchedule, Turn
from .schedule_turns import fire_after_of
from .session_ownership import Declared, own


class ScheduleNotFound(Exception):
    """Agent missing / wrong tenant / non-member / schedule not under this agent.

    One type for all four, so a non-member cannot distinguish 'no such agent'
    from 'not yours' — existence never leaks."""


class ScheduleForbidden(Exception):
    """The caller is a MEMBER of the agent's workspace but holds too low a role.

    Deliberately separate from ScheduleNotFound, and the distinction is the
    whole point: 404 means "you cannot see this", 403 means "you can see it and
    may not do this". Collapsing them would make every refusal unexplainable to
    the person most likely to hit one — a viewer on their own team.
    """

    def __init__(self, agent_slug: str, *, required: str, job: bool = False) -> None:
        super().__init__(agent_slug)
        self.agent_slug = agent_slug
        self.required = required
        #: The refusal is about a plain job, which only an agent admin sets or changes.
        self.job = job


class DuplicateScheduleName(Exception):
    """The uniq_agent_schedule_name constraint was violated on create/update."""

    def __init__(self, name: str) -> None:
        super().__init__(name)
        self.name = name


#: Run now on a job whose last run is still going; `run_schedule_now` lets it through.
JobStillRunning = schedule_turns.JobStillRunning


class TriggerStopped(Exception):
    """Run now on a trigger whose creator lost the right to it (`triggers.refusal`)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class InvalidSchedule(ValueError):
    """The timing fields do not describe a schedule that can fire: neither or both
    of cron / run_once_at, or a one-off whose instant has already passed. REST
    maps it to 422; the MCP re-raises it with the message intact."""


def one_off_cron(when: dt.datetime, tz_name: str) -> str:
    """The 5-field cron that fires at `when`, read in `tz_name`.

    Stored so a runner predating `run_once_at` fires a one-off unchanged: it only
    ever evaluates `cron` against `fire_after`. The expression repeats yearly, and
    that is safe precisely because `fire_after` is pinned a minute before `when`
    (serialize_schedule) and the schedule disables itself on firing
    (services.fire_schedule) — the next year's slot is never due before then."""
    local = when.astimezone(ZoneInfo(tz_name))
    return f"{local.minute} {local.hour} {local.day} {local.month} *"


#: A job's name: a key of the repo's `.canopy/jobs.yaml`. The box that runs it checks the same shape.
JOB_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
#: A job may run up to 120 minutes; a shorter grace would release it as missed while it runs.
JOB_MIN_GRACE_MINUTES = 125


def validate_job(job: str, job_repo: str, agent) -> tuple[str, str]:
    """A schedule's plain job: both a name and a repo, or neither. Returns them stripped, the
    repo as `owner/name` (`job_repos.full_name`: a bare name is one of `agent`'s organisation).

    canopy-web only ever stores these two names; the command comes from the repo, read by
    the box. So the shapes are the whole defence against a name meaning more than it
    says: no path, no `..`, no URL."""
    job, job_repo = (job or "").strip(), (job_repo or "").strip()
    if not job and not job_repo:
        return "", ""
    if not job or not job_repo:
        raise InvalidSchedule("a job needs both its name and the repo it lives in, or neither")
    if not JOB_NAME.fullmatch(job):
        raise InvalidSchedule(
            "a job's name is lower-case letters, digits, '-' and '_' (up to 64), "
            "starting with a letter or digit")
    try:
        return job, job_repos.full_name(job_repo, agent)
    except job_repos.BadJobRepo as exc:
        raise InvalidSchedule(str(exc)) from None


def _apply_job(fields: dict, agent, *, current: AgentSchedule | None) -> dict:
    """Reconcile a payload's job fields with the schedule's. A job schedule needs no
    prompt, only runs from a cron trigger, always routes `cloud_only`, and has a grace
    long enough that a 120-minute job is not released as missed while it runs."""
    fields = dict(fields)
    kind = fields.get("kind") or (current.kind if current else AgentSchedule.CRON)
    job, job_repo = validate_job(
        fields.get("job", current.job if current else ""),
        fields.get("job_repo", current.job_repo if current else ""), agent)
    if not job:
        if any((fields.get("job_access") or {}).values()):
            raise InvalidSchedule("only a job is given a login of its own")
        if "job" in fields or "job_repo" in fields:
            fields["job"], fields["job_repo"], fields["job_access"] = "", "", {}
            if current is not None and current.job and current.routing == Turn.CLOUD_ONLY \
                    and "routing" not in fields:
                # It was a job; as an ordinary schedule it goes where the person says.
                fields["routing"] = Turn.PREFER_LOCAL
        if fields.get("routing") == Turn.CLOUD_ONLY:
            raise InvalidSchedule("only a job runs on a cloud machine alone; choose another routing")
        return fields
    if kind != AgentSchedule.CRON:
        raise InvalidSchedule("only a scheduled (cron) trigger can run a job")
    fields.update(job=job, job_repo=job_repo, routing=Turn.CLOUD_ONLY)
    if "job_access" in fields:
        try:
            fields["job_access"] = job_access.clean(fields["job_access"], agent, own=current)
        except job_access.Invalid as exc:
            raise InvalidSchedule(str(exc)) from None
    elif current is not None and (current.job, current.job_repo) != (job, job_repo):
        fields["job_access"] = {}   # it was given to the job it named, not to another
    fields.setdefault("prompt", current.prompt if current else "")
    fields["grace_minutes"] = max(
        int(fields.get("grace_minutes", current.grace_minutes if current else 0) or 0),
        JOB_MIN_GRACE_MINUTES)
    return fields


def _apply_timing(fields: dict, *, current: AgentSchedule | None = None) -> dict:
    """Reconcile cron / run_once_at / timezone in a create or update payload.

    Exactly one of cron and run_once_at describes WHEN. A one-off's cron is
    derived, never supplied; supplying a cron to an existing one-off converts it
    back to recurring. `now` is read here so every surface agrees on "the past"."""
    fields = dict(fields)
    cron = fields.pop("cron", None)
    once = fields.pop("run_once_at", None)
    kind = fields.get("kind") or (current.kind if current else AgentSchedule.CRON)
    if kind in triggers.MAIL_KINDS:
        # Mail fires it, not a clock: no cron, no instant.
        if cron or once:
            raise InvalidSchedule(f"an {kind} trigger has no cron or run_once_at" if kind == AgentSchedule.INBOUND_MAIL
                                  else "a mailbox trigger has no cron or run_once_at")
        if fields.get("paused_until"):
            raise InvalidSchedule("only a repeating schedule can be paused until a date")
        if kind == AgentSchedule.MAILBOX:
            return fields if current is not None else {**fields, "cron": "", "run_once_at": None}
        return _apply_mail(fields, current=current)
    if cron and once:
        raise InvalidSchedule("give either cron (recurring) or run_once_at (one-off), not both")
    if current is None and not (cron or once):
        raise InvalidSchedule("a schedule needs cron (recurring) or run_once_at (one-off)")
    tz_name = fields.get("timezone") or (current.timezone if current else "UTC")
    validate_timezone(tz_name)
    if cron:
        fields["cron"] = cron
        fields["run_once_at"] = None
    elif once:
        if once.tzinfo is None:
            # No offset means wall-clock time where the schedule lives:
            # "2026-09-28T09:00" in America/Denver is 9am Denver.
            once = once.replace(tzinfo=ZoneInfo(tz_name))
        # Cron has minute resolution, so a one-off does too.
        once = once.replace(second=0, microsecond=0)
        if once <= timezone.now():
            raise InvalidSchedule(f"run_once_at {once.isoformat()} is not in the future")
        fields["run_once_at"] = once
        fields["cron"] = one_off_cron(once, tz_name)
        # Re-arming a one-off that already fired (it disabled itself) must make it
        # fire again — unless the caller said otherwise in the same request.
        fields.setdefault("enabled", True)
    elif current is not None and current.run_once_at and "timezone" in fields:
        # Same instant, re-expressed in the new zone.
        fields["cron"] = one_off_cron(current.run_once_at, tz_name)
    return _apply_pause(fields, tz_name, current=current)


def _apply_pause(fields: dict, tz_name: str, *, current: AgentSchedule | None) -> dict:
    """`paused_until`: a future instant, read in the schedule's timezone when it has no
    offset (a bare date is that day's midnight), or None to end the pause. A one-off has
    its own instant instead, so becoming one ends a pause nobody mentioned."""
    once = fields["run_once_at"] if "run_once_at" in fields else (current.run_once_at if current else None)
    until = fields.get("paused_until")
    if until is None:
        if once and current is not None and current.paused_until:
            fields["paused_until"] = None
        return fields
    if once:
        raise InvalidSchedule("only a repeating schedule can be paused until a date; "
                              "change when this one runs instead")
    if until.tzinfo is None:
        until = until.replace(tzinfo=ZoneInfo(tz_name))
    if until <= timezone.now():
        raise InvalidSchedule("a pause must end in the future; clear paused_until to end it now")
    fields["paused_until"] = until
    return fields


def _apply_mail(fields: dict, *, current: AgentSchedule | None) -> dict:
    """Validate an inbound_mail trigger's sender binding (`triggers`)."""
    if "sender_address" in fields or current is None:
        try:
            fields["sender_address"] = triggers.normalize_address(fields.get("sender_address") or "")
        except triggers.InvalidTrigger as exc:
            raise InvalidSchedule(str(exc)) from None
    if "subject_pattern" in fields:
        try:
            fields["subject_pattern"] = triggers.validate_pattern(fields["subject_pattern"])
        except triggers.InvalidTrigger as exc:
            raise InvalidSchedule(str(exc)) from None
    if current is None:
        fields["cron"] = ""
        fields["run_once_at"] = None
    return fields


def _apply_mailbox(fields: dict, agent, *, current: AgentSchedule | None) -> dict:
    """A mailbox trigger's own shape: one of the agent's hosted addresses, a prompt, a limit, and
    never `auto` of its own: anybody can write there, so only the agent's own turn mode decides."""
    if fields.get("sender_address") or fields.get("subject_pattern"):
        raise InvalidSchedule("a mailbox trigger answers to an address, not to a sender or a subject")
    fields.pop("sender_address", None)
    fields.pop("subject_pattern", None)
    if fields.get("turn_mode") == "auto":
        raise InvalidSchedule("a mailbox trigger can't ask for auto: anybody can write to the address, so the "
                              "agent's own turn mode decides")
    if "mailbox_address" in fields or current is None:
        address = (fields.get("mailbox_address") or "").strip().lower()
        if current is not None and address != current.mailbox_address:
            # Mail waiting at the old address would be told as the new one's.
            raise InvalidSchedule("a mailbox trigger keeps its address; make another for another address")
        if current is None and address not in mailbox.hosted_addresses(agent):
            raise InvalidSchedule(f"{address!r} is not one of {agent.slug}'s addresses that canopy hosts")
        others = agent.schedules.filter(kind=AgentSchedule.MAILBOX, mailbox_address=address)
        if others.exclude(pk=current.pk if current else None).exists():
            raise InvalidSchedule(f"{address} already has a trigger; change that one")
        fields["mailbox_address"] = address
    if not (fields.get("prompt", current.prompt if current else "") or "").strip():
        raise InvalidSchedule("a mailbox trigger needs a prompt")
    return fields


def _apply_kind(fields: dict, agent, *, current: AgentSchedule | None = None) -> dict:
    """Kind, turn mode and the per-kind shape. A trigger's kind is fixed once made."""
    fields = dict(fields)
    if current is not None:
        if "kind" in fields and fields["kind"] != current.kind:
            raise InvalidSchedule("a trigger's kind cannot change; make a new one")
        fields.pop("kind", None)
        kind = current.kind
    else:
        kind = fields.setdefault("kind", AgentSchedule.CRON)
    if kind not in triggers.KINDS:
        raise InvalidSchedule(f"kind must be one of {', '.join(triggers.KINDS)}")
    if "turn_mode" in fields and (fields["turn_mode"] or "") not in triggers.TURN_MODES:
        raise InvalidSchedule("turn_mode must be manual, auto or blank")
    if kind != AgentSchedule.MAILBOX:
        if fields.get("mailbox_address"):
            raise InvalidSchedule("only a mailbox trigger has a mailbox_address")
        fields.pop("mailbox_address", None)
        fields.pop("daily_limit", None)
    if kind != AgentSchedule.CRON and any((fields.get("job_access") or {}).values()):
        raise InvalidSchedule("only a job is given a login of its own")
    if kind == AgentSchedule.CRON:
        if fields.get("sender_address") or fields.get("subject_pattern"):
            raise InvalidSchedule("a cron trigger has no sender_address or subject_pattern")
        fields.pop("sender_address", None)
        fields.pop("subject_pattern", None)
        fields.pop("mail_quiet_minutes", None)
        fields = _apply_job(fields, agent, current=current)
        prompt = fields.get("prompt", current.prompt if current else "")
        if not (prompt or "").strip() and not fields.get("job", current.job if current else ""):
            raise InvalidSchedule("a cron trigger needs a prompt")
    elif fields.get("job") or fields.get("job_repo"):
        raise InvalidSchedule("only a scheduled (cron) trigger can run a job")
    elif fields.get("routing") == Turn.CLOUD_ONLY:
        raise InvalidSchedule("only a job runs on a cloud machine alone; choose another routing")
    elif kind == AgentSchedule.MAILBOX:
        fields = _apply_mailbox(fields, agent, current=current)
    return _apply_timing(fields, current=current)


def _apply_closing(fields: dict, *, current: AgentSchedule | None = None) -> dict:
    """`close_when_finished` and `close_previous` are for a schedule whose own run opens a session: refused where they
    would do nothing, and dropped from a schedule that becomes a job."""
    kind = current.kind if current else fields["kind"]
    job = fields.get("job", current.job if current else "")
    if fields.get("close_when_finished") is None and not fields.get("close_previous"):
        return {**fields, "close_when_finished": None, "close_previous": False} if job else fields
    if kind != AgentSchedule.CRON:
        raise InvalidSchedule("only a schedule says whether its runs close themselves, not a trigger that mail starts")
    if job:
        raise InvalidSchedule("a job runs no agent, so it has no session to close")
    if current is not None and schedule_hooks.owns(current):
        raise InvalidSchedule("an app starts this schedule's runs, and decides when they close")
    return fields


def _check_may_set_up(user, agent, *, kind: str, turn_mode: str, job: bool = False) -> None:
    """The gate for every trigger write (`triggers.may_set_up`): `agent.work` for a
    cron trigger, an agent admin for one started by mail or an auto one."""
    needed = triggers.may_set_up(user, agent, kind=kind, turn_mode=turn_mode, job=job)
    if needed is not None:
        raise ScheduleForbidden(agent.slug, required=needed, job=job and needed == "agent admin")


def _check_person_behind(user, agent, *, kind: str, gives_login: bool = False) -> None:
    """Letting strangers' mail start turns, and giving a job a login, are a person's decision: an
    agent's login that is itself an admin may do it only in a turn of a person who may too."""
    if kind != AgentSchedule.MAILBOX and not gives_login:
        return
    if not Agent.objects.filter(user_id=getattr(user, "pk", None) or 0).exists():
        return
    asked = turn_asker.asked_by(user)
    if asked is None or triggers.may_set_up(asked.user, agent, kind=kind, job=gives_login) is not None:
        raise ScheduleForbidden(agent.slug, required="agent admin", job=gives_login)


def _check_creator_may(schedule: AgentSchedule, fields: dict) -> None:
    """Refuse a change that asks for more (auto, a job, or switching it on) than the trigger's
    creator may have. Its creator stays who it was, and it fires with their authority, not the
    editor's: saved, it would be refused at every firing (`triggers.refusal`). Any other change
    to a trigger that is refused already goes through, so it can be paused, renamed or mended."""
    after = copy.copy(schedule)
    for key, value in fields.items():
        setattr(after, key, value)
    asks_more = ((after.turn_mode == "auto" and schedule.turn_mode != "auto")
                 or (bool(after.job) and not schedule.job)
                 or (after.job_access != schedule.job_access and any((after.job_access or {}).values()))
                 or (after.enabled and not schedule.enabled))
    if asks_more and (why := triggers.refusal(after)) is not None:
        raise InvalidSchedule(f"this trigger would never start: {why}. It runs on behalf of the person who set it "
                              "up, whoever edits it. An admin of the agent can set it up again as their own")


# Every trigger WRITE is gated by `triggers.may_set_up` (`_check_may_set_up`): a
# cron trigger is prompt text the runner later executes as the agent — the
# reshaping tier, `agent.work`, as apps/agents/gates.py::agent_for_work; an
# inbound_mail trigger (an outside sender making the agent work) or an auto one is
# an agent admin's. Reads (list, preview) stay at bare membership: seeing when
# your team's agent runs is interaction, not authorship.


def _resolve_agent(
    user,
    agent_slug: str,
    *,
    workspace_slug: str | None = None,
    require: str | None = None,
) -> Agent:
    """Resolve an agent, gated by workspace membership. Request-free twin of
    apps/agents/gates.py::agent_for_read — the tenant-URL pin is a parameter.

    The scope is `gates.agent_for_read`'s: `wsvc.member_scope(user, pin)`.
    REST passes request.workspace_slug, so a pinned request reaches an agent in
    the pin or in a workspace below it that the caller is in — the same agents
    the agent page under that pin resolves, so its Schedules tab never 404s on
    an agent the page shows. The MCP passes None: every membership. Membership
    is also checked directly, so a pin no middleware vetted still reaches
    nothing the caller is not in. Resolution failures raise ScheduleNotFound —
    404-not-403 on the REST side, no existence leak.

    Membership is checked UNCONDITIONALLY. This read `if agent.workspace_id and
    not is_member(...)`, which short-circuits to "allow" on a workspace-less
    agent — handing every authenticated caller (REST and MCP alike) that agent's
    full schedule CRUD: list, create, update, delete, run-now. `Agent.workspace`
    is NOT NULL as of agents/0013 so no such row can exist, but the fail-open
    SHAPE is the bug that kept recurring, so it goes too.

    `require` is the permission (`apps/workspaces/permissions.py`), and it lives HERE rather than in the Ninja
    handlers on purpose. A schedule is arbitrary prompt text that the runner
    later executes AS the agent, with the agent's resolved credentials — and
    `run-now` means "immediately". So schedule CRUD is the same reshaping tier
    as `apps/agents/gates.py::agent_for_work`, not the interaction tier: bare
    membership let a `viewer` write a prompt of their choosing and fire it. It
    is enforced in the shared resolver because the MCP tools
    (`create_schedule`, `update_schedule`, `delete_schedule`,
    `run_schedule_now`) reach these services without passing through a Ninja
    handler at all — a gate in the handlers would be a gate with the MCP
    surface walking around it.

    Ordering is resolve-then-authorize, matching `agent_for_work`: a
    non-member still gets ScheduleNotFound (404), and only a member who is
    genuinely under-privileged sees ScheduleForbidden (403)."""
    agent = Agent.objects.filter(slug=agent_slug).first()
    if agent is None or not agent.workspace_id:
        raise ScheduleNotFound(agent_slug)
    if agent.workspace_id not in wsvc.member_scope(user, workspace_slug):
        raise ScheduleNotFound(agent_slug)  # wrong tenant / non-member
    if not wsvc.is_member(user, agent.workspace_id):
        raise ScheduleNotFound(agent_slug)
    if require and not perms.can(user, agent.workspace_id, require):
        raise ScheduleForbidden(agent_slug, required=perms.MINIMUM_ROLE[require])
    return agent


def _resolve_schedule(
    user,
    agent_slug: str,
    schedule_id: int,
    *,
    workspace_slug: str | None = None,
    require: str | None = None,
    kind: str | None = None,
) -> AgentSchedule:
    """`kind` narrows the lookup: the /schedules/ routes reach cron triggers only."""
    agent = _resolve_agent(
        user, agent_slug, workspace_slug=workspace_slug, require=require
    )
    qs = AgentSchedule.objects.filter(pk=schedule_id, agent=agent)
    if kind is not None:
        qs = qs.filter(kind=kind)
    schedule = qs.first()
    if schedule is None:
        raise ScheduleNotFound(f"{agent_slug}/{schedule_id}")
    return schedule


def _check_cli(agent, fields: dict) -> None:
    """A schedule's chosen CLI must be one its agent is set up for — refused at
    edit time, like a bad cron, not discovered as a turn that never runs."""
    if (refused := clis.refusal(agent, fields.get("cli") or "")) is not None:
        raise InvalidSchedule(refused)


def serialize_schedule(schedule: AgentSchedule) -> dict:
    """The single serialized shape. REST builds ScheduleOut(**this); the MCP
    tools return it directly. fire_after (`schedule_turns.fire_after_of`) is the
    anchor a runner passes to due_slot — the same one the server's own clock
    (`schedule_clock`) uses, so both pick the same slot."""
    latest = schedule_turns.latest_occurrence_turn(schedule)
    now = timezone.now()
    fire_after = fire_after_of(schedule)
    if schedule.kind != AgentSchedule.CRON:
        next_runs = []
    elif schedule.run_once_at:
        pending = schedule.enabled and schedule.run_once_at > now
        next_runs = [schedule.run_once_at] if pending else []
    else:
        next_runs = schedule_turns.next_runs(schedule)
    link = getattr(schedule, "finding_check", None)
    return {
        "id": schedule.id,
        "agent_slug": schedule.agent_slug,
        "name": schedule.name,
        "prompt": schedule.prompt,
        "job": schedule.job,
        "job_repo": schedule.job_repo,
        "cron": schedule.cron,
        "run_once_at": schedule.run_once_at,
        "timezone": schedule.timezone,
        "enabled": schedule.enabled,
        "paused_until": schedule_turns.paused_until(schedule, now=now),
        "routing": schedule.routing,
        "grace_minutes": schedule.grace_minutes,
        "always_run": schedule.always_run,
        "finish_first": schedule.finish_first,
        "close_when_finished": schedule.close_when_finished,
        "close_previous": schedule.close_previous,
        "notify": schedule.notify,
        "report_to_chat": schedule.report_to_chat,   # never which chat: any member lists schedules
        "cli": schedule.cli,
        "last_slot": schedule.last_slot,
        "fire_after": fire_after,
        "next_runs": next_runs,
        "last_status": latest.status if latest else "",
        # Only this sentence, never `result_note`: a job's note holds what it printed.
        "missed_reason": (schedule_turns.JOB_NOT_TAKEN_NOTE
                          if latest and latest.job and latest.status == Turn.MISSED
                          and latest.result_note == schedule_turns.JOB_NOT_TAKEN_NOTE else ""),
        "created_by_email": schedule.created_by.email if schedule.created_by_id else None,
        "created_via_agent": schedule.created_via_agent.slug if schedule.created_via_agent_id else None,
        "checks": {"kind": link.kind, "id": link.record_id} if link is not None else None,
        "notice": getattr(schedule, "notice", ""),
        "created_at": schedule.created_at,
        "updated_at": schedule.updated_at,
    }


def serialize_trigger(trigger: AgentSchedule, *, modes: trigger_modes.Modes | None = None) -> dict:
    """`serialize_schedule` plus what only a trigger list shows: its kind, its
    sender binding, its own turn mode, and why it is stopped (or None). A list passes `modes`,
    so the agent's rules are read once for all of its rows."""
    return {
        **serialize_schedule(trigger),
        "kind": trigger.kind,
        "sender_address": trigger.sender_address,
        "subject_pattern": trigger.subject_pattern,
        "turn_mode": trigger.turn_mode,
        "mail_quiet_minutes": trigger.mail_quiet_minutes,
        "mailbox_address": trigger.mailbox_address,
        "daily_limit": trigger.daily_limit,
        **mailbox_trigger.standing(trigger),
        "job_access": job_access.shape(trigger),
        "job_may": job_access.says(trigger),
        **(modes or trigger_modes.Modes(trigger.agent)).of(trigger),
        "stopped": triggers.refusal(trigger) if trigger.enabled else None,
        "updated_by_email": trigger.updated_by.email if trigger.updated_by_id else None,
    }


def list_schedules(user, agent_slug: str, *, workspace_slug: str | None = None,
                   kind: str | None = AgentSchedule.CRON) -> list[AgentSchedule]:
    """The agent's triggers — cron only by default (the /schedules/ routes); the
    /triggers/ routes pass `kind=None` for every kind."""
    agent = _resolve_agent(user, agent_slug, workspace_slug=workspace_slug)
    qs = agent.schedules.select_related("agent", "agent__owner", "created_by", "updated_by",
                                       "created_via_agent", "finding_check")
    return list(qs.filter(kind=kind) if kind else qs.all())


def trigger_choices(user, agent_slug: str, *, sender: str = "", workspace_slug: str | None = None) -> dict:
    """What the trigger form offers to pick from, and what "follow the agent's own rules" means for a
    trigger `user` would set up."""
    agent = _resolve_agent(user, agent_slug, workspace_slug=workspace_slug)
    modes = trigger_modes.Modes(agent)
    return {"addresses": sorted(mailbox.hosted_addresses(agent)), "schedules": job_access.startable(agent),
            "addresses_in_use": sorted(agent.schedules.filter(kind=AgentSchedule.MAILBOX)
                                       .values_list("mailbox_address", flat=True)),
            "own_rules": {kind: modes.own_rules(kind=kind, creator=_creator(user, agent, {"kind": kind})[0],
                                                sender=sender.strip().lower() if kind == triggers.INBOUND_MAIL else "")
                          for kind in triggers.KINDS}}


#: What an agent is told when the trigger it just made has no person behind it.
NOBODY_ANSWERS = (
    "No person answers for this trigger: no person asked for the turn that made it, so it is the agent's own. "
    "Its turns are refused whatever needs a person behind them, such as managing Canopy Brain or reading its state, "
    "and coaching. If it needs those, delete it and make it again in a turn a person who may do them asked for: "
    "who set a trigger up never changes. To get such a turn, file an approval request (`file_approval`, kind "
    "`agent.run_turns`, `for_email` them) whose prompt says what you will set up; never ask them to send you a message.")

#: Added to it for a schedule that names the finding it checks (`sent_to_fix`).
ONLY_ITS_CHECK = " It may still record the result on the one finding it checks, and nothing else there."
CHECK_DROPPED = ("This schedule no longer records its result on finding {id}: it was just changed with a login "
                 "that could not have made it with `checks`. Someone who may set that finding's status can make the "
                 "schedule again with `checks`, signed in to canopy as themselves.")
#: What an edit may change with the schedule still doing what its sender sent it to do.
_SAME_WORK = {"enabled", "paused_until", "notify", "close_when_finished", "close_previous"}

#: `(kind, record id, agent)` to the `sent_to_fix.Assignment` the caller may make, or raises (`sent_to_fix.assign`).
Sending = Callable[[str, int, Agent], sent_to_fix.Assignment]


def _checked(sending: Sending | None, agent: Agent, fields: dict, checks: dict) -> sent_to_fix.Assignment:
    if fields.get("job"):
        raise InvalidSchedule("a job runs no agent, so it has no finding to check")
    if sending is None:
        raise InvalidSchedule("`checks` is given only through the schedule API")
    return sending(checks["kind"], checks["id"], agent)


def _recheck(schedule: AgentSchedule, changed: set[str], sending: Sending | None) -> None:
    """After an edit: a schedule that checks a finding is now sent by whoever edited it, or, when they could not send
    it, no longer sent at all: nobody borrows the link with a prompt of their own."""
    link = getattr(schedule, "finding_check", None)
    if link is None or not changed - _SAME_WORK:
        return
    checks = {"kind": link.kind, "id": link.record_id}
    try:
        _checked(sending, schedule.agent, {"job": schedule.job}, checks).keep_on(schedule)
    except (HttpError, InvalidSchedule):
        link.delete()
        dropped = CHECK_DROPPED.format(id=link.record_id)
        schedule.notice = " ".join(filter(None, (getattr(schedule, "notice", ""), dropped)))
        schedule.refresh_from_db(fields=["finding_check"])


def create_schedule(
    user, agent_slug: str, fields: dict, *, workspace_slug: str | None = None, sending: Sending | None = None,
) -> AgentSchedule:
    """Create a trigger (`fields["kind"]`, default cron). Gated by
    `triggers.may_set_up`; its creator, whose authority it fires with, is the person who
    asked for it (`_creator`). `fields["checks"]`, the finding it checks, needs `sending`: the
    rule of a dispatch, which refuses here and not at the firing."""
    agent = _resolve_agent(user, agent_slug, workspace_slug=workspace_slug)
    fields = dict(fields)
    checks = fields.pop("checks", None)
    fields = _apply_closing(_apply_kind(fields, agent))
    _check_may_set_up(user, agent, kind=fields["kind"], turn_mode=fields.get("turn_mode") or "",
                      job=bool(fields.get("job")))
    _check_person_behind(user, agent, kind=fields["kind"], gives_login=any((fields.get("job_access") or {}).values()))
    _check_cli(agent, fields)
    creator, asked = _creator(user, agent, fields)
    checked = _checked(sending, agent, fields, checks) if checks else None
    if fields.get("report_to_chat"):
        fields["report_session"] = _chat_to_report_to(agent, fields, asked)
    try:
        # Own savepoint: an IntegrityError from uniq_agent_schedule_name must not
        # poison the request transaction (SESSION_SAVE_EVERY_REQUEST would then
        # 400 instead of surfacing the 409). Mirrors apps/projects/api.py.
        with transaction.atomic():
            schedule = AgentSchedule.objects.create(
                agent=agent, created_by=creator,
                updated_by=user if getattr(user, "is_authenticated", False) else None,
                created_via_agent=asked.agent if asked is not None else None, **fields
            )
            if checked is not None:
                checked.keep_on(schedule)
    except IntegrityError:
        raise DuplicateScheduleName(fields["name"]) from None
    if asked is not None:
        turn_asker.note(asked, f"set up {agent.slug}'s trigger {schedule.name!r}, which fires for them")
    elif not turn_asker.is_person(creator):
        schedule.notice = NOBODY_ANSWERS + (ONLY_ITS_CHECK if checked is not None else "")
    return schedule


def _creator(user, agent: Agent, fields: dict):
    """Whose authority a new trigger fires with: `(creator, OnBehalf | None)`.

    An agent that sets one up in a person's turn does that person's work, so it is
    theirs, as if they had set it up on the page: it is bounded by them, stops when they
    lose the right to it, and has a person to answer for what it does. Only when they
    could have set it up themselves (`triggers.may_set_up`): a trigger recorded to anyone
    else would never fire (`triggers.refusal`). Otherwise the caller, as before. The caller
    has already passed the same gate, so this never lets an agent set up more than it may."""
    asked = turn_asker.asked_by(user)
    if (asked is not None and wsvc.is_member(asked.user, agent.workspace_id)
            and triggers.may_set_up(asked.user, agent, kind=fields["kind"],
                                    turn_mode=fields.get("turn_mode") or "",
                                    job=bool(fields.get("job"))) is None):
        return asked.user, asked
    return (user if getattr(user, "is_authenticated", False) else None), None


def _chat_to_report_to(agent: Agent, fields: dict, asked):
    """The chat a new schedule's runs may post their result to: the one of the turn that is creating it."""
    from apps.canopy_sessions import schedule_results  # noqa: PLC0415 — canopy_sessions imports harness

    if fields["kind"] != AgentSchedule.CRON or fields.get("job"):
        raise InvalidSchedule("only a schedule that starts an agent's turn can report to a chat")
    try:
        return schedule_results.chat_of(agent, asked)
    except schedule_results.NotPosted as exc:
        raise InvalidSchedule(str(exc)) from None


#: Said to whoever's edit ended a schedule's right to post in its chat.
REPORTS_NO_MORE = ("Its runs no longer post to the chat it was set up in: somebody other than the person it was set up for "
                   "changed it. To have that again, set it up again from the chat.")


#: Said to its person when their own edit makes it a job.
A_JOB_REPORTS_NOTHING = ("Its runs no longer post to the chat it was set up in: a job starts no agent, so it has nothing to "
                         "post. To have that again, set up a schedule from the chat.")


def _still_reports(user, schedule: AgentSchedule, fields: dict) -> bool:
    """Whether a schedule that reports to its chat still does after `user` changes `fields`: only when the person it was
    set up for makes the change, themselves or through its own agent in a turn of theirs. Nobody else may act in that
    chat, so nobody else decides what is posted there. An agent's login with no person behind it is somebody else."""
    if not fields:
        return True
    asked = turn_asker.asked_by(user)
    if asked is not None and asked.agent.pk != schedule.agent_id:
        return False
    return schedule.created_by_id is not None and (asked.user if asked else user).pk == schedule.created_by_id


def update_schedule(
    user, agent_slug: str, schedule_id: int, fields: dict, *, workspace_slug: str | None = None,
    kind: str | None = AgentSchedule.CRON, sending: Sending | None = None,
) -> AgentSchedule:
    """Change a trigger. The caller must be able to set up the trigger as it is AND
    as it will be (an editor cannot touch an auto trigger, nor make one). Its
    creator — whose authority it fires with — does not change. The finding it checks
    stays only when the caller could send an agent to it themselves (`_recheck`)."""
    schedule = _resolve_schedule(
        user, agent_slug, schedule_id, workspace_slug=workspace_slug, kind=kind
    )
    _check_may_set_up(user, schedule.agent, kind=schedule.kind, turn_mode=schedule.turn_mode,
                      job=bool(schedule.job))
    fields = _apply_closing(_apply_kind(fields, schedule.agent, current=schedule), current=schedule)
    _check_may_set_up(user, schedule.agent, kind=schedule.kind,
                      turn_mode=fields.get("turn_mode", schedule.turn_mode) or "",
                      job=bool(fields.get("job", schedule.job)))
    _check_person_behind(user, schedule.agent, kind=schedule.kind, gives_login=(
        any((fields.get("job_access") or {}).values()) and fields["job_access"] != schedule.job_access))
    _check_creator_may(schedule, fields)
    _check_cli(schedule.agent, fields)
    if fields.get("report_to_chat") and not schedule.report_to_chat:
        raise InvalidSchedule("report_to_chat is set when a schedule is created, from the chat it is to report to")
    if schedule.report_to_chat and not _still_reports(user, schedule, fields):
        fields["report_to_chat"] = False
        schedule.notice = REPORTS_NO_MORE
    elif schedule.report_to_chat and fields.get("job"):
        if fields.get("report_to_chat") is not False:       # they did not turn it off themselves
            schedule.notice = A_JOB_REPORTS_NOTHING
        fields["report_to_chat"] = False
    if fields.get("report_to_chat") is False:
        fields["report_session"] = None
    new_times = any(key in fields and fields[key] != getattr(schedule, key) for key in ("cron", "timezone"))
    switched_on = bool(fields.get("enabled")) and not schedule.enabled
    was_paused_until = schedule.paused_until
    changed = {key for key, value in fields.items() if value != getattr(schedule, key)}
    for key, value in fields.items():
        setattr(schedule, key, value)
    if schedule.kind == AgentSchedule.CRON and not schedule.run_once_at and (new_times or switched_on):
        # The new times count from now. A slot of theirs from earlier today was never owed, and firing it as a late one
        # stops the turn the schedule still has running (`supersede_open_turns`).
        schedule.last_slot = max(filter(None, (schedule.last_slot, timezone.now())))
    elif was_paused_until and not schedule.paused_until and not schedule.run_once_at:
        # The pause ended here takes with it what kept its slots from being owed (`fire_after_of`).
        schedule.last_slot = max(filter(None, (
            schedule.last_slot, min(was_paused_until - dt.timedelta(microseconds=1), timezone.now()))))
    if fields:
        schedule.updated_by = user if getattr(user, "is_authenticated", False) else None
        try:
            with transaction.atomic():  # savepoint — see create_schedule
                schedule.save()
                _recheck(schedule, changed, sending)
        except IntegrityError:
            raise DuplicateScheduleName(schedule.name) from None
    return schedule


def delete_schedule(
    user, agent_slug: str, schedule_id: int, *, workspace_slug: str | None = None,
    kind: str | None = AgentSchedule.CRON,
) -> None:
    """Retire open occurrences FIRST — see the module docstring and the spec.
    There is no Turn->AgentSchedule FK, so nothing cascades; an executing
    occurrence would otherwise keep running (and spawning) forever."""
    schedule = _resolve_schedule(
        user, agent_slug, schedule_id, workspace_slug=workspace_slug, kind=kind
    )
    _check_may_set_up(user, schedule.agent, kind=schedule.kind, turn_mode=schedule.turn_mode,
                      job=bool(schedule.job))
    schedule_turns.supersede_open_turns(schedule, reason="schedule deleted")
    schedule.delete()


def _run_now_ownership(user, schedule: AgentSchedule, asked: dict) -> Declared:
    """Who owns the session a Run now makes. A plain job and a schedule another app announces
    (a check-in, a learning run) open none of the caller's, so there is nothing to say."""
    unsaid = own(schedule.agent)
    if schedule.job or schedule_hooks.owns(schedule):
        return unsaid
    from apps.canopy_sessions import ownership  # noqa: PLC0415 — canopy_sessions imports harness

    return ownership.for_create(user, parent=None, asked=asked, unsaid=unsaid,
                                workspace_slug=schedule.agent.workspace_id)


def run_schedule_now(
    user, agent_slug: str, schedule_id: int, *, workspace_slug: str | None = None, asked: dict | None = None
) -> AgentSchedule:
    """Fire a cron trigger off-cycle. Mail fires an inbound_mail trigger, nothing else
    (404 here, as for any trigger this route does not reach). `asked` is who the caller says
    owns the session it makes (`ownership.requested`): an agent must say."""
    schedule = _resolve_schedule(
        user, agent_slug, schedule_id, workspace_slug=workspace_slug, kind=AgentSchedule.CRON
    )
    # Running a job is changing what runs with the agent's connections: an agent admin's, as setting it is.
    _check_may_set_up(user, schedule.agent, kind=schedule.kind, turn_mode=schedule.turn_mode,
                      job=bool(schedule.job))
    try:
        schedule_turns.run_schedule_now(schedule, clicked_by=user,
                                        ownership=_run_now_ownership(user, schedule, asked or {}))
    except triggers.TriggerRefused as exc:
        raise TriggerStopped(exc.reason) from None
    return schedule


def week_schedules(workspace_ids: set, start: dt.datetime, *, created_by=None) -> list[dict]:
    """Every ENABLED schedule in `workspace_ids`, each with its fires in the
    week [start, start+8d). `workspace_ids` is the caller's already-resolved
    visible-workspace set (the route computes it from apps.workspaces.services),
    so this stays request-free.

    The set must not contain `None`: that would OR in
    `Q(agent__workspace_id__isnull=True)` and leak an unhomed agent's schedule,
    cron and timezone to every authenticated flat-route caller. `Agent.workspace`
    is NOT NULL, so there is no such agent and no such leg:
    membership is the whole rule.

    `created_by` (a User) narrows to schedules that person set up — this is what
    makes 'my calendar' actually personal, rather than 'every schedule in my
    workspaces'."""
    # 8 days, not 7, because `start` is a fixed UTC instant (local-Monday-
    # midnight) but the grid renders 7 LOCAL calendar days — which is up to 169h
    # on a fall-back week (a 25h local day) and only 167h on spring-forward. A
    # fixed 7*24h window would drop a fire in the final local hour of Sunday on a
    # fall-back week (it lands in the Sunday column but past the 168h cutoff). One
    # extra day of slack absorbs the ±1h DST wobble with margin; the client's own
    # `dayIdx < 7` guard (bucketByDay) trims any fire that overflows into day 7,
    # so widening the window never double-counts or shows next week's fires.
    end = start + dt.timedelta(days=8)
    schedules = (
        AgentSchedule.objects.filter(enabled=True, kind=AgentSchedule.CRON)
        .filter(agent__workspace_id__in=workspace_ids)
        .select_related("agent", "finding_check")
    )
    if created_by is not None:
        schedules = schedules.filter(created_by=created_by)
    rows = []
    for s in schedules:
        since = max(start, s.paused_until) if s.paused_until else start
        rows.append({
            "schedule": serialize_schedule(s),
            "workspace_slug": s.agent.workspace_id,
            "fires": (
                [s.run_once_at] if start <= s.run_once_at < end else []
            ) if s.run_once_at else slots_between(s.cron, s.timezone, start=since, end=end),
        })
    return rows


def preview_cron(
    user, agent_slug: str, cron: str, timezone_name: str, *, workspace_slug: str | None = None
) -> list[dt.datetime]:
    """agent_slug is for authorization only (you must see the agent to preview
    against it) — matches the REST preview route, which resolves + ignores it."""
    _resolve_agent(user, agent_slug, workspace_slug=workspace_slug)
    return next_slots(cron, timezone_name, now=timezone.now(), count=3)

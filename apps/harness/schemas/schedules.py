"""Schedule and trigger schemas."""
from __future__ import annotations

import datetime as dt
from typing import Any, Literal

from canopy_cron import validate_cron, validate_timezone
from ninja import Schema
from pydantic import Field, field_validator, model_validator

from .. import clis as cli_vocab


PAUSED_UNTIL = ("A repeating schedule fires nothing before this instant, then carries on with its own timing; "
                "what it missed is not run. A date, or a time with no offset, is read in the schedule's timezone. "
                "Null ends the pause.")
CHECKS = ("The one finding whose fix this schedule checks. In each turn its clock starts (not Run now) the agent may "
          "open it and record the result: `done` with proof, or `open` again with `why`. You must be able to set its "
          "status yourself. Given only when the schedule is made; an edit with a login that could not have given it drops it.")
CLOSES = ("Whether each run's session closes itself. true: once its agent says it finished and asks nothing, in manual "
          "mode too. false: only when a person closes it. null: canopy decides, which keeps a manual-mode run open "
          "until it has been quiet for days. Only for a schedule that runs the agent, not a job or mail. A change "
          "counts from the next run.")
CLOSES_PREVIOUS = ("Whether a new run closes the sessions of this schedule's earlier runs that are over. false (the "
                   "default) leaves them. One that asks a person something, or that a person wrote in, stays open. A run "
                   "still going when the next one starts is always stopped, closed and taken over, unless `finish_first`.")
NO_CHECKS = ("Refused (422) if given, null too: the finding a schedule checks is named only when it is made, with "
             "`create_schedule` (POST /api/agents/{slug}/schedules/).")


def _refuse_checks(v: object) -> None:
    raise ValueError("`checks` is given only when a schedule is made, with POST /api/agents/{slug}/schedules/. To "
                     "change the finding one checks, delete it and make it again there; leave `checks` out here")


class ChecksIn(Schema):
    """The one finding a schedule checks the fix of (apps/harness/sent_to_fix.py)."""

    kind: Literal["finding"]
    id: int = Field(ge=1)


REPORT_TO_CHAT = ("Let each run post one result to the chat you are in now, with `post_schedule_result`. For an agent, "
                  "in a turn a person asked for in a chat; refused (422, saying why) otherwise.")


class ScheduleIn(Schema):
    """Create payload. Cron + tz validate here so a bad expression 422s as
    problem+json at edit time — a typo that silently never fires is the worst
    failure mode a scheduler has."""

    name: str
    # Blank only for a job (below); an ordinary schedule needs one.
    prompt: str = ""
    # A PLAIN JOB instead of a prompt: the name of a command in the repo's
    # `.canopy/jobs.yaml` and the repo's name — both or neither. It runs on a cloud
    # machine, with no model, from the repo's main.
    job: str = ""
    job_repo: str = ""
    # WHEN — exactly one. `cron` is a recurring schedule; `run_once_at` is a
    # one-off that fires at that instant and then disables itself (its cron is
    # derived server-side).
    cron: str | None = None
    run_once_at: dt.datetime | None = None
    timezone: str = "UTC"
    enabled: bool = True
    paused_until: dt.datetime | None = Field(None, description=PAUSED_UNTIL)
    routing: str = "prefer_local"
    grace_minutes: int = 120
    always_run: bool = False
    # A slot due while the last run is still going starts nothing, instead of stopping it.
    finish_first: bool = False
    close_when_finished: bool | None = Field(None, description=CLOSES)
    close_previous: bool = Field(False, description=CLOSES_PREVIOUS)
    notify: list[str] = ["inbox"]
    report_to_chat: bool = Field(False, description=REPORT_TO_CHAT)
    # The agent CLI its turns run on (one the agent is set up for); "" = the
    # agent's default.
    cli: cli_vocab.CliOrDefault = ""
    checks: ChecksIn | None = Field(None, description=CHECKS)

    @field_validator("cron")
    @classmethod
    def _check_cron(cls, v: str | None) -> str | None:
        return validate_cron(v) if v is not None else v

    @model_validator(mode="after")
    def _exactly_one_when(self):
        if bool(self.cron) == bool(self.run_once_at):
            raise ValueError("give exactly one of cron (recurring) or run_once_at (one-off)")
        return self

    @field_validator("timezone")
    @classmethod
    def _check_tz(cls, v: str) -> str:
        return validate_timezone(v)

    @field_validator("name")
    @classmethod
    def _non_blank(cls, v: str) -> str:
        if not (v or "").strip():
            raise ValueError("must not be blank")
        return v.strip()

    @field_validator("prompt")
    @classmethod
    def _strip_prompt(cls, v: str) -> str:
        return (v or "").strip()

    @model_validator(mode="after")
    def _prompt_or_job(self):
        if not self.prompt and not (self.job or self.job_repo):
            raise ValueError("must not be blank")
        return self


class SchedulePatch(Schema):
    """Partial update. Every field optional; the same validators apply to any
    field actually supplied."""

    name: str | None = None
    prompt: str | None = None
    job: str | None = None
    job_repo: str | None = None
    # Setting `cron` makes the schedule recurring; setting `run_once_at` makes it
    # a one-off (and re-arms one that already fired). Not both.
    cron: str | None = None
    run_once_at: dt.datetime | None = None
    timezone: str | None = None
    enabled: bool | None = None
    paused_until: dt.datetime | None = Field(None, description=PAUSED_UNTIL)
    routing: str | None = None
    grace_minutes: int | None = None
    always_run: bool | None = None
    finish_first: bool | None = None
    close_when_finished: bool | None = Field(None, description=CLOSES)
    close_previous: bool | None = Field(None, description=CLOSES_PREVIOUS)
    notify: list[str] | None = None
    report_to_chat: bool | None = Field(None, description=(
        "false stops its runs posting to the chat it was set up in. It cannot be turned on here."))
    cli: cli_vocab.CliOrDefault | None = None
    checks: Any = Field(None, description=NO_CHECKS)

    _no_checks = field_validator("checks", mode="before")(_refuse_checks)

    @field_validator("cron")
    @classmethod
    def _check_cron(cls, v: str | None) -> str | None:
        return validate_cron(v) if v is not None else v

    @field_validator("timezone")
    @classmethod
    def _check_tz(cls, v: str | None) -> str | None:
        return validate_timezone(v) if v is not None else v


class ScheduleOut(Schema):
    id: int
    agent_slug: str
    name: str
    prompt: str
    # A plain job's name and repo (both blank for an ordinary schedule).
    job: str = ""
    job_repo: str = ""
    cron: str
    # Set for a one-off: it fires once, at this instant, then `enabled` goes false.
    # `cron` is then derived from it and is shown only for runner compatibility.
    run_once_at: dt.datetime | None = None
    timezone: str
    enabled: bool
    # Set only while it is paused: null once the instant has passed.
    paused_until: dt.datetime | None = None
    routing: str
    grace_minutes: int
    always_run: bool = False
    # A slot due while the last run is still going starts nothing, instead of stopping it.
    finish_first: bool = False
    # Whether each run's session closes itself when finished; null: canopy decides.
    close_when_finished: bool | None = None
    # A new run closes the earlier runs' sessions that are over.
    close_previous: bool = False
    notify: list[str]
    # Each run may post one result to the chat it was set up in.
    report_to_chat: bool = False
    # The agent CLI its turns run on; "" = the agent's default.
    cli: str = ""
    last_slot: dt.datetime | None = None
    # The anchor the runner MUST pass as due_slot(after=...). Server-computed as
    # `last_slot or created_at` so the runner cannot get the fallback wrong.
    # Without it a fresh schedule (last_slot=None) fires once for the slot BEFORE
    # it existed — a schedule created Wednesday would immediately owe last
    # Friday's report. See the runner-side section.
    fire_after: dt.datetime
    next_runs: list[dt.datetime] = []
    last_status: str = ""
    # Why a job's last slot didn't run, when that's known ("" otherwise).
    missed_reason: str = ""
    created_by_email: str | None = None  # who set it up (null for pre-attribution rows)
    created_via_agent: str | None = None  # the agent that set it up for them, in their turn
    # The one finding whose fix its turns check.
    checks: ChecksIn | None = None
    # Only on the answer to creating or changing one: what whoever did it should know now ("" = nothing).
    notice: str = ""
    created_at: dt.datetime
    updated_at: dt.datetime


# ---- triggers: every kind


class JobAccess(Schema):
    """What a plain job may do on canopy while it runs, and nothing else. Empty: nothing."""

    read_mail: list[str] = Field(default=[], max_length=20, description=(
        "Read the mail threads of these addresses of the agent's own (canopy-hosted)."))
    run_now: list[int] = Field(default=[], max_length=20, description=(
        "Press Run now on these schedules of the agent, by id, switched on or off. Not a job's."))


class TriggerScheduleChoice(Schema):
    id: int
    name: str


class OwnRulesOut(Schema):
    """What a new trigger that names no `turn_mode` does now, per kind."""

    cron: Literal["manual", "auto"]
    inbound_mail: Literal["manual", "auto"]
    mailbox: Literal["manual", "auto"]


class TriggerChoicesOut(Schema):
    """What a trigger's form offers: the agent's canopy-hosted addresses, and the schedules a job may start."""

    addresses: list[str]
    # Of those, the ones that have a mailbox trigger already: an address has one.
    addresses_in_use: list[str]
    schedules: list[TriggerScheduleChoice]
    own_rules: OwnRulesOut


MAILBOX_ADDRESS = ("mailbox: one of the agent's own canopy-hosted addresses. New mail to it, whoever wrote it, starts "
                   "a turn with this trigger's prompt instead of the sender's own.")
DAILY_LIMIT = "mailbox: the most turns it starts in 24 hours. Mail over it waits for the next one."


class TriggerIn(Schema):
    """Create a trigger. `cron` (default): exactly one of `cron` / `run_once_at`, and
    a prompt. `inbound_mail`: `sender_address` (+ optional `subject_pattern`); its
    prompt is optional and, when set, leads the mail turn's own prompt. `mailbox`:
    `mailbox_address` and a prompt."""

    kind: Literal["cron", "inbound_mail", "mailbox"] = "cron"
    name: str
    prompt: str = ""
    # A cron trigger's plain job instead of a prompt (see ScheduleIn).
    job: str = ""
    job_repo: str = ""
    job_access: JobAccess = JobAccess()
    cron: str | None = None
    run_once_at: dt.datetime | None = None
    timezone: str = "UTC"
    sender_address: str = ""
    subject_pattern: str = ""
    mailbox_address: str = Field("", max_length=320, description=MAILBOX_ADDRESS)
    daily_limit: int = Field(5, ge=1, le=100, description=DAILY_LIMIT)
    # "" = the agent's routing decides (bounded by you); manual | auto (agent admin).
    turn_mode: Literal["", "manual", "auto"] = ""
    # inbound_mail: minutes a thread stays quiet after a turn on it before further
    # mail starts another (that turn carries every message since). 0 = immediately.
    # mailbox: minutes to gather mail, from the first message waiting, into one turn.
    mail_quiet_minutes: int = Field(30, ge=0, le=1440)
    enabled: bool = True
    paused_until: dt.datetime | None = Field(None, description=PAUSED_UNTIL)
    routing: str = "prefer_local"
    grace_minutes: int = 120
    always_run: bool = False
    # A slot due while the last run is still going starts nothing, instead of stopping it.
    finish_first: bool = False
    close_when_finished: bool | None = Field(None, description=CLOSES)
    close_previous: bool = Field(False, description=CLOSES_PREVIOUS)
    notify: list[str] = ["inbox"]
    report_to_chat: bool = Field(False, description=REPORT_TO_CHAT)
    cli: cli_vocab.CliOrDefault = ""
    checks: Any = Field(None, description=NO_CHECKS)

    _no_checks = field_validator("checks", mode="before")(_refuse_checks)

    @field_validator("cron")
    @classmethod
    def _check_cron(cls, v: str | None) -> str | None:
        return validate_cron(v) if v else None

    @field_validator("timezone")
    @classmethod
    def _check_tz(cls, v: str) -> str:
        return validate_timezone(v)

    @field_validator("name")
    @classmethod
    def _non_blank(cls, v: str) -> str:
        if not (v or "").strip():
            raise ValueError("must not be blank")
        return v.strip()

    @model_validator(mode="after")
    def _shape(self):
        if self.kind == "cron":
            if bool(self.cron) == bool(self.run_once_at):
                raise ValueError("a cron trigger needs exactly one of cron (recurring) or "
                                 "run_once_at (one-off)")
            if not self.prompt.strip() and not (self.job or self.job_repo):
                raise ValueError("a cron trigger needs a prompt")
        elif self.kind == "inbound_mail" and not self.sender_address.strip():
            raise ValueError("an inbound_mail trigger needs a sender_address")
        elif self.kind == "mailbox" and not (self.mailbox_address.strip() and self.prompt.strip()):
            raise ValueError("a mailbox trigger needs a mailbox_address and a prompt")
        return self


class TriggerPatch(SchedulePatch):
    """Partial update of any trigger. Its kind is fixed once made: naming a
    different one is refused (422) rather than ignored."""

    kind: Literal["cron", "inbound_mail", "mailbox"] | None = None
    job_access: JobAccess | None = None
    mailbox_address: str | None = Field(None, max_length=320, description=MAILBOX_ADDRESS)
    daily_limit: int | None = Field(None, ge=1, le=100, description=DAILY_LIMIT)
    sender_address: str | None = None
    subject_pattern: str | None = None
    turn_mode: Literal["", "manual", "auto"] | None = None
    mail_quiet_minutes: int | None = Field(None, ge=0, le=1440)


class TriggerOut(ScheduleOut):
    kind: str
    # inbound_mail: the bound sender and the subject regex it must match.
    sender_address: str = ""
    subject_pattern: str = ""
    turn_mode: str = ""
    mail_quiet_minutes: int = 30
    mailbox_address: str = ""
    daily_limit: int = 5
    # mailbox: turns it started in the last 24 hours, and messages waiting for the next one.
    turns_today: int = 0
    mail_waiting: int = 0
    # mailbox: when its limit allows another turn (null while it does), and about when its waiting mail
    # starts one (null when none waits, or nothing but new mail or a person will start it).
    limit_until: dt.datetime | None = None
    next_turn_at: dt.datetime | None = None
    job_access: JobAccess = JobAccess()
    # The same in plain words, one sentence each.
    job_may: list[str] = []
    # What its next turn does, `manual` (asks a person first) or `auto`, and what it would do with
    # `turn_mode` "". Both "" for a plain job, which runs no agent, and a schedule another app fires.
    next_mode: Literal["", "manual", "auto"] = ""
    own_rules_mode: Literal["", "manual", "auto"] = ""
    # Why this trigger may not fire now (its creator lost the right to it), or null.
    stopped: str | None = None
    updated_by_email: str | None = None


class ScheduledFireOut(Schema):
    schedule: ScheduleOut
    workspace_slug: str | None = None
    fires: list[dt.datetime]


class ScheduleWeekOut(Schema):
    start: dt.datetime
    items: list[ScheduledFireOut]


class SchedulePreviewIn(Schema):
    """Preview a cron the user is still typing — no row exists yet."""

    cron: str
    timezone: str = "UTC"

    @field_validator("cron")
    @classmethod
    def _check_cron(cls, v: str) -> str:
        return validate_cron(v)

    @field_validator("timezone")
    @classmethod
    def _check_tz(cls, v: str) -> str:
        return validate_timezone(v)


class SchedulePreviewOut(Schema):
    next_runs: list[dt.datetime]


class ScheduleAnnouncedOut(Schema):
    """A project check-in's schedule fired (apps/huddles): canopy made a run. With
    a channel it announced it there and queued no turn — the lead confirms there
    first; without one the run's turn is queued (`status` "running"). Also the answer for a
    slot that needed no turn (`run_id` null)."""

    announced: bool = True
    run_id: int | None = None
    status: str = ""


class ScheduleFireIn(Schema):
    """The runner's report that a slot came due. The server re-derives nothing —
    but the slot is only honored as an idempotency anchor, never as a claim of
    authority: tenant scoping gates the route."""

    slot: dt.datetime


# ---------------------------------------------------------------------------
# Runner streams — the poll-fallback sync + live-event fan-out (SP3 Task 4)
# ---------------------------------------------------------------------------

"""A plain job's own, very limited canopy login.

A job runs a command from a repo's `main` with no model and no canopy login. An agent admin may give
ONE job (`AgentSchedule.job_access`) named permissions, and only these exist:

* `read_mail` — read the mail threads of these addresses of the agent's own (`apps/mail/job_mail_api.py`);
* `run_now` — press Run now on these schedules of the agent (`run_now`).

**It is no account.** The token signs nobody in: it is not a bearer credential, `request.user` stays
anonymous, and only the routes under `/api/job-access/` read it, each asking `holder` for its one
permission. So everything else is refused because it never hears of it, not by a list.

**It lives as long as the run.** The token names the job's turn, and is good only while that turn is
executing on the machine that collected it, still that very job, and its schedule still gives the access; so taking it away, or the
person who set the job up losing the right to (`triggers.refusal`), ends it at once. The box holding the turn
collects it (`api_job_access.turn_job_login`), scrubs it from the job's output, and hands it over as
`$CANOPY_JOB_TOKENS/canopy-login.json`.

Whoever can merge to that repo's `main` decides what the job does with it: that is what an admin
agrees to, and the form says so.
"""
from __future__ import annotations

import datetime as dt
import logging
from dataclasses import dataclass

from django.core import signing
from django.core.exceptions import ValidationError
from django.db import transaction

from apps.agents import mailbox

from . import schedule_hooks, triggers
from .models import AgentSchedule, Turn
from .routing import EXECUTING

logger = logging.getLogger(__name__)

HEADER = "X-Canopy-Job"
_META = "HTTP_X_CANOPY_JOB"
_SALT = "harness.job_access"
#: A job runs two hours at most; the turn's end is what ends the token.
_MAX_AGE = dt.timedelta(hours=6)
READ_MAIL, RUN_NOW = "read_mail", "run_now"


class Invalid(ValueError):
    """Asks for something that cannot be given."""


def shape(schedule: AgentSchedule) -> dict:
    held = schedule.job_access or {}
    return {READ_MAIL: list(held.get(READ_MAIL) or []), RUN_NOW: list(held.get(RUN_NOW) or [])}


def _target(agent_id, pk) -> AgentSchedule | None:
    """A schedule a job may start: one that runs the agent. Not a job, or one job's access would lead
    to another's; and not one another app announces (a check-in), which asks its people first."""
    row = AgentSchedule.objects.select_related("agent", "created_by").filter(
        pk=pk, agent_id=agent_id, kind=AgentSchedule.CRON, job="").first()
    return None if row is None or schedule_hooks.owns(row) else row


def startable(agent) -> list[dict]:
    """The agent's schedules a job may be allowed to start, for the form."""
    rows = AgentSchedule.objects.filter(agent=agent, kind=AgentSchedule.CRON, job="").order_by("name")
    return [{"id": r.pk, "name": r.name} for r in rows if not schedule_hooks.owns(r)]


def clean(asked, agent, *, own: AgentSchedule | None = None) -> dict:
    """The access as it is stored. Raises `Invalid` for an address or schedule not this agent's. What
    `own` already holds and is no longer there to give (a deleted schedule) is dropped instead: the
    form cannot show it to be unticked."""
    asked, held = asked or {}, shape(own) if own is not None else {READ_MAIL: [], RUN_NOW: []}
    if set(asked) - {READ_MAIL, RUN_NOW}:
        raise Invalid("a job can be given only read_mail and run_now")
    addresses = sorted({(a or "").strip().lower() for a in asked.get(READ_MAIL) or []})
    hosted = mailbox.hosted_addresses(agent)
    if missing := [a for a in addresses if a not in hosted and a not in held[READ_MAIL]]:
        raise Invalid(f"{missing[0]!r} is not one of {agent.slug}'s addresses that canopy hosts")
    addresses = [a for a in addresses if a in hosted]
    schedules = sorted(set(asked.get(RUN_NOW) or []))
    there = [pk for pk in schedules if (own is None or pk != own.pk) and _target(agent.pk, pk) is not None]
    for pk in schedules:
        if pk not in there and pk not in held[RUN_NOW]:
            raise Invalid(f"schedule {pk} is not one of {agent.slug}'s schedules that a job may start")
    return {k: v for k, v in ((READ_MAIL, addresses), (RUN_NOW, there)) if v}


def says(schedule: AgentSchedule) -> list[str]:
    """What the job may do, in plain words, for whoever gives it or looks at it."""
    held = shape(schedule)
    out = [f"Read all mail sent to and from {a}" for a in held[READ_MAIL]]
    if held[RUN_NOW]:
        names = dict(AgentSchedule.objects.filter(agent_id=schedule.agent_id, pk__in=held[RUN_NOW])
                     .values_list("pk", "name"))
        out += [f"Start “{names[pk]}”, even when it is switched off" for pk in held[RUN_NOW] if pk in names]
    return out


@dataclass(frozen=True)
class Holder:
    """A running job showing its token: what it is and what it may do now."""

    turn: Turn
    schedule: AgentSchedule

    @property
    def agent(self):
        return self.schedule.agent

    def may_read_mail(self, address: str) -> bool:
        """Named, and still the agent's: an address given to another agent since is that one's."""
        address = (address or "").strip().lower()
        return address in shape(self.schedule)[READ_MAIL] and address in mailbox.hosted_addresses(self.agent)

    def may_run_now(self, pk: int) -> bool:
        return pk in shape(self.schedule)[RUN_NOW]


def running(turn_id, *, runner_id=None) -> Holder | None:
    """The job `turn_id` is executing, with the access its schedule gives it now, or None."""
    turns = Turn.objects.filter(status__in=EXECUTING).exclude(job="")
    if runner_id is not None:
        turns = turns.filter(claimed_by=runner_id)
    try:
        turn = turns.filter(pk=turn_id).first()
    except (ValueError, TypeError, ValidationError):  # not a turn's id
        return None
    ref = turn.origin_ref if turn is not None and isinstance(turn.origin_ref, dict) else {}
    if not isinstance(ref.get("schedule_id"), int):
        return None
    schedule = (AgentSchedule.objects.select_related("agent", "created_by")
                .filter(pk=ref["schedule_id"], agent_id=turn.agent_id).first())
    # Nobody recorded as having set it up is nobody answering for it, though the job itself still runs.
    if (schedule is None or schedule.created_by_id is None or (schedule.job, schedule.job_repo) != (turn.job, turn.job_repo)
            or not any(shape(schedule).values()) or triggers.refusal(schedule) is not None):
        return None
    return Holder(turn, schedule)


def _claim(turn: Turn) -> str:
    """Which machine's run of the turn: one queued again and taken by another is not this one."""
    return f"{turn.claimed_by_id}@{turn.claimed_at.isoformat() if turn.claimed_at else ''}"


def token(holder: Holder) -> str:
    return signing.dumps({"t": str(holder.turn.pk), "c": _claim(holder.turn)}, salt=_SALT)


def holder(request) -> Holder | None:
    """The running job whose token `request` shows, or None."""
    try:
        said = signing.loads(request.META.get(_META, ""), salt=_SALT, max_age=_MAX_AGE)
    except signing.BadSignature:
        return None
    h = running(said.get("t"))
    return h if h is not None and _claim(h.turn) == said.get("c") else None


def run_now(h: Holder, pk: int) -> bool:
    """Press Run now for the job: True when it started a run. A run already waiting or going is left
    alone (a person's press replaces it; a check that comes every few minutes must not), and a job
    starts each schedule once per run of its own. Raises `triggers.TriggerRefused`, as for a person,
    and LookupError when the schedule is not there to start."""
    from . import schedule_turns  # noqa: PLC0415 — schedule_turns imports this package's models at load

    with transaction.atomic():
        AgentSchedule.objects.select_for_update().filter(pk=pk).first()
        target, now = _target(h.schedule.agent_id, pk), running(h.turn.pk)
        if target is None or now is None or not now.may_run_now(pk):   # taken away since it was asked
            raise LookupError(pk)
        occurrences = Turn.objects.filter(agent_id=target.agent_id, origin_ref__schedule_id=target.pk)
        if occurrences.filter(status__in=list(Turn.NON_TERMINAL)).exists() or Turn.keyed(
                schedule_turns.job_press_key(target, h.turn), Turn.scope_for(agent=target.agent)).exists():
            return False
        schedule_turns.run_schedule_now(target, by_job=h.turn)
    return True

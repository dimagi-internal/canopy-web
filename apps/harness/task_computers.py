"""A task that waits for a person's own computer, and starts there when they press Start.

Some work needs one machine: its owner's cloud sign-in, a file on it, an app. Pinning a turn to a laptop queues it, and
it then runs by itself at whatever moment the lid opens. Instead the TASK is put on the computer (`put`): it stays on
the board, and when the computer's runner is there it shows its owner a dialog with three answers. Start makes one turn
of the task's agent, pinned to that computer; Later and no answer ask again later.

- **Only the computer's owner puts work on it**, themself or through an agent in a turn they asked for. Nobody else can
  make a dialog appear on somebody's screen, or run anything there by editing the card afterwards: the words are kept as
  they stood (`TaskComputer.title`, `.brief`).
- **The turn has the authority of a schedule its owner set up**, no more: canopy's own turn, accountable to them
  (`initiator.system`), refused when they could not set up a schedule of that agent now. The press reaches canopy through
  the runner's login, so it is not proof of who pressed: it decides WHEN, never what may be done, and the turn's prompt
  says so. `turn_context` judges the turn again at its claim, as any.
- **While it is on a computer the task runs nowhere else** (`on_board_action`, which every board action that would start a
  turn goes through). Only that person starts or nudges it, in the same kept words. While it waits, a reply is a note.
  Once it was started, their reply goes to that computer; somebody else's answer or hand-back makes the computer ask
  again. A task that is being worked on already is not put on one.
- **Delivery is the row**, read in `/sync` (`owed`, the section `computer_tasks`); a runner too old to know the section
  shows nothing, and the card says it has not asked yet.
"""
from __future__ import annotations

import datetime as dt

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.agents import work
from apps.agents.holding import runner_may_hold_agent
from apps.agents.models import AgentTask
from apps.agents.services.projects import task_read_q
from apps.realtime import groups
from apps.workspaces.links import base_url

from . import initiator as who
from . import runner_sync, triggers, turn_asker
from .models import AgentSchedule, Runner, RunnerLeave, TaskComputer, Turn
from .routing_machine import serves_refusal
from .routing_orders import runner_tenant_slugs

#: The section of `/sync` that carries them.
SECTION = "computer_tasks"
START, LATER, NO_ANSWER, OPENED = "start", "later", "no_answer", "opened"
#: How long until the dialog comes back, by answer. `opened`: they are reading the card.
ASK_AGAIN = {LATER: dt.timedelta(hours=4), NO_ANSWER: dt.timedelta(hours=1), OPENED: dt.timedelta(hours=1)}
ASK_OPEN = "the task has a question open: answer it first"
GIVEN_AWAY = "the task was given to somebody else since: put it on the computer again"
#: How much of the card a turn's prompt holds.
BRIEF_MAX = 12000


class NotPut(Exception):
    """It may not go on, or start on, that computer; the message says why, for a person. `status` is the HTTP status."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def person_of(user):
    """(the person behind a request, the `OnBehalf` of the agent's turn it came from, or None). (None, None): no person."""
    asked = turn_asker.asked_by(user)
    if asked is not None:
        return asked.user, asked
    return (user, None) if turn_asker.is_person(user) else (None, None)


def open_on(task) -> TaskComputer | None:
    return (TaskComputer.objects.filter(task=task, ended_at=None)
            .select_related("runner", "person", "agent").first())


def _refusal(task: AgentTask, runner: Runner, person, *, answering: bool = False) -> str:
    """Why `task` may not wait for, or start on, `runner` for `person`, or "". Asked when it is put there and at every start.
    `answering`: the action in hand closes the question open on it."""
    if runner.kind != Runner.EMDASH or runner.status == Runner.RETIRED:
        return "only a person's own computer takes tasks this way"
    if runner.owner_id is None or runner.owner_id != person.pk:
        return "only the computer's owner may have work wait on it"
    if task.agent is None:
        return "the task has no agent to do it: assign it to one first"
    if task.recurrence is not None:
        return "the task recurs: put one of its instances on the computer"
    if task.job_schedule_id is not None or task.on_approve:
        return "the task starts work of its own when it is approved"
    if task.status not in AgentTask.LIVE_STATUSES:
        return f"the task is already {task.status}"
    if task.ask_is_open and not answering:
        return ASK_OPEN
    if not AgentTask.objects.filter(task_read_q(person), pk=task.pk).exists():
        return "the computer's owner may not read the task"
    if triggers.may_set_up(person, task.agent, kind=AgentSchedule.CRON) is not None:
        return f"the computer's owner may not direct {task.agent.slug}'s work"
    if not runner_may_hold_agent(runner, task.agent):
        return f"that computer may not run {task.agent.slug}: its owner is not one of the agent's admins"
    if task.agent.workspace_id not in runner_tenant_slugs(runner):
        return f"that computer takes no work from {task.agent.slug}'s workspace: enroll it there first"
    if RunnerLeave.objects.filter(runner=runner).exists():
        return "that computer is leaving canopy and takes no new work"
    return serves_refusal(runner, task.agent.slug)


def _brief(task: AgentTask) -> str:
    from .dispatch import _task_context  # noqa: PLC0415 — dispatch imports this module

    parts = [_task_context(task)]
    for label, value in (("Notes", task.notes), ("Done when", task.done_when)):
        if (value or "").strip():
            parts.append(f"{label}:\n{value.strip()}")
    return "\n\n".join(p for p in parts if p)


def _turns_on(task: AgentTask):
    """The turns at work on it, or waiting to: its board turns, and any dispatched or reported for it by its name."""
    named = {n for n in (task.key, task.ext_id) if n}
    live = Turn.objects.filter(status__in=Turn.NON_TERMINAL)
    ids = [pk for pk, refs in live.filter(agent=task.agent).exclude(task_ext_ids=[]).values_list("pk", "task_ext_ids")
           if named & set(refs or [])]
    return live.filter(Q(raised_from_task=task) | Q(pk__in=ids))


@transaction.atomic
def put(task: AgentTask, runner: Runner, *, person, asked=None) -> TaskComputer:
    """`task` waits for `runner`, as its words stand now. Again for the same one: with the words as they are now, asked at
    once. Raises NotPut."""
    task = AgentTask.objects.select_for_update(of=("self",)).select_related("agent", "project").get(pk=task.pk)
    if why := _refusal(task, runner, person):
        raise NotPut(422, why)
    brief = _brief(task)
    if len(brief) > BRIEF_MAX:   # never cut: what is lost would be its end, "Done when"
        raise NotPut(422, f"the task's text is too long to keep ({len(brief):,} characters, at most {BRIEF_MAX:,}): shorten it")
    busy = _turns_on(task)
    if asked is not None:   # the turn that found out it needs the computer, and hands it over
        busy = busy.exclude(pk=asked.turn.pk)
    if busy.exists():
        raise NotPut(409, "a turn is working on the task, or waits to: stop it or let it end first")
    before = open_on(task)
    if before is not None and before.person_id != person.pk:
        raise NotPut(409, f"it is on {before.runner.name}: only {before.person.email} can move it")
    if before is not None:
        _end(before)
    by_agent = asked.agent if asked is not None else None
    row = TaskComputer.objects.create(task=task, runner=runner, agent=task.agent, person=person, set_by_agent=by_agent,
                                      title=task.title, brief=brief)
    work.record_computer(task, before.runner.name if before else "", runner.name, by_user=person, by_agent=by_agent)
    if asked is not None:
        turn_asker.note(asked, f"put task {task.key} on their computer {runner.name}")
    _ring(runner)
    return row


@transaction.atomic
def take_off(task: AgentTask, *, person, asked=None, may_edit: bool = False) -> None:
    """The task no longer waits for a computer. Its person, or anybody who may edit the task: that only stops it."""
    AgentTask.objects.select_for_update(of=("self",)).get(pk=task.pk)   # before its row, as `put` and `answer`
    row = open_on(task)
    if row is None:
        return
    if not may_edit and (person is None or row.person_id != person.pk):
        raise NotPut(403, f"only {row.person.email}, or an editor of the task, can take it off {row.runner.name}")
    _end(row)
    work.record_computer(task, row.runner.name, "", by_user=person, by_agent=asked.agent if asked is not None else None)
    _ring(row.runner)


def finished(task: AgentTask, *, by_user=None, by_agent=None) -> None:
    """The task is done or declined (`work.record_changes`): its computer has nothing to wait for, also if it is reopened."""
    row = open_on(task)
    if row is not None:
        _end(row)
        work.record_computer(task, row.runner.name, "", by_user=by_user, by_agent=by_agent)
        _ring(row.runner)


def _end(row: TaskComputer) -> None:
    row.ended_at = timezone.now()
    row.save(update_fields=["ended_at"])


def _ring(runner: Runner) -> None:
    runner_sync.bump(runner)
    transaction.on_commit(lambda: groups.publish(groups.runner_group(runner.pk), {"type": "runner.wake"}))


# -- the computer's side -----------------------------------------------------------

def owed(runner: Runner) -> list[dict]:
    """What this computer asks its owner now (`/sync`), oldest first: only what Start would start."""
    if runner.kind != Runner.EMDASH or runner.owner_id is None or runner.paused:
        return []
    now = timezone.now()
    rows = (TaskComputer.objects.filter(runner=runner, person_id=runner.owner_id, ended_at=None, started_at=None,
                                        ask_at__lte=now, task__status__in=AgentTask.LIVE_STATUSES)
            .exclude(task__snoozed_until__gt=now)
            .select_related("task__agent", "task__project", "agent", "person", "turn").order_by("created_at"))
    return [{"id": str(r.pk), "key": r.task.key, "title": r.title, "agent": r.agent.display_name,
             "url": base_url() + r.task.url, "put_at": r.created_at}
            for r in rows if not (_at_work(r, r.task) or _start_refusal(r, r.task, runner))]


@transaction.atomic
def answer(runner: Runner, row_id, said: str) -> TaskComputer | None:
    """What the owner said in the dialog on `runner`. None: no such task here. Only a waiting one takes it, so a second
    Start starts nothing. Raises nothing for a Start that is refused: `problem` says why, and it is asked again later."""
    task_id = TaskComputer.objects.filter(pk=row_id, runner=runner).values_list("task_id", flat=True).first()
    if task_id is None:
        return None
    # The task first, then its row: the order of `put` and of an action on the board.
    task = AgentTask.objects.select_for_update(of=("self",)).select_related("agent", "project").get(pk=task_id)
    row = (TaskComputer.objects.select_for_update(of=("self",)).select_related("runner", "person", "agent")
           .get(pk=row_id))
    if row.ended_at is not None:
        row.problem = "it was taken off this computer"   # said to them, not kept
        return row
    if row.started_at is not None:
        return row
    now = timezone.now()
    row.asked_at, row.problem = now, ""
    if said == START:
        row.problem = (_at_work(row, task) or _start_refusal(row, task, runner))[:300]
        if not row.problem:
            turn = _start(row, task, who.system(via=f"task-computer:{task.key}", accountable=row.person))
            if row.started_at is not None:
                _in_progress(row, task, now)
                return row
            row.problem = (turn.result_note or "canopy did not let that turn run")[:300]
        said = LATER
    row.ask_at = now + ASK_AGAIN[said]
    row.save(update_fields=["asked_at", "problem", "ask_at"])
    return row


def _at_work(row: TaskComputer, task: AgentTask) -> str:
    """A turn already works on it: one here whose task somebody's answer reopened, or one that hands it over just now."""
    return "it is still being worked on: this computer asks again when that turn has ended" if _turns_on(task).exists() else ""


def _start_refusal(row: TaskComputer, task: AgentTask, runner: Runner, *, answering: bool = False) -> str:
    if not turn_asker.is_person(row.person):
        return "whoever put it here has no account any more"
    if task.agent_id != row.agent_id:
        return GIVEN_AWAY
    return _refusal(task, runner, row.person, answering=answering)


def _start(row: TaskComputer, task: AgentTask, initiator, *, kind: str = "", words: str = "", by: str = "") -> Turn:
    """The one way a turn of a task on a computer is made: its kept words, pinned to that computer, and what its person
    said on the card (`kind`, `words`), "" from the dialog. A turn a rule refused at once has not started it."""
    from .dispatch import _TASK_LABELS, _with_reply, stamp_dispatched  # noqa: PLC0415 — dispatch imports agents' services, which import this
    from .services import enqueue_turn  # noqa: PLC0415 — as above
    from .session_ownership import own  # noqa: PLC0415 — as above

    row.starts += 1
    once = f"task-computer-{row.pk}-{row.starts}"
    prompt = stamp_dispatched(_prompt(row, task, _said(task, kind, by)), sender=row.agent.slug)
    turn, _created = enqueue_turn(
        agent=row.agent, origin=Turn.ORIGIN_API, idempotency_key=once,
        prompt=_with_reply(prompt, words, by, label=_TASK_LABELS.get(kind, "NOTE FROM")),
        origin_ref={"task_title": row.title, "task": task.ref, "task_key": task.key, "trigger": "task_computer"},
        pinned_runner=row.runner, initiator=initiator, ownership=own(row.agent))
    if turn.raised_from_task_id is None:
        turn.raised_from_task = task
        turn.save(update_fields=["raised_from_task"])
    row.turn, row.problem = turn, ""
    row.started_at = None if turn.status in Turn.TERMINAL else timezone.now()
    row.asked_at = row.asked_at or row.started_at
    row.save(update_fields=["started_at", "turn", "problem", "asked_at", "starts"])
    return turn


def _in_progress(row: TaskComputer, task: AgentTask, now) -> None:
    before = work.snapshot(task)
    task.status, task.reported_at, task.dispatched_at, task.snoozed_until = AgentTask.IN_PROGRESS, now, now, None
    task.save(update_fields=["status", "reported_at", "dispatched_at", "snoozed_until", "updated_at"])
    work.record_changes(task, before, by_user=row.person)


def _said(task: AgentTask, kind: str, by: str) -> str:
    """What its person did on the card to start it, with the question or ask they had in front of them."""
    ask = f"\n\n{task.ask_body.strip()}\n\n" if task.ask_is_open and (task.ask_body or "").strip() else " "
    if kind == "approve" and task.ask_is_open:
        return f"{by} approved what the card asked:{ask}That is approved: do not ask for it again.".strip()
    if kind == "answer":
        return f"{by} answered the question on the card:{ask}Their answer is at the end."
    if kind == "handback":
        return (f"{by} says they did their part of it:{ask}Check that it really landed, then carry on. Do not ask them again "
                "for what they say they did.")
    if kind == "reply":
        return f"{by} left the note at the end. Do not restart work it does not ask for."
    return ""


def _prompt(row: TaskComputer, task: AgentTask, said: str) -> str:
    name, person = row.runner.name, row.person.email
    return "\n\n".join(p for p in (
        f"Work task {task.key}: {row.title}",
        f"{person} put this task on their own computer, {name}, because it has to be done there, and it was just started: "
        "this turn runs on that computer.",
        said,
        "The task, as it stood when they put it here:\n" + row.brief if row.brief else "",
        "Do what is written above. If the card says something else now, somebody changed it since: ask before you follow "
        "the change. Starting it says when, not what: by itself it approves nothing that needs their own yes and is not already "
        f"theirs in the words above. {person} is probably at this computer, so ask for that here, in this session, and wait.",
        ("It was started here before: see on the card what came of it. " if row.starts > 1 else "")
        + "Read what was written on the card since they put it here: notes and answers may matter to it.",
        f"Report on the task when you stop: update {task.key} (status, next_action, notes) so the board shows where it "
        "stands.") if p)


# -- the board's side --------------------------------------------------------------

def on_board_action(row: TaskComputer, task: AgentTask, *, kind: str, by_user, words: str, by: str, initiator) -> Turn | None:
    """What a board action that would start `task`'s agent does while `row` holds it on a computer; `task` is locked.
    `kind` is `dispatch.TASK_TRIGGERS`', `by_user` None for anybody but a person acting themself. Raises NotPut for a
    start or a nudge that may not happen."""
    theirs = by_user is not None and getattr(by_user, "pk", None) == row.person_id
    starts = kind in ("approve", "nudge")
    if starts and not theirs:
        raise NotPut(409, f"it is for {row.person.email}'s computer {row.runner.name}: only they start it there. Take it "
                          "off the computer to have it done elsewhere")
    if not starts and row.started_at is None:
        return None
    if not theirs:
        if kind != "reply":   # an answer, or their part done: the work can go on, once its person starts it again
            row.started_at, row.ask_at, row.problem = None, timezone.now(), ""
            row.save(update_fields=["started_at", "ask_at", "problem"])
            _ring(row.runner)
        return None
    if starts and not words and row.turn_id and row.turn.status in (Turn.QUEUED, Turn.CLAIMED):
        row.started_at = row.started_at or timezone.now()
        row.save(update_fields=["started_at"])
        return row.turn   # pressed twice
    if why := _start_refusal(row, task, row.runner, answering=kind != "reply"):
        if starts:
            raise NotPut(409, why)
        return None
    turn = _start(row, task, initiator, kind=kind, words=words, by=by)
    if row.started_at is None and starts:
        raise NotPut(409, turn.result_note or "canopy did not let that turn run")
    return turn


def stalled(row: TaskComputer, task: AgentTask) -> str:
    """Why it does not start, as its readers are told: what is known without a query, so a list may ask it of each row."""
    if row.started_at is not None:
        return ""
    if row.runner.status == Runner.RETIRED:
        return "that computer is no longer in canopy: take it off, or put it on another"
    if row.runner.owner_id != row.person_id:
        return "that computer has another owner now: take it off, or put it on another"
    if task.agent_id != row.agent_id:
        return GIVEN_AWAY
    if task.ask_is_open:
        return ASK_OPEN
    if row.runner.paused:
        return "that computer is paused"
    if row.problem:
        return row.problem
    if task.title != row.title or (task.next_action or "").strip() not in row.brief:
        return "the card has changed since, and the computer still has the words from before: put it there again to use the new ones"
    return ""


def out(row: TaskComputer, task: AgentTask) -> dict:
    """What a reader of the task is told about its computer."""
    return {"runner_id": row.runner_id, "name": row.runner.name, "person_email": row.person.email,
            "state": "started" if row.started_at else "waiting", "since": row.created_at, "asked_at": row.asked_at,
            "ask_at": row.ask_at, "problem": stalled(row, task)}

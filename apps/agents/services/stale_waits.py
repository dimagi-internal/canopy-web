"""A card nobody answered goes back to its agent.

An agent's card that has waited on a person for `AgentTask.WAIT_AGING` with nothing
reported since is a question that did not land: already done, no longer true, or not
clear enough to answer. Leaving it in front of them makes the whole list one to skip.
So canopy ends the wait, puts a `lapsed` row on the agent's queue (`pending_actions`),
and starts one turn for the agent's whole batch: check it, then ask once more, go on
without them, or close it. **Silence is never a yes**: nothing is approved, no
`on_approve` runs, and the turn says so.

Left with the person, because only they can end it:
* a card in a personal project (the agent's turn may be read by people who may not read it),
* a card with `on_approve` (their yes runs something already written), and
* one canopy itself parked (`origin_ref.kind`: a rejected message, a proposed project,
  a failed schedule), whose own code ends it.

Cost: at most one turn per agent per `EVERY`, `BATCH` cards in it, and `AGENTS` agents
per tick, so the first run over an old board spreads out.
"""
from __future__ import annotations

import datetime as dt

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.db.models.functions import Coalesce
from django.utils import timezone

from apps.harness import initiator as who
from apps.harness.models import Turn
from apps.harness.services import enqueue_turn
from apps.harness.session_ownership import own

from .. import work
from ..models import Agent, AgentTask, AgentTaskAction
from .projects import task_read_q

VIA = "stale-wait"
EVERY = dt.timedelta(hours=24)
BATCH, AGENTS = 10, 5


def unanswered(now=None):
    """Agents' open cards whose wait on a person has gone stale."""
    now = now or timezone.now()
    return (AgentTask.objects
            .filter(status__in=AgentTask.LIVE_STATUSES, agent__isnull=False, waiting_on_user__isnull=False,
                    recurrence__isnull=True, on_approve=[])
            .filter(task_read_q(None))  # nobody's: never a personal project's, whose turn others may read
            .filter(Q(snoozed_until__isnull=True) | Q(snoozed_until__lte=now))
            .annotate(_said=Coalesce("reported_at", "created_at"))
            .filter(_said__lt=now - AgentTask.WAIT_AGING)
            .order_by("_said", "pk"))


def return_unanswered(now=None) -> list[Turn]:
    if not settings.CANOPY_RETURN_STALE_WAITS:
        return []
    now = now or timezone.now()
    cards: dict[int, list[int]] = {}
    for pk, agent_id, ref in unanswered(now).values_list("pk", "agent_id", "origin_ref"):
        if not (ref or {}).get("kind"):
            cards.setdefault(agent_id, []).append(pk)
    turns: list[Turn] = []
    for agent in Agent.objects.filter(pk__in=cards).select_related("workspace", "owner").order_by("pk"):
        if len(turns) == AGENTS:
            break
        turn = _give_back(agent, cards[agent.pk][:BATCH], now)
        if turn is not None:
            turns.append(turn)
    return turns


@transaction.atomic
def _give_back(agent: Agent, pks: list[int], now) -> Turn | None:
    # Two web processes ticking at once must not both see "no turn yet".
    Agent.objects.select_for_update().filter(pk=agent.pk).first()
    mine = Turn.objects.filter(agent=agent, initiator_kind=who.SYSTEM, initiator_via=VIA)
    if mine.filter(created_at__gt=now - EVERY).exists() or mine.filter(status=Turn.QUEUED).exists():
        return None
    # Read again under the lock: they may have answered since.
    tasks = list(unanswered(now).filter(pk__in=pks).select_for_update(of=("self",)))
    if not tasks:
        return None
    lines = [_end_wait(task, now) for task in tasks]
    once = f"{VIA}:{agent.pk}:{now:%Y%m%d%H%M}"
    turn, _created = enqueue_turn(
        agent=agent, origin=Turn.ORIGIN_API, idempotency_key=once,
        prompt=prompt(lines),
        origin_ref={"tasks": [t.key for t in tasks],
                    "session_title": f"{len(tasks)} unanswered task{'s' if len(tasks) > 1 else ''}"},
        initiator=who.system(via=VIA, accountable=agent.owner),
        ownership=own(agent))
    return turn


def _end_wait(task: AgentTask, now) -> str:
    before = work.snapshot(task)
    person, asked = task.waiting_on_user.email, (task.ask_body if task.ask_is_open else "") or task.next_action
    days = (now - task._said).days
    task.waiting_on_user = None
    # Not merely closed: a late yes on the card must still work, and an answered-looking
    # ask refuses one. The words stay in the action below.
    task.ask_kind, task.ask_body, task.ask_closed_at = AgentTask.ASK_NONE, "", None
    task.waits_lapsed += 1
    task.save()
    row = AgentTaskAction.objects.create(
        agent=task.agent, task=task, action=AgentTaskAction.LAPSED, by="canopy", status=AgentTaskAction.PENDING,
        comment=f"{person} did not answer in {days} days. It asked: {asked or 'nothing specific'}")
    work.record_action(task, row)
    work.record_changes(task, before)
    again = " Asked before with no answer: do not ask a third time." if task.waits_lapsed > 1 else ""
    return f"- {task.key}: {task.title}\n  Waited {days} days on {person} for: {asked or 'nothing specific'}.{again}"


def prompt(lines: list[str]) -> str:
    return f"""Nobody answered these {len(lines)} task(s) of yours, so canopy took them off the person's list and gave them back to you.

{chr(10).join(lines)}

No answer is not a yes. Do not do anything you were asking permission for.

For each one, first check the live state: it may be done already, or no longer matter. Then do exactly one of these:
- Close it, if it is done, out of date, or not worth asking about again. Say why in its notes.
- Go on without them, if you can find the answer yourself or a safe default will do.
- Ask once more, only if it still matters and only they can answer: set `waiting_on_email` and an `ask_body` they can answer in one line, saying what happens if they do not. Improve the question; do not repeat it.

Mark each task's `lapsed` action applied when you are done with it. Do not send a separate message about these tasks."""

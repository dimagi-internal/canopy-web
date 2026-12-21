"""How fresh a board card's own account of itself is.

A card is only as current as its last writer. Work for it runs in turns that may
never write back, and the person it waits on may do their part somewhere canopy
cannot see. `annotate_linked_work` caches, for a page of cards, when the newest
turn for each one last ran, so `AgentTask.stale_reason` can say "work ran after
this card was last reported on" without a query per row.

A turn is work for a card when it was raised from it (`Turn.raised_from_task`) or
when it names the card's ref in `Turn.task_ext_ids` (a dispatch for the card, or
the agent's own report of what it touched) and runs as that card's agent.
"""

from __future__ import annotations

from django.db.models import Max
from django.db.models.functions import Coalesce

from apps.harness.models import Turn

from ..models import AgentTask


def _live(t) -> bool:
    return t.status not in (AgentTask.DONE, AgentTask.DECLINED)


def _by_ref(tasks) -> dict:
    """{task pk: newest run} for turns naming a live card's ref, as one of its agents."""
    live = [t for t in tasks if _live(t) and (t.agent_id or t.created_by_agent_id)]
    if not live:
        return {}
    want: dict[tuple[int, str], list[int]] = {}
    for t in live:
        for agent_id in {t.agent_id, t.created_by_agent_id} - {None}:
            for ref in {t.ext_id, t.key} - {"", None}:
                want.setdefault((agent_id, ref.lower()), []).append(t.pk)
    # Only work after a card's last report can make it stale, so nothing older is read.
    floor = min(t.reported_at or t.created_at for t in live)
    rows = (Turn.objects.filter(agent_id__in={a for a, _ in want}, created_at__gte=floor)
            .exclude(task_ext_ids=[])
            .annotate(at=Coalesce("finished_at", "created_at"))
            .values_list("agent_id", "task_ext_ids", "at"))
    found: dict = {}
    for agent_id, refs, at in rows:
        for ref in refs or []:
            for pk in want.get((agent_id, str(ref).lower()), ()):
                if found.get(pk) is None or at > found[pk]:
                    found[pk] = at
    return found


def annotate_linked_work(tasks) -> list[AgentTask]:
    """Cache `linked_work_at` on every task in `tasks`, in two queries."""
    tasks = list(tasks)
    ids = [t.pk for t in tasks if t.pk is not None]
    if not ids:
        return tasks
    at = dict(Turn.objects.filter(raised_from_task_id__in=ids)
              .values("raised_from_task_id")
              .annotate(at=Max(Coalesce("finished_at", "created_at")))
              .values_list("raised_from_task_id", "at"))
    for pk, when in _by_ref(tasks).items():
        if at.get(pk) is None or when > at[pk]:
            at[pk] = when
    for t in tasks:
        t._linked_work_at = at.get(t.pk)
    return tasks

"""A task that waits for the caller's own computer (`task_computers`): on their list until it starts or is taken off."""
from __future__ import annotations

from apps.agents.models import AgentTask
from apps.agents.services.projects import task_read_q
from apps.attention.types import YOUR_MOVE, AttentionRow

from .models import TaskComputer
from .task_computers import stalled

LIMIT = 100


def items(request, *, slugs: set[str]) -> list[AttentionRow]:
    user = request.user
    rows = (TaskComputer.objects.filter(person=user, runner__owner=user, ended_at=None, started_at=None,
                                        task__workspace_id__in=slugs, task__status__in=AgentTask.LIVE_STATUSES)
            .filter(task_read_q(user, "task__")).select_related("task", "runner", "agent").order_by("-created_at")[:LIMIT])
    return [AttentionRow(
        key=f"computer_task:{r.pk}",
        kind="computer_task",
        state=YOUR_MOVE,
        reason=f"Waits for your computer {r.runner.name}",
        title=r.title,
        body=(f"It has not started: {why}." if (why := stalled(r, r.task)) else
              f"{r.agent.display_name} does it on {r.runner.name}. That computer asks you to start it when it is on."),
        workspace=r.task.workspace_id,
        url=r.task.url,
        last_activity_at=r.created_at,
        agent_slug=r.agent.slug,
        actions=("open",),
        target={"task": r.task.key},
    ) for r in rows]

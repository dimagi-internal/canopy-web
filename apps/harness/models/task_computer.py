from __future__ import annotations

import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone

from .runner import Runner


class TaskComputer(models.Model):
    """A board task that is to be done on ONE person's own computer (`task_computers`).

    It waits until that computer's runner is there, which shows its owner a dialog; Start makes the turn, pinned to
    it. `title` and `brief` are the task's words as they stood when it was put there: what the dialog and the turn say,
    whatever anybody writes on the card afterwards. Open while `ended_at` is null, one at a time per task."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    task = models.ForeignKey("agents.AgentTask", on_delete=models.CASCADE, related_name="computers")
    runner = models.ForeignKey(Runner, on_delete=models.CASCADE, related_name="tasks_here")
    #: The task's agent when it was put here. Another assignee since: it does not start.
    agent = models.ForeignKey("agents.Agent", on_delete=models.CASCADE, related_name="+")
    #: Whose computer it is, who put it there (themself, or an agent in their turn), and whose authority its turn has.
    person = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    set_by_agent = models.ForeignKey("agents.Agent", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    title = models.CharField(max_length=300)
    brief = models.TextField(blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now)
    #: The dialog is not shown before this.
    ask_at = models.DateTimeField(default=timezone.now)
    #: When the computer last said it showed the dialog.
    asked_at = models.DateTimeField(null=True, blank=True)
    #: Why the last Start did not start it, in words for the person.
    problem = models.CharField(max_length=300, blank=True, default="")
    started_at = models.DateTimeField(null=True, blank=True)
    turn = models.ForeignKey("harness.Turn", null=True, blank=True, on_delete=models.SET_NULL, related_name="+")
    #: How often it was started here.
    starts = models.PositiveSmallIntegerField(default=0)
    ended_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["task"], condition=models.Q(ended_at__isnull=True),
                                               name="one_open_computer_per_task")]
        indexes = [models.Index(fields=["runner", "ask_at"], condition=models.Q(ended_at__isnull=True, started_at__isnull=True),
                                name="task_computer_waiting")]

    def __str__(self) -> str:  # pragma: no cover
        return f"{self.task_id} on {self.runner_id}"

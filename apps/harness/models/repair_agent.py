"""The agent that looks into an organisation's failed work."""
from __future__ import annotations

from django.conf import settings
from django.db import models


class RepairAgent(models.Model):
    """The agent an organisation's admin named to look into its failures (`apps/harness/repair_agent.py`).

    One row per organisation (its top workspace). No row: nobody was named, and a failure there
    starts nothing. There is no default agent: one organisation's failures never go to another's."""

    workspace = models.OneToOneField("workspaces.Workspace", on_delete=models.CASCADE, primary_key=True,
                                     related_name="repair_agent")
    agent = models.ForeignKey("agents.Agent", on_delete=models.CASCADE, related_name="+")
    set_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                               related_name="+")
    set_at = models.DateTimeField(auto_now=True)

    def __str__(self) -> str:  # pragma: no cover
        return f"{self.workspace_id}: {self.agent_id}"

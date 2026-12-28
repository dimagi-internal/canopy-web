"""The agent an organisation named to look into its failures, in a test's world."""
from __future__ import annotations

from apps.harness.models import RepairAgent


def looks_into_failures(agent, *, command: bool = True):
    """`agent` is the one its workspace named; `command`: it has a `debug-failure` command of its own."""
    RepairAgent.objects.update_or_create(workspace=agent.workspace, defaults={"agent": agent})
    if command:
        agent.skills.get_or_create(name="debug-failure")
    return agent

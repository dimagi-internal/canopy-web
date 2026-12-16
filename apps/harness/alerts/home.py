"""Which workspace a runner's alert lives in.

`Alert.workspace` is NOT NULL: it is the tenancy boundary for who may see the alert. A
runner paired before the API always assigned one (or by an owner with no unambiguous
default) has `workspace_id` NULL, and its alerts used to fall back to an email of their
own. They live instead in a workspace its OWNER belongs to: who sees an alert is still
whoever its source offers an action (`alerts.visible_actions`), and on such a runner that
is its owner and runner admins (`runners.can_administer_runner`), never the workspace's
other members — the workspace only gives the row somewhere to be.
"""
from __future__ import annotations

from apps.workspaces.models import WorkspaceMembership


def workspace_of(runner) -> str | None:
    """The runner's own workspace, else its owner's first non-guest membership (by slug,
    so the choice is stable from tick to tick), else None — an owner who belongs nowhere
    could not open an alert anyway."""
    if runner.workspace_id:
        return runner.workspace_id
    if runner.owner_id is None:
        return None
    return (WorkspaceMembership.objects.filter(user_id=runner.owner_id)
            .exclude(role=WorkspaceMembership.GUEST).order_by("workspace_id")
            .values_list("workspace_id", flat=True).first())

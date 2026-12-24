"""Who may look after a runner fleet besides its owner (`RunnerFleetAdmin`).

A fleet's machines are replaced daily, so a grant on one of its runners does not last; this
one is on the fleet. An admin reads its machines, its report (every change of size and why)
and its replacements, and may replace a machine or stop that. Its size, rotation, keys,
approvals, account list and retirement, and who its admins are, stay with the owner
(`api_runner_fleets._own_fleet_or_404`): each spends money, opens secrets or widens the list.

A grant counts only while the person is in the fleet's workspace: asked at every read here,
and the row goes when they leave (`departure.py`).
"""
from __future__ import annotations

from apps.workspaces import services as wsvc

from .models import RunnerFleet, RunnerFleetAdmin


class GrantRefused(Exception):
    """Why this person cannot be made an admin, in words for the owner."""


def looked_after_by(user) -> list[RunnerFleet]:
    """The fleets `user` owns or is an admin of, by name."""
    fleets = RunnerFleet.objects.select_related("owner", "account_list")
    out = list(fleets.filter(owner=user))
    out += [f for f in fleets.filter(admins__user=user).exclude(owner=user) if wsvc.is_member(user, f.workspace_id)]
    return sorted(out, key=lambda f: f.name)


def may_look_after(user, fleet: RunnerFleet) -> bool:
    return fleet.owner_id == user.pk or (
        RunnerFleetAdmin.objects.filter(fleet=fleet, user=user).exists() and wsvc.is_member(user, fleet.workspace_id))


def grant(fleet: RunnerFleet, user, *, by) -> RunnerFleetAdmin:
    """Asked twice, the same one grant."""
    if user.pk == fleet.owner_id:
        raise GrantRefused(f"{user.email} owns this fleet")
    if not wsvc.is_member(user, fleet.workspace_id):
        raise GrantRefused(f"{user.email} is not a member of the workspace this fleet belongs to")
    return RunnerFleetAdmin.objects.get_or_create(fleet=fleet, user=user, defaults={"granted_by": by})[0]


def revoke(fleet: RunnerFleet, user_id: int) -> bool:
    return bool(RunnerFleetAdmin.objects.filter(fleet=fleet, user_id=user_id).delete()[0])


def admins_of(fleet: RunnerFleet) -> list[RunnerFleetAdmin]:
    return list(fleet.admins.select_related("user", "granted_by").order_by("created_at"))

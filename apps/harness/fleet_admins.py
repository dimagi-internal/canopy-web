"""Who may look after a runner fleet besides its owner (`RunnerFleetAdmin`).

A fleet's machines are replaced daily, so a grant on one of its runners does not last; this
one is on the fleet. An admin reads its machines, its report (every change of size and why)
and its replacements, may replace a machine or stop that, may set when machines are replaced and
how long running work gets (its rotation: the same replacement, on a clock), and may run a readiness
check on its machines (`checkable_runner_ids`). Its size, box features, keys, approvals, account list
and retirement, and who its admins are, stay with the owner (`api_runner_fleets._own_fleet_or_404`):
each raises what the fleet may cost, opens secrets or widens the list.

A grant counts only while the person is in the fleet's workspace: asked at every read here,
and the row goes when they leave (`departure.py`).
"""
from __future__ import annotations

from apps.workspaces import services as wsvc

from .models import RunnerFleet, RunnerFleetAdmin
from .runners import administered_runner_ids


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


def checkable_runner_ids(user, runners) -> set:
    """The pks of those `user` may start a readiness check on, and read its results: the ones
    they administer, and the machines of a fleet they look after. Only the fleet's own tree's:
    another organisation's runner on the same machine is that organisation's to check. Nothing
    else a runner admin may do comes with it (credentials, sign-in, routing, its sessions)."""
    runners = list(runners)
    out = administered_runner_ids(user, runners)
    rest = [r for r in runners if r.pk not in out and r.fleet_id and r.fleet_tree_id is None]
    if rest:
        fleets = RunnerFleet.objects.filter(pk__in={r.fleet_id for r in rest})
        mine = {f.pk for f in fleets if may_look_after(user, f)}
        out |= {r.pk for r in rest if r.fleet_id in mine}
    return out


def may_check(user, runner) -> bool:
    return runner.pk in checkable_runner_ids(user, [runner])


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

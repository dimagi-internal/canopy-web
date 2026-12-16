"""Retiring a standalone runner into a runner fleet: every routing reference to the
runner becomes the fleet's, and the runner starts leaving for the fleet, so its machine
can be terminated with nothing left pointing at it.

A fleet's member runners are routed AS the fleet (`fleets.sync_routing`): each runner of
one tree carries the same rows, kept in the tree's own copy (`RunnerFleet.routing`, or a
`RunnerFleetTree`'s), and a machine that joins later is given that copy. So a reference
moves to the fleet by entering that copy and every live member's rows at the old
runner's place, and leaving the old runner. From then it outlives every machine the
fleet replaces.

What moves, in the old runner's tree only (a fleet tree serves one organisation):

* each workspace's default runner order row (`WorkspaceRunnerOrder`);
* each agent's default order row and each rule row, per source and person
  (`RunnerAssignment`), at the same rank, enabled as it was, strict staying strict.
  Where the fleet is already in that list or rule, the two become one row: the better
  rank, enabled if either was, strict if either was.

A reference in another organisation's tree cannot be served by the fleet's runners of
this tree, so it is left in place and reported (`skipped`).

Then the runner leaves for the fleet (`runner_leave.start(to_fleet=…)`): it claims
nothing new, every queued turn pinned to it is released (`runner_leave.unpin`) and its
open sessions move to whichever of the fleet's runners of the tree is in service when
each moves, or, quiet for longer than `close_quiet_after_days`, are closed the way the
session reaper closes one (history kept).
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field

from django.db import transaction

from apps.workspaces import permissions as perms
from apps.workspaces import services as wsvc
from apps.workspaces.models import Workspace

from . import fleets, machine_names, routing_audit
from . import runners as harness_runners
from .models import Runner, RunnerAssignment, RunnerFleet, RunnerFleetTree, Turn, WorkspaceRunnerOrder
from .routing_orders import enrolled_slugs


class RetireRefusedError(ValueError):
    """The retirement cannot be made: why, for a 422."""


def roots_of(runner: Runner) -> set[str]:
    """The organisations `runner` serves: the roots of its enrollments, else of its
    workspace."""
    slugs = enrolled_slugs(runner) or {runner.workspace_id}
    return set(wsvc.tree_roots(slugs).values())


def holder_for(fleet: RunnerFleet, runner: Runner):
    """The tree of `fleet` (the fleet itself, for its own tree, or a `RunnerFleetTree`)
    that serves the organisation `runner` serves. Raises `RetireRefusedError` when none or several
    do."""
    roots = roots_of(runner)
    found = [h for h in fleets._holders(fleet)
             if fleets.tree_root(h.workspace_id) in roots
             and (h is fleet or h.status == RunnerFleetTree.ACTIVE)]
    if not found:
        raise RetireRefusedError(f"fleet {fleet.name} serves no tree {runner.name} serves "
                      f"({', '.join(sorted(roots))})")
    if len(found) > 1:
        raise RetireRefusedError(f"{runner.name} serves several organisations the fleet serves: retire it "
                      "into the fleet one organisation at a time is not supported")
    return found[0]


def serves_tree_of(member: Runner, holder) -> bool:
    """Is `member` one of the fleet's runners of `holder`'s tree."""
    return fleets._of_holder(member, holder)


def may_retire(user, runner: Runner, fleet: RunnerFleet, holder) -> str:
    """Why `user` may not retire `runner` into `fleet`, or "": they administer the
    runner, own the fleet or its tree (or are an admin of the tree's root), and may
    decide routing for the tree's root (`runners.route`)."""
    if not harness_runners.can_administer_runner(user, runner):
        return f"you don't administer {runner.name}"
    root = fleets.tree_root(holder.workspace_id)
    owns_fleet = user.pk in {fleet.owner_id, getattr(holder, "owner_id", None)}
    if not owns_fleet and not (isinstance(holder, RunnerFleetTree) and fleets.is_tree_admin(user, holder)):
        return f"you don't own fleet {fleet.name} or its tree for {root}"
    if not perms.can(user, root, perms.RUNNERS_ROUTE):
        return f"routing in {root} is decided by its admins"
    return ""


@dataclass
class Plan:
    runner: Runner
    fleet: RunnerFleet
    holder: object
    #: key -> the fleet's fields for it after the move
    merged: dict = field(default_factory=dict)
    #: one dict per old route: kind, its place, what happens to it
    changes: list = field(default_factory=list)
    skipped: list = field(default_factory=list)
    #: the old runner's route keys that move
    moving: list = field(default_factory=list)

    def counts(self) -> dict:
        out = {"workspace_orders": 0, "agent_orders": 0, "agent_rules": 0, "strict_rules": 0,
               "deduped": 0, "skipped": len(self.skipped)}
        for c in self.changes:
            out[{"workspace_order": "workspace_orders", "agent_order": "agent_orders",
                 "agent_rule": "agent_rules"}[c["kind"]]] += 1
            out["strict_rules"] += bool(c.get("strict"))
            out["deduped"] += c["action"] == "merged"
        return out


def _describe(kind: str, k: list, fields_: dict, agents: dict) -> dict:
    if kind == "w":
        return {"kind": "workspace_order", "workspace": k[0], "rank": fields_["rank"],
                "enabled": fields_["enabled"]}
    agent = agents.get(k[0])
    return {"kind": "agent_rule" if k[1] else "agent_order",
            "agent": agent.slug if agent else str(k[0]),
            "workspace": agent.workspace_id if agent else "",
            "source": k[1], "actor": k[2], "rank": fields_["rank"], "enabled": fields_["enabled"],
            "strict": bool(fields_.get("strict"))}


def plan(runner: Runner, fleet: RunnerFleet) -> Plan:
    """What retiring `runner` into `fleet` changes, without changing anything."""
    from apps.agents.models import Agent  # noqa: PLC0415 — agents imports harness

    if runner.fleet_id is not None:
        raise RetireRefusedError(f"{runner.name} is a fleet's runner: its machine is replaced by the fleet")
    if fleet.status != RunnerFleet.ACTIVE:
        raise RetireRefusedError(f"fleet {fleet.name} is not active")
    holder = holder_for(fleet, runner)
    root = fleets.tree_root(holder.workspace_id)
    p = Plan(runner=runner, fleet=fleet, holder=holder)
    old = fleets._routes_of(runner)
    have = fleets._current_routing(holder)
    p.merged = dict(have)
    agent_ids = [json.loads(key)[1] for key in old if json.loads(key)[0] == "a"]
    agents = {a.pk: a for a in Agent.objects.filter(pk__in=agent_ids)}
    places = {json.loads(key)[1] if json.loads(key)[0] == "w" else
              getattr(agents.get(json.loads(key)[1]), "workspace_id", "") for key in old}
    rootmap = wsvc.tree_roots({s for s in places if s})
    for key in sorted(old):
        kind, *k = json.loads(key)
        fields_ = old[key]
        row = _describe(kind, k, fields_, agents)
        place = k[0] if kind == "w" else row["workspace"]
        if rootmap.get(place, place) != root:
            p.skipped.append({**row, "why": f"outside {root}, the tree the fleet serves for this runner"})
            continue
        mine = p.merged.get(key)
        if mine is None:
            p.merged[key] = dict(fields_)
            row["action"] = "moved"
        else:
            both = {"rank": min(mine["rank"], fields_["rank"]),
                    "enabled": bool(mine["enabled"] or fields_["enabled"])}
            if kind == "a":
                both["strict"] = bool(mine.get("strict") or fields_.get("strict"))
            p.merged[key] = both
            row = {**row, "rank": both["rank"], "enabled": both["enabled"],
                   **({"strict": both["strict"]} if kind == "a" else {}), "action": "merged"}
        p.changes.append(row)
        p.moving.append(key)
    return p


def _audit_rows(keys: list) -> tuple[list, list]:
    """The agents and workspaces whose routing the keys touch."""
    from apps.agents.models import Agent  # noqa: PLC0415 — agents imports harness

    a = {json.loads(k)[1] for k in keys if json.loads(k)[0] == "a"}
    w = {json.loads(k)[1] for k in keys if json.loads(k)[0] == "w"}
    return (list(Agent.objects.filter(pk__in=a).order_by("slug")),
            list(Workspace.objects.filter(pk__in=w).order_by("slug")))


def _snapshot(agents, workspaces) -> dict:
    return {**{f"agent:{a.slug}": routing_audit.agent_rows(a) for a in agents},
            **{f"workspace:{w.slug}": routing_audit.workspace_rows(w) for w in workspaces}}


def apply(p: Plan) -> list[str]:
    """Move every route of `p` to the fleet: the tree's copy and each live member of the
    tree carry it, the old runner no longer does. Reports before/after to the settings
    audit, per agent and workspace. Returns what it did."""
    from apps.events import audit  # noqa: PLC0415 — events imports harness

    runner, holder = p.runner, p.holder
    agents, workspaces = _audit_rows(p.moving)
    did = []
    with transaction.atomic():
        before = _snapshot(agents, workspaces)
        # Only the moving routes are written: a change a member holds that the next
        # tick has not carried to the others yet stays theirs to carry.
        moved = {key: p.merged[key] for key in p.moving}
        for m in fleets._members_of(holder).exclude(status=Runner.RETIRED):
            if fleets._put_routes(m, {**fleets._routes_of(m), **moved}):
                did.append(f"routed {m.name} as the fleet")
        copy = {**fleets._stored_routing(holder), **moved}
        type(holder).objects.filter(pk=holder.pk).update(routing=copy)
        holder.routing = copy
        for key in p.moving:
            kind, *k = json.loads(key)
            if kind == "a":
                RunnerAssignment.objects.filter(runner=runner, agent_id=k[0], source=k[1], actor=k[2]).delete()
            else:
                WorkspaceRunnerOrder.objects.filter(runner=runner, workspace_id=k[0]).delete()
        after = _snapshot(agents, workspaces)
        ws_of = {f"agent:{a.slug}": a.workspace for a in agents} | {f"workspace:{w.slug}": w for w in workspaces}
        for scope in before:
            audit.note_change(
                scope=f"{scope} runner routing", before=before[scope], after=after[scope],
                workspace=ws_of[scope],
                summary=f"{runner.name}'s routing moved to fleet {machine_names.holder_name(holder)} ({scope})")
    return did


def pinned_turns(runner: Runner) -> int:
    """Queued turns pinned to `runner`: the leave releases each (`runner_leave.unpin`)."""
    return Turn.objects.filter(status=Turn.QUEUED, pinned_runner=runner).count()

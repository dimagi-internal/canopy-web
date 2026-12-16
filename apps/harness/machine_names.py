"""How a person reads a fleet machine's name.

A fleet member's runner is named `<fleet>-<instance id without "i-">`
(`fleets.member_name`): exact, but a 30-character string nobody reads. Alerts and
problem lines say "dimagi-fleet-1 · machine 045459" instead: the fleet, and enough
of the instance id to tell its machines apart on the fleet page.

A fleet that serves several organisations (`RunnerFleetTree`) is named, to the people
of each other organisation, by that tree's own name (`RunnerFleetTree.display_name`,
e.g. "marshellis-fleet-1"), never by the fleet's, which is the first organisation's:
`fleet_name` is the one place that choice is made, from the runner's own tree.
"""
from __future__ import annotations

#: Characters of the instance id that tell a fleet's machines apart.
SHORT = 6


def short_machine(instance_id: str) -> str:
    return (instance_id or "").removeprefix("i-")[:SHORT]


def machine_label(fleet_name: str, instance_id: str) -> str:
    """ "dimagi-fleet-1 · machine 045459"."""
    return f"{fleet_name} · machine {short_machine(instance_id)}"


def tree_name(tree) -> str:
    """What the people of a fleet's other tree call the fleet: the tree's own name. A tree
    is named when it is offered, so the fallback is only for a row made before that."""
    return tree.display_name or f"{tree.workspace_id}-fleet"


def holder_name(holder) -> str:
    """The name of a fleet's own tree (the fleet, by its name) or of another (`tree_name`)."""
    return tree_name(holder) if hasattr(holder, "fleet_id") else holder.name


def fleet_name(runner) -> str:
    """The fleet a member runner is a machine of, as the people its tree serves name it:
    the tree's name for a runner of another organisation's tree, else the fleet's own. ""
    for a runner of no fleet. Reads `runner.fleet` / `runner.fleet_tree`: select them."""
    if not runner.fleet_id:
        return ""
    return tree_name(runner.fleet_tree) if runner.fleet_tree_id else runner.fleet.name


def machine_of(runner) -> str:
    """The machine a runner is on, as its people read it (`Runner.machine_name`, which for a
    fleet member is the fleet's instance role, `canopy-fleet-<fleet>`): a runner of another
    organisation's tree reads its tree's name instead, never the fleet's."""
    if runner.fleet_id and runner.fleet_tree_id:
        return tree_name(runner.fleet_tree)
    return runner.machine_name()


def display_name(runner) -> str:
    """A runner's name in a list of runners: a runner of another organisation's tree as
    "<its tree's fleet name> · machine 0c9d14" (its own name carries the fleet's); every
    other runner by its name, unchanged."""
    if runner.fleet_id and runner.fleet_tree_id and runner.instance_id:
        return runner_label(runner)
    return runner.name


def runner_label(runner) -> str:
    """A fleet member as its fleet (`fleet_name`) and machine; any other runner by its name.
    Reads `runner.fleet` and `runner.fleet_tree`: select them with the runner."""
    if runner.fleet_id and runner.instance_id:
        return machine_label(fleet_name(runner), runner.instance_id)
    return runner.name

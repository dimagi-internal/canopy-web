"""How a person reads a fleet machine's name.

A fleet member's runner is named `<fleet>-<instance id without "i-">`
(`fleets.member_name`): exact, but a 30-character string nobody reads. Alerts and
problem lines say "dimagi-fleet-1 · machine 045459" instead: the fleet, and enough
of the instance id to tell its machines apart on the fleet page.
"""
from __future__ import annotations

#: Characters of the instance id that tell a fleet's machines apart.
SHORT = 6


def short_machine(instance_id: str) -> str:
    return (instance_id or "").removeprefix("i-")[:SHORT]


def machine_label(fleet_name: str, instance_id: str) -> str:
    """ "dimagi-fleet-1 · machine 045459"."""
    return f"{fleet_name} · machine {short_machine(instance_id)}"


def runner_label(runner) -> str:
    """A fleet member as its fleet and machine; any other runner by its name. Reads
    `runner.fleet`: select it with the runner."""
    if runner.fleet_id and runner.instance_id:
        return machine_label(runner.fleet.name, runner.instance_id)
    return runner.name

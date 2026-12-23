"""What a runner administrator switches on for one runner's box from canopy-web.

Two pieces of the box (`runner/ec2/cloud_runner.py`, `docs/architecture/runners.md`):

* `shared_env`: the box's one root-owned, read-only toolchain (`runner/ec2/shared_env.py`);
* `turn_users`: the agents' turns run as users of their own (`runner/ec2/turn_broker.py`),
  for the agents in `turn_users_agents` (empty: every agent).

Root on the box reads them with the egress answer (`POST /api/harness/runners/box-egress`) and
applies them to that runner alone, the box checks itself, and the runner reports what it found
as its `shared_env` / `turn_users` checks. A fleet has the same setting for all its own runners
(`RunnerFleet.box_features`, `PUT …/runner-fleets/{id}/box-features`), so a machine that joins comes
up with it; each other tree the fleet serves has its own (`RunnerFleetTree.box_features`,
`PUT …/runner-fleets/trees/{id}/box-features`). A runner's own setting, once made, is what counts for that runner. They only ever switch a piece on: what the box's own
box.env says stands. A sensitive-data box is told none of them.
"""
from __future__ import annotations

import re

from .runner_requirements import is_sensitive_data_box

_SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
MAX_AGENTS = 100
SENSITIVE = "a sensitive-data box takes no box features: it runs as its box.env says"


def normalize(*, shared_env: bool, turn_users: bool, turn_users_agents) -> dict:
    """The stored shape; ValueError naming the first agent that is not a slug."""
    agents = set()
    for raw in turn_users_agents or []:
        slug = str(raw).strip().lower()
        if not slug:
            continue
        if not _SLUG.match(slug):
            raise ValueError(f"{raw!r} is not an agent's slug")
        agents.add(slug)
    if len(agents) > MAX_AGENTS:
        raise ValueError(f"at most {MAX_AGENTS} agents")
    return {"shared_env": bool(shared_env), "turn_users": bool(turn_users), "turn_users_agents": sorted(agents)}


def effective(runner) -> dict:
    """What the box is told for this runner: {} for a sensitive-data box or nothing set."""
    if is_sensitive_data_box(runner):
        return {}
    stored = runner.box_features if isinstance(runner.box_features, dict) else {}
    if not stored and runner.fleet_id:
        shared = runner.fleet_tree if runner.fleet_tree_id else runner.fleet
        stored = shared.box_features if isinstance(shared.box_features, dict) else {}
    if not stored.get("shared_env") and not stored.get("turn_users"):
        return {}
    return {"shared_env": bool(stored.get("shared_env")), "turn_users": bool(stored.get("turn_users")),
            "turn_users_agents": list(stored.get("turn_users_agents") or [])}

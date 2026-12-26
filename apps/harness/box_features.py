"""What a cloud runner's box does for it beyond running turns, and who may switch that off or on.

Two pieces of the box (`runner/ec2/cloud_runner.py`, `docs/architecture/runners.md`), both on unless
someone who administers the runner says otherwise:

* `shared_env`: the box's one root-owned, read-only toolchain (`runner/ec2/shared_env.py`);
* `turn_users`: every agent's turns run as a user of that agent's own (`runner/ec2/turn_broker.py`).

Root on the box reads them with the egress answer (`POST /api/harness/runners/box-egress`) and
applies them to that runner alone, the box checks itself, and the runner reports what it found
as its `shared_env` / `turn_users` checks. A runner's own setting counts first, then its fleet's
(`RunnerFleet.box_features`, `PUT …/runner-fleets/{id}/box-features`) or, for another tree's runner
there, that tree's (`RunnerFleetTree.box_features`, `PUT …/runner-fleets/trees/{id}/box-features`),
then DEFAULT. They only ever switch a piece on: what the box's own box.env says stands. A
sensitive-data box is told none of them: it always has the shared toolchain, by its own code, and
never turn users (`cloud_runner.box_for_runner`).
"""
from __future__ import annotations

from .runner_requirements import is_sensitive_data_box

#: A runner nobody has said anything about.
DEFAULT = {"shared_env": True, "turn_users": True}
SENSITIVE = ("a sensitive-data box takes no box features: it always has the shared toolchain, and its turns "
             "always run as the runner")


def stored(payload) -> dict:
    """What is kept for a `RunnerBoxFeaturesIn`."""
    return {key: bool(getattr(payload, key)) for key in DEFAULT}


def effective(runner) -> dict:
    """What the box is told for this runner: {} for a sensitive-data box, or with everything off."""
    if is_sensitive_data_box(runner):
        return {}
    said = runner.box_features
    if not said and runner.fleet_id:
        said = (runner.fleet_tree if runner.fleet_tree_id else runner.fleet).box_features
    if not isinstance(said, dict) or not said:
        said = DEFAULT
    out = {key: bool(said.get(key)) for key in DEFAULT}
    return out if any(out.values()) else {}

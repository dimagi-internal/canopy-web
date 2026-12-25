"""Where the turn broker keeps things on the machine, and what it calls them: folders, units, runners."""
from __future__ import annotations

import os
import pathlib
import pwd
import re

from broker_base import runner_rows

TURNS_ROOT = pathlib.Path(os.environ.get("CANOPY_TURNS_ROOT", "/var/lib/canopy-turns"))
RELAY = "/opt/canopy-runner/cloud_runner.py"
#: Paths a turn's unit can never see: the brokers, the runners' config, every runner's home.
#: Not /run/canopy-aws: the AWS broker answers a turn user itself, only for the agents its
#: reviewed list names, with a person's signature over this runner's key (aws_broker.py).
HIDDEN = ("/run/canopy-kms", "/run/canopy-jobs", "/run/canopy-turns", "/etc/canopy-runner")

TURN_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
RUNNER_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,27}")


def runner_root(root: pathlib.Path, runner_id: str) -> pathlib.Path:
    return root / runner_id


def turn_home(root: pathlib.Path, runner_id: str, slug: str) -> pathlib.Path:
    return runner_root(root, runner_id) / "home" / slug


def turn_dir(root: pathlib.Path, runner_id: str, turn: str) -> pathlib.Path:
    return runner_root(root, runner_id) / "turns" / turn


def unit_name(turn: str, attempt: int) -> str:
    return f"canopy-turn-{turn}-{attempt}"


def load_runners(path: str | None = None) -> dict:
    """uid -> {id, user, home, uid, gid} for each runner on this machine."""
    out = {}
    for uid, r in runner_rows(path).items():
        rid = str(r.get("id") or "")
        if RUNNER_ID.fullmatch(rid):
            try:
                pw = pwd.getpwuid(uid)
            except KeyError:
                continue
            out[uid] = {"id": rid, "user": r.get("user") or pw.pw_name, "home": str(r.get("home") or pw.pw_dir),
                        "uid": uid, "gid": pw.pw_gid}
    return out

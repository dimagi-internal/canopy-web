"""Takes the plugins of agents deleted from canopy off a cloud runner's machine: every OTHER agent's
session there loads them, hooks and tools and all.

Only what canopy-web says was deleted goes; any other answer says nothing. The agent's clone stays,
and an agent made again under the slug is prepared again at its first turn
(`cloud_runner._own_plugin_due`).

Stdlib only: the box imports it from its clone, with nothing installed. `cloud_runner.
maybe_remove_deleted_agents_plugins` calls it and hands it what it needs of the runner. Tests:
runner/ec2/tests/test_deleted_agent_plugins.py.
"""
from __future__ import annotations

import json
import pathlib
import subprocess
import threading
import time
import urllib.parse

#: How many slugs one question names: its URL has to fit a request line.
ASKED = 40
#: When the last pass began, and its thread.
_STATE: dict = {"at": 0.0, "thread": None}


def maybe_remove_deleted(*, every: float, log, now: float | None = None, **box) -> bool:
    """`remove_deleted` every `every` seconds, on a thread of its own so it never delays a beat.
    True when one was started."""
    now = time.time() if now is None else now
    running = _STATE["thread"]
    if (running is not None and running.is_alive()) or now - _STATE["at"] < every:
        return False

    def _pass() -> None:
        try:
            remove_deleted(log=log, **box)
        except Exception as exc:  # noqa: BLE001 — the next pass tries again
            log(f"warn: could not look for deleted agents' plugins: {exc}")

    _STATE.update(at=now, thread=threading.Thread(target=_pass, daemon=True, name="deleted-agents"))
    _STATE["thread"].start()
    return True


def remove_deleted(*, lock, agent_root: pathlib.Path, installed, at_work, ask, claude: str, env, removed,
                   log) -> list[str]:
    """-> the agents whose plugin went. `installed()` lists the plugins on this machine, `at_work()` the
    agents with a turn under way, `ask(query)` answers (status, body), `removed(slug)` is told of each."""
    done = []
    with lock:   # before asking: a turn may be installing the plugin of one made again
        have = agent_plugins(installed(), agent_root)
        gone = _deleted(sorted(have), ask) if have else set()
        if not gone:
            return []
        required = _required(agent_root, but=gone)
        for slug in sorted(gone - at_work()):   # one at work goes at a later pass
            keys = [k for k in have[slug] if k.partition("@")[0] not in required]
            if keys and all([_uninstall(k, claude, env(), log) for k in keys]):
                removed(slug)
                log(f"agent {slug}: deleted from canopy; its plugin is off this machine")
                done.append(slug)
    return done


def agent_plugins(installed: list[str], agent_root: pathlib.Path) -> dict[str, list[str]]:
    """{agent slug: its installed plugins}: those installed from a clone in `agent_root`. canopy and the
    plugins an agent requires come from elsewhere, so they are never in it. {} when the record of where
    they came from can't be read."""
    out: dict[str, list[str]] = {}
    try:
        known = json.loads((pathlib.Path.home() / ".claude" / "plugins" / "known_marketplaces.json").read_text())
        for key in installed:
            clone = pathlib.Path(str((known.get(key.rpartition("@")[2]) or {}).get("installLocation") or ""))
            if clone.name and clone.parent == agent_root:
                out.setdefault(clone.name, []).append(key)
    except (OSError, ValueError, AttributeError):
        return {}
    return out


def _deleted(slugs: list[str], ask) -> set[str]:
    """Those of `slugs` canopy-web says were deleted. Any other answer (refused, failed, an older
    canopy-web without the route) says nothing about any of them."""
    gone: set[str] = set()
    for i in range(0, len(slugs), ASKED):
        asked = slugs[i:i + ASKED]
        status, said = ask(urllib.parse.urlencode([("slug", s) for s in asked]))
        if status == 200 and isinstance(said, list):
            gone |= {s for s in asked if s in said}
    return gone


def _required(agent_root: pathlib.Path, *, but: set[str]) -> set[str]:
    """The plugins the agents cloned here require (`required_plugins` in their config/agent.json), less
    what the agents in `but` do. One may be another agent's own, installed once for both."""
    out: set[str] = set()
    for config in agent_root.glob("*/config/agent.json"):
        if config.parent.parent.name in but:
            continue
        try:
            entries = json.loads(config.read_text()).get("required_plugins") or []
            out |= {str(e.get("name") if isinstance(e, dict) else e) for e in entries}
        except (OSError, ValueError, AttributeError, TypeError):
            continue
    return out


def _uninstall(key: str, claude: str, env: dict, log) -> bool:
    try:
        r = subprocess.run([claude, "plugin", "uninstall", "--keep-data", key], capture_output=True,
                           text=True, timeout=120, env=env)
    except (OSError, subprocess.SubprocessError) as exc:
        log(f"warn: could not uninstall {key}, whose agent was deleted: {exc}")
        return False
    if r.returncode != 0:
        log(f"warn: could not uninstall {key}, whose agent was deleted: {(r.stderr or r.stdout).strip()[-300:]}")
    return r.returncode == 0

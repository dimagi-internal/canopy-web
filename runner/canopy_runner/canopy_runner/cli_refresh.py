"""Keep this account's `canopy` CLI at the canopy plugin's version.

canopy ships twice: the plugin through Claude Code's marketplace clone
(`~/.claude/plugins/marketplaces/canopy`), and the CLI as a separate `uv tool install`
from that clone. The runner updates itself, and Claude Code pulls the marketplace, but
nothing on a laptop reinstalled the CLI — so a box kept a fresh plugin and an old CLI
until someone ran `canopy update` by hand. jj sat at 0.2.685 while sessions there
fetched credentials through it and got a 401 from the newer server. The cloud runner
already treats a CLI behind the plugin as a fault it refreshes (`canopy.cli`,
runner/ec2/cloud_runner.py); this is the laptop half.

In the background, at start and every CHECK_SECONDS: update the canopy marketplace,
compare `canopy --version` with the plugin manifest, and when the CLI is BEHIND, reinstall
it from the clone. Only behind: a CLI ahead of the clone is a developer's install and is
left alone.

A failed update must leave the old CLI working. `uv tool install --reinstall --force`
removes the installed tool BEFORE it builds the new one, so a build that fails deletes the
command; `uv tool upgrade --reinstall` builds first. So a working CLI that came from this
clone is upgraded, and only one from elsewhere, or one that does not run, is installed over.

No CLI at all is left alone — installing it is setup's job — unless this updater lost it: a
marker (`~/.canopy/cli-reinstall.json`) is written before each reinstall and removed once a
CLI is there after it. Marker and no CLI means a reinstall failed or was cut off, and the
next check puts the command back, with what was installed beside it.

Fail-open everywhere: no uv, no clone, a reinstall that fails (on Windows a running
canopy.exe cannot be replaced) — each is one log line, and the next check tries again.
Opt out: CANOPY_CLI_REFRESH=0.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, Optional

from . import cli_extras
from .device_key import canopy_cli
from .platform_jobs import no_window

logger = logging.getLogger(__name__)

CHECK_SECONDS = 6 * 3600
TIMEOUT = 300

Runner = Callable[..., subprocess.CompletedProcess]


def marketplace_clone(home: Optional[Path] = None) -> Path:
    return (home or Path.home()) / ".claude" / "plugins" / "marketplaces" / "canopy"


def plugin_version(home: Optional[Path] = None) -> str:
    """The canopy plugin version the marketplace clone holds (read like cloud_runner)."""
    root = marketplace_clone(home)
    for rel in ("plugins/canopy/.claude-plugin/plugin.json", ".claude-plugin/plugin.json"):
        try:
            v = json.loads((root / rel).read_text()).get("version")
        except (OSError, ValueError):
            continue
        if v:
            return str(v)
    return ""


def _parse(v: str) -> tuple:
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", v or "")
    return tuple(int(x) for x in m.groups()) if m else ()


def _uv(home: Path) -> Optional[str]:
    found = shutil.which("uv")
    if found:
        return found
    for cand in (home / ".local" / "bin" / "uv", home / ".local" / "bin" / "uv.exe",
                 home / ".cargo" / "bin" / "uv", Path("/opt/homebrew/bin/uv"),
                 Path("/usr/local/bin/uv")):
        if cand.is_file() and os.access(cand, os.X_OK):
            return str(cand)
    return None


def _env(home: Path) -> dict:
    extra = [str(home / ".local" / "bin"), "/opt/homebrew/bin", "/usr/local/bin"]
    return {**os.environ, "PATH": os.pathsep.join(extra + [os.environ.get("PATH", "")])}


def _version_of(cmd: list[str], run: Runner, env: dict) -> str:
    try:
        out = run(cmd, capture_output=True, text=True, timeout=30, env=env, **no_window())
    except (OSError, subprocess.SubprocessError):
        return ""
    return (out.stdout or "") if out.returncode == 0 else ""


#: How long a read of the installed versions is reused: the heartbeat reports them every
#: beat, and `canopy --version` is a process.
VERSIONS_TTL = 600
_versions: dict = {"at": 0.0, "v": {}}


def installed_plugin_version(home: Optional[Path] = None) -> str:
    """The INSTALLED canopy plugin's version (Claude Code's `installed_plugins.json`), else
    the marketplace clone's; "" when neither reads."""
    path = (home or Path.home()) / ".claude" / "plugins" / "installed_plugins.json"
    try:
        entries = (json.loads(path.read_text()).get("plugins") or {}).get("canopy@canopy") or []
        entry = entries[0] if isinstance(entries, list) and entries else {}
        if isinstance(entry, dict) and entry.get("version"):
            return str(entry["version"])
    except (OSError, ValueError, AttributeError):
        pass
    return plugin_version(home)


def versions(home: Optional[Path] = None, run: Runner = subprocess.run, *, now: Optional[float] = None) -> dict:
    """`{"canopy_version", "canopy_plugin_version"}` for the heartbeat's `health` ("" =
    unknown), read at most every VERSIONS_TTL. Never raises."""
    now = time.time() if now is None else now
    if _versions["v"] and now - _versions["at"] < VERSIONS_TTL:
        return dict(_versions["v"])
    out = {"canopy_version": "", "canopy_plugin_version": ""}
    try:
        home = home or Path.home()
        cli = canopy_cli(home)
        if cli is not None:
            m = re.search(r"\d+\.\d+\.\d+", _version_of([str(cli), "--version"], run, _env(home)))
            out["canopy_version"] = m.group(0) if m else ""
        out["canopy_plugin_version"] = installed_plugin_version(home)
    except Exception:  # noqa: BLE001 — a version is decoration on a heartbeat
        logger.debug("could not read the canopy versions", exc_info=True)
    _versions.update(at=now, v=out)
    return dict(out)


def _marker(home: Path) -> Path:
    return home / ".canopy" / "cli-reinstall.json"


def _mark(home: Path, with_args: list[str]) -> None:
    try:
        _marker(home).parent.mkdir(parents=True, exist_ok=True)
        _marker(home).write_text(json.dumps({"with": with_args}), encoding="utf-8")
    except OSError:
        logger.debug("could not write the canopy CLI reinstall marker", exc_info=True)


def _unmark(home: Path) -> None:
    try:
        _marker(home).unlink(missing_ok=True)
    except OSError:
        logger.debug("could not remove the canopy CLI reinstall marker", exc_info=True)


def _lost(home: Path) -> Optional[list[str]]:
    """The `--with` arguments of a reinstall that never finished; None when there is none."""
    try:
        kept = json.loads(_marker(home).read_text(encoding="utf-8")).get("with")
    except FileNotFoundError:
        return None
    except (OSError, ValueError, AttributeError):
        return []
    return [str(a) for a in kept] if isinstance(kept, list) else []


def check(home: Optional[Path] = None, run: Runner = subprocess.run) -> str:
    """One check; returns what it did ("current", "refreshed", "restored", or why it skipped)."""
    home = home or Path.home()
    env = _env(home)
    from .desktop import claude_cli

    claude = claude_cli()
    if claude is not None:
        # Claude Code pulls marketplaces on its own schedule; pull now so "behind"
        # is measured against what canopy has actually released.
        try:
            run([str(claude), "plugin", "marketplace", "update", "canopy"], capture_output=True,
                text=True, timeout=120, env=env, **no_window())
        except (OSError, subprocess.SubprocessError):
            pass
    want = _parse(plugin_version(home))
    if not want:
        return "no canopy marketplace clone"
    cli = canopy_cli(home)
    lost = _lost(home) if cli is None else None
    if cli is None and lost is None:
        return "no canopy CLI"
    have = _parse(_version_of([cli, "--version"], run, env)) if cli is not None else ()
    if have and have >= want:
        _unmark(home)
        return "current"
    uv = _uv(home)
    if uv is None:
        logger.warning("canopy CLI %s is behind the plugin %s, and there is no uv to reinstall it",
                       ".".join(map(str, have)) or "?", ".".join(map(str, want)))
        return "no uv"
    clone = marketplace_clone(home)
    # Keep what was installed beside canopy (the KB engine, readers): a bare install drops
    # every `--with` (cli_extras). An upgrade keeps them by itself.
    extras = lost if lost is not None else cli_extras.with_args(home)
    source = cli_extras.source_dir(home)
    if have and source and Path(source) == clone:
        cmd = [uv, "tool", "upgrade", "--reinstall", "canopy"]
    else:
        cmd = [uv, "tool", "install", "--reinstall", "--force", *extras, str(clone)]
    _mark(home, extras)
    try:
        out = run(cmd, capture_output=True, text=True, timeout=TIMEOUT, env=env, **no_window())
    except (OSError, subprocess.SubprocessError) as e:
        logger.warning("canopy CLI reinstall failed (%s)", e)
        return "reinstall failed"
    finally:
        if canopy_cli(home) is not None:
            _unmark(home)
    if out.returncode != 0:
        logger.warning("canopy CLI reinstall failed: %s", (out.stderr or out.stdout)[-400:])
        return "reinstall failed"
    if lost is not None:
        logger.info("canopy CLI restored at %s: an earlier reinstall had removed it",
                    ".".join(map(str, want)))
        return "restored"
    logger.info("canopy CLI %s -> %s (reinstalled from the marketplace clone)",
                ".".join(map(str, have)) or "?", ".".join(map(str, want)))
    return "refreshed"


def start(*, every: float = CHECK_SECONDS, sleep: Callable[[float], None] = None,
          max_checks: Optional[int] = None, **kw) -> Optional[threading.Thread]:
    if os.environ.get("CANOPY_CLI_REFRESH", "1") == "0":
        return None
    sleep = sleep or time.sleep

    def loop() -> None:
        n = 0
        while max_checks is None or n < max_checks:
            n += 1
            try:
                check(**kw)
            except Exception as e:  # noqa: BLE001 — never take the runner down
                logger.warning("canopy CLI refresh: %s", e)
            sleep(every)

    t = threading.Thread(target=loop, daemon=True, name="canopy-cli-refresh")
    t.start()
    return t

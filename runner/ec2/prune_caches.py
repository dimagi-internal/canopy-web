#!/usr/bin/env python3
"""Keep a cloud runner's disk from filling with caches nobody reads.

The bulk of a runner's cache is ~/.claude/plugins/cache/<marketplace>/<plugin>/<version>/:
Claude Code copies each plugin version it installs there and never removes one,
while bootstrap updates plugins daily. npm's and uv's download caches are most of
the rest.

This runs from bootstrap_agents.sh (step 4, after the plugin updates, so the
version just installed is already recorded) — i.e. on every service start and
every self-refresh, which turns may be running beside:

  * plugin cache: per plugin, keep every version `installed_plugins.json` points
    at (any scope) plus the newest KEEP_NEWEST others by mtime — a margin for a
    session that started on the previous version — and any a live session is using
    (`in_use`), and delete the rest. If the
    install record cannot be read, delete NOTHING: guessing what is installed is
    how a prune deletes the plugin a turn is about to load.
  * npm: `npm cache clean --force` once ~/.npm/_cacache passes NPM_MAX_MB. It is
    a download cache; the installed tools (claude, tsx) live elsewhere.
  * uv: `uv cache prune`, which removes only entries nothing references — so the
    cache still grows with every package version ever resolved (7 GB on one box).
    With --idle (the runner's own disk sweep, which runs only between turns) a
    cache past UV_MAX_MB is cleared outright with `uv cache clean`: venvs already
    made keep their files (uv hardlinks or copies them), and the next install
    downloads again. Bootstrap does not pass --idle — turns may run beside it.
  * Playwright browsers and npx packages: one whose files nobody has read for
    UNUSED_DAYS goes. Playwright's own collector is off in turns
    (`cloud_runner._child_safe_env`): it ran whenever any session installed a
    browser, and took ones other sessions were using.
  * pre-commit: `pre-commit gc`, which removes hook envs no config references.

Stdlib only. Never raises out of main(): a prune that fails must not fail a
bootstrap.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import shutil
import subprocess
import sys
import time

KEEP_NEWEST = 1
NPM_MAX_MB = 500
UV_MAX_MB = 2000
UNUSED_DAYS = 14
#: Folders of independent downloads, each used (or not) as a whole.
BY_LAST_USE = (".cache/ms-playwright", ".npm/_npx")


def _log(msg: str) -> None:
    print(f"[prune-caches] {msg}", flush=True)


def dir_bytes(path: pathlib.Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path, onerror=lambda e: None):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def installed_paths(record: pathlib.Path) -> set[pathlib.Path] | None:
    """Every installPath in installed_plugins.json, resolved; None if unreadable
    (which the caller must treat as "prune nothing")."""
    try:
        data = json.loads(record.read_text())
    except (OSError, ValueError):
        return None
    plugins = data.get("plugins") if isinstance(data, dict) else None
    if not isinstance(plugins, dict):
        return None
    out: set[pathlib.Path] = set()
    for entries in plugins.values():
        for e in entries if isinstance(entries, list) else [entries]:
            p = (e or {}).get("installPath") if isinstance(e, dict) else None
            if p:
                out.add(pathlib.Path(p).resolve())
    return out


def in_use(version: pathlib.Path, *, proc: pathlib.Path = pathlib.Path("/proc")) -> bool:
    """Is a live session using this version? Claude Code leaves `.in_use/<pid>` in each version it
    loads, `{"pid", "procStart"}` (the process's start, /proc/<pid>/stat field 22), and takes it
    away when it ends; a killed one leaves it, so the process itself is asked. What cannot be told
    counts as in use, so it is kept."""
    try:
        marks = list((version / ".in_use").iterdir())
    except (FileNotFoundError, NotADirectoryError):
        return False
    except OSError:
        return True
    for mark in marks:
        if not mark.name.isdigit():
            continue
        try:
            started = (proc / mark.name / "stat").read_text().rsplit(")", 1)[1].split()[19]
        except (FileNotFoundError, ProcessLookupError):
            continue   # it ended
        except (OSError, IndexError):
            return True
        try:
            said = str(json.loads(mark.read_text()).get("procStart") or "")
        except (OSError, ValueError, AttributeError):
            said = ""
        if not said or said == started:
            return True   # else the pid is another process's now
    return False


def plan_plugin_prune(cache: pathlib.Path, installed: set[pathlib.Path],
                      keep_newest: int = KEEP_NEWEST) -> list[pathlib.Path]:
    """The version directories to delete. Layout: cache/<mp>/<plugin>/<version>/."""
    doomed: list[pathlib.Path] = []
    if not cache.is_dir():
        return doomed
    for mp in sorted(p for p in cache.iterdir() if p.is_dir() and not p.is_symlink()):
        for plugin in sorted(p for p in mp.iterdir() if p.is_dir() and not p.is_symlink()):
            versions = [v for v in plugin.iterdir() if v.is_dir() and not v.is_symlink()]
            spare = [v for v in versions if v.resolve() not in installed]
            spare.sort(key=lambda v: v.stat().st_mtime, reverse=True)
            doomed.extend(v for v in spare[keep_newest:] if not in_use(v))
    return doomed


def prune_plugins(home: pathlib.Path, *, keep_newest: int, dry_run: bool) -> int:
    plugins = home / ".claude" / "plugins"
    installed = installed_paths(plugins / "installed_plugins.json")
    if installed is None:
        _log("installed_plugins.json unreadable: pruning NO plugin versions")
        return 0
    freed = 0
    for d in plan_plugin_prune(plugins / "cache", installed, keep_newest):
        size = dir_bytes(d)
        _log(f"{'would remove' if dry_run else 'removing'} {d} ({size / 2**20:.0f} MB)")
        if not dry_run:
            shutil.rmtree(d, ignore_errors=True)
        freed += size
    return freed


def prune_npm(home: pathlib.Path, *, max_mb: int, dry_run: bool) -> int:
    cache = home / ".npm" / "_cacache"
    if not cache.is_dir():
        return 0
    size = dir_bytes(cache)
    if size < max_mb * 2**20:
        return 0
    _log(f"npm cache {size / 2**20:.0f} MB > {max_mb} MB: cleaning")
    if dry_run or not shutil.which("npm"):
        return size if dry_run else 0
    subprocess.run(["npm", "cache", "clean", "--force"], capture_output=True, timeout=600)
    return max(0, size - dir_bytes(cache))


def last_used(path: pathlib.Path) -> float:
    """The latest read or write of any FILE under `path` (listing a folder is not use); now if one
    cannot be asked or there is none, so what is unsure is kept."""
    newest = 0.0
    for root, _dirs, files in os.walk(path, onerror=lambda e: None):
        for f in files:
            try:
                st = os.lstat(os.path.join(root, f))
            except OSError:
                return time.time()
            newest = max(newest, st.st_atime, st.st_mtime)
    return newest or time.time()


def prune_unused(home: pathlib.Path, *, days: float = UNUSED_DAYS, dry_run: bool) -> int:
    freed = 0
    for rel in BY_LAST_USE:
        top = home / rel
        if not top.is_dir():
            continue
        for d in sorted(top.iterdir()):
            if d.name.startswith(".") or d.is_symlink() or not d.is_dir():
                continue
            if time.time() - last_used(d) < days * 86400:
                continue
            size = dir_bytes(d)
            _log(f"{'would remove' if dry_run else 'removing'} {d}, unused {days:g} days ({size / 2**20:.0f} MB)")
            if not dry_run:
                shutil.rmtree(d, ignore_errors=True)
            freed += size
    return freed


def uv_cache_dir(home: pathlib.Path) -> pathlib.Path:
    env = os.environ.get("UV_CACHE_DIR")
    return pathlib.Path(env) if env else home / ".cache" / "uv"


def prune_uv(home: pathlib.Path | None = None, *, dry_run: bool, idle: bool = False,
             max_mb: int = UV_MAX_MB) -> int:
    """Prune always; clear outright past `max_mb`, but only when `idle` (no turn can
    be installing from it). Returns the bytes a clear freed (0 for a prune)."""
    if not shutil.which("uv"):
        return 0
    cache = uv_cache_dir(home or pathlib.Path.home())
    size = dir_bytes(cache) if idle and cache.is_dir() else 0
    if idle and size >= max_mb * 2**20:
        _log(f"uv cache {size / 2**20:.0f} MB > {max_mb} MB: {'would clean' if dry_run else 'cleaning'}")
        if dry_run:
            return size
        subprocess.run(["uv", "cache", "clean"], capture_output=True, timeout=600)
        return max(0, size - dir_bytes(cache))
    if not dry_run:
        subprocess.run(["uv", "cache", "prune"], capture_output=True, timeout=600)
    return 0


def prune_precommit(*, dry_run: bool) -> None:
    if dry_run or not shutil.which("pre-commit"):
        return
    subprocess.run(["pre-commit", "gc"], capture_output=True, timeout=600)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="prune plugin / npm / uv caches")
    ap.add_argument("--home", default=str(pathlib.Path.home()))
    ap.add_argument("--keep-newest", type=int, default=KEEP_NEWEST)
    ap.add_argument("--npm-max-mb", type=int, default=NPM_MAX_MB)
    ap.add_argument("--uv-max-mb", type=int, default=UV_MAX_MB)
    ap.add_argument("--unused-days", type=float, default=UNUSED_DAYS)
    ap.add_argument("--idle", action="store_true",
                    help="no turn is running: caches past their cap may be cleared outright")
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args(argv)
    home = pathlib.Path(args.home)
    freed = 0
    for step in (lambda: prune_plugins(home, keep_newest=args.keep_newest, dry_run=args.dry_run),
                 lambda: prune_npm(home, max_mb=args.npm_max_mb, dry_run=args.dry_run),
                 lambda: prune_unused(home, days=args.unused_days, dry_run=args.dry_run)):
        try:
            freed += step() or 0
        except Exception as exc:  # noqa: BLE001 — a prune must never fail bootstrap
            _log(f"a prune step failed ({exc}); continuing")
    try:
        freed += prune_uv(home=home, dry_run=args.dry_run, idle=args.idle, max_mb=args.uv_max_mb) or 0
    except Exception as exc:  # noqa: BLE001
        _log(f"uv cache prune failed ({exc}); continuing")
    try:
        prune_precommit(dry_run=args.dry_run)
    except Exception as exc:  # noqa: BLE001
        _log(f"pre-commit gc failed ({exc}); continuing")
    _log(f"freed ~{freed / 2**20:.0f} MB")
    return 0


if __name__ == "__main__":
    sys.exit(main())

"""What every turn of a runner shares, read-only: the box's toolchain, and the runner's plugins (its "farm")."""
from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import pathlib
import re
import shutil
import stat
import subprocess
import sys
import threading
import time

from broker_base import Refused, logger
from turn_names import runner_root
from turn_users import close_state

_log = logger("turn-broker")

# ── the box's shared toolchain and the runner's plugins ─────────────────────
#
# A turn user cannot see any home (ProtectHome=tmpfs), so on its own it has no claude, no uv,
# no plugins. Two things fill that:
#
# * the box's shared toolchain (`shared_env.py`, root-owned and read-only under
#   SHARED_PREFIX): first on the turn's PATH, and a command the runner named by a path in its
#   own home is swapped for the shared copy of the same name;
# * the runner's plugins, read-only, at the very paths the runner has them (`plugin_share`), so
#   the absolute paths inside them (a plugin's node_modules link, a venv's python) still resolve.

SHARED_PREFIX = pathlib.Path(os.environ.get("CANOPY_SHARED_PREFIX", "/opt/canopy-shared"))
#: What of a runner's home its turns see, read-only. No secrets live here: plugin code (every
#: agent's, as the runner has them), plugins' built node deps, and uv's Pythons. NOT
#: plugins/data/<plugin>/ itself, where a plugin may keep state of its own.
PLUGIN_SHARE = (".claude/plugins/cache", ".claude/plugins/data/*/node-deps", ".local/share/uv/python",
                # A git marketplace's clone (canopy's): Claude Code loads none of a marketplace's
                # plugins when its folder is missing ("Marketplace … failed to load: cache-miss").
                ".claude/plugins/marketplaces",
                # Files: which plugins are installed and on, so the turn's Claude Code loads them.
                ".claude/settings.json", ".claude/plugins/installed_plugins.json",
                ".claude/plugins/known_marketplaces.json")
#: Farms kept per runner (the newest). Any other goes once no running turn has it mounted (removing
#: the files under a mount pulls them from the turn) and none has started on it for a while. Kept
#: longer, each held on to the plugin versions the runner had removed since: 40 of them, in a day.
FARMS_KEPT = 2
FARM_UNUSED_SECONDS = 30 * 60
#: Which way of making a farm made this one: a farm made another way is never reused or served.
FARM_LAYOUT = "v:3"
#: FARM_UNUSED_SECONDS, when what is mounted cannot be read.
FARM_MIN_AGE_SECONDS = 24 * 3600
#: Longer than any farm takes to make (its copies time out first).
FARM_MAKING_SECONDS = 2 * 3600
#: How long a turn waits for another to finish making it: less than its runner waits for the turn.
FARM_WAIT_SECONDS = 150
#: How long a turn waits for the farm with what was just installed before it starts on the last one. A farm
#: of 100,000 files takes about a second; without the wait, the turn whose claim installed a plugin
#: release was the one turn that did not get it.
FARM_FRESH_SECONDS = 10


def shared_env_module():
    """shared_env.py, installed beside this file from the same sha. None without it."""
    try:
        here = os.path.dirname(os.path.abspath(__file__))
        if here not in sys.path:
            sys.path.insert(0, here)
        import shared_env  # noqa: PLC0415
        return shared_env
    except Exception:  # noqa: BLE001 — no shared toolchain is a turn as before
        return None


def is_under(path: str, base: pathlib.Path) -> bool:
    p = os.path.normpath(path)
    b = os.path.normpath(str(base))
    return p == b or p.startswith(b + os.sep)


def shared_overlay(env: dict, argv: list, runner_home: pathlib.Path, turn_home: pathlib.Path,
                   prefix: pathlib.Path | None = None) -> tuple[dict, list]:
    """The turn's environment and command line with the shared toolchain in them. HOME is the
    turn's own; PATH loses the runner's folders (hidden in the unit) and starts with the shared
    bin/. Without a published toolchain only HOME changes.

    PATH names the CURRENT toolchain, not this generation: canopy refuses to send email from a CLI
    older than the plugins, so a turn that started just before a rebuild must pick up the new one.
    The CLI itself starts from a named generation, which keeps it while the turn runs."""
    env = {**env, "HOME": str(turn_home)}
    se = shared_env_module()
    extra = se.turn_env(prefix or SHARED_PREFIX) if se else {}
    if not extra:
        return env, argv
    shared_bin = extra["CANOPY_SHARED_BIN"]
    keep = [p for p in env.get("PATH", "").split(":") if p and not is_under(p, runner_home)]
    env.update(extra)
    env["PATH"] = ":".join([str((prefix or SHARED_PREFIX) / "current" / "bin"),
                            *(keep or ["/usr/local/bin", "/usr/bin", "/bin"])])
    first = argv[0] if argv else ""
    replaced = (runner_home, (prefix or SHARED_PREFIX) / "current")
    if os.path.isabs(first) and any(is_under(first, d) for d in replaced):
        swap = os.path.join(shared_bin, os.path.basename(first))
        if os.path.exists(swap):
            argv = [swap, *argv[1:]]
    return env, argv


def plugin_share(root: pathlib.Path, runner_id: str, runner: dict, *, run=subprocess.run,
                 now: float | None = None) -> list[tuple[str, str]]:
    """(source, dest) read-only mounts that give a turn user the runner's plugins.

    Never a path IN the runner's home as a mount's source: systemd follows symlinks there, and
    the runner could swap a folder for a link into a home it cannot read itself (a 0700 parent is
    no barrier to a bind mount). So root makes a FARM under its own folder — hard links, made by
    `cp -al` run AS THE RUNNER, so it copies no bytes and reads nothing the runner could not —
    and mounts that. The runner cannot replace anything on the path to a farm folder. A link
    inside one resolves in the turn's own mounts, as the turn's own user.

    A farm is reused while the runner's installed plugins are unchanged. When they change, the
    turn waits FARM_FRESH_SECONDS for the new one, so it runs what its own claim installed; if that
    is slow or fails it starts on the newest farm there is. A runner's very first turn waits longer. Raises Refused when
    there is none to give: canopy's gating guard is one of these plugins, so a turn started without
    them would run with no rails and no error."""
    home = pathlib.Path(runner.get("home") or "")
    uid, gid = runner.get("uid"), runner.get("gid")
    if not home.is_absolute() or type(uid) is not int or type(gid) is not int or uid <= 0:
        raise Refused("That runner has no home the broker knows.")
    rels: list[str] = []
    for pattern in PLUGIN_SHARE:
        for p in sorted(home.glob(pattern)):
            rel = str(p.relative_to(home))
            if os.path.realpath(p) == str(p) and (p.is_dir() or p.is_file()):
                rels.append(rel if p.is_dir() else f"f:{rel}")
    if not any(r.startswith(".claude/plugins/cache") for r in rels):
        raise Refused("This runner has no plugins installed yet, so the turn would run without canopy's rails.")
    key_src = [str(uid), FARM_LAYOUT]
    for name in (".claude/plugins/installed_plugins.json", ".claude/plugins/cache",
                 *(r.removeprefix("f:") for r in rels)):
        with contextlib.suppress(OSError):
            st = os.lstat(home / name)
            key_src.append(f"{name}:{st.st_mtime_ns}:{st.st_ino}")
    key = hashlib.sha256("\n".join([*rels, *key_src]).encode()).hexdigest()[:16]
    share = runner_root(root, runner_id) / "share"
    farm = share / key
    try:
        share.mkdir(parents=True, exist_ok=True)
        if os.geteuid() == 0:
            os.chown(share, 0, 0)
            close_state(share, "", runner["user"], run)
        if (farm / ".done").exists():
            # Its time is when it was last used: `maintain` removes the ones long unused. Never here:
            # a farm is 100,000 files, and the turn, its lock held, would wait for them to go.
            with contextlib.suppress(OSError):
                os.utime(farm, None if now is None else (now, now))
            return _farm_binds(farm, home)
        ready = _newest_farm(share)
        if ready is not None and _farm_layout(ready) != {*rels, FARM_LAYOUT}:
            # Made by other code (a folder shared or a file rewritten since): serving it would leave
            # out what this code shares, e.g. every plugin marketplace. Make the new one first.
            ready = None
        if ready is None:
            if not _make_farm(farm, home, rels, uid, gid, run, runner_id):
                raise Refused("Couldn't give the turn its plugins, so it would run without canopy's rails.")
            return _farm_binds(farm, home)
        maker = threading.Thread(target=_make_farm, args=(farm, home, rels, uid, gid, run, runner_id),
                                 daemon=True, name=f"farm-{runner_id}")
        maker.start()
        maker.join(FARM_FRESH_SECONDS)
        if (farm / ".done").exists():
            return _farm_binds(farm, home)
        _log(f"runner {runner_id}: the plugins changed and their copy isn't ready; this turn runs the last ones")
        with contextlib.suppress(OSError):
            os.utime(ready, None if now is None else (now, now))
        return _farm_binds(ready, home)
    except (OSError, subprocess.SubprocessError) as exc:
        _log(f"runner {runner_id}: no plugin farm ({exc})")
        raise Refused("Couldn't give the turn its plugins, so it would run without canopy's rails.") from None


#: Where a turn sees its own copy of each marketplace that lives outside the shared folders: in
#: an agent's clone (~/agents/<slug>, every other one hidden from the turn) or in
#: ~/.claude/plugins/agent-deps. Claude Code loads such a (directory) marketplace's plugins from
#: the MARKETPLACE's folder, not from the cache, so the copy holds each installed plugin whole:
#: with the manifest alone they load with no skills, commands, hooks or servers, and no error.
#: The plugins come from the cache, which the turn is given anyway: nothing more of an agent's
#: clone is shown to another agent.
MANIFESTS_REL = ".claude/plugins/marketplace-manifests"
KNOWN_MARKETPLACES_REL = ".claude/plugins/known_marketplaces.json"
MAX_MANIFEST = 1 << 20
_MARKETPLACE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")


def _farm_manifests(tmp: pathlib.Path, home: pathlib.Path, rels: list, uid: int, gid: int, run,
                    runner_id: str) -> None:
    """Give the farm a known_marketplaces.json of its own whose marketplaces the turn can see:
    a git marketplace in the shared marketplaces folder stays as it is; any other gets a copy of
    its manifest and of its installed plugins (both read AS THE RUNNER, so root reads nothing the
    runner could not) under MANIFESTS_REL, and the entry points there. Appends that folder to
    `rels`. Leaves an entry unchanged when its manifest cannot be read: that marketplace's plugins
    fail as before."""
    key = f"f:{KNOWN_MARKETPLACES_REL}"
    if key not in rels:
        return
    known_path = tmp / str(rels.index(key)) / pathlib.PurePath(KNOWN_MARKETPLACES_REL).name
    try:
        known = json.loads(known_path.read_text())
    except (OSError, ValueError):
        return
    if not isinstance(known, dict):
        return
    shared = home / ".claude" / "plugins" / "marketplaces"
    installed = _installed_plugins(tmp, home, rels)
    gen = tmp / str(len(rels))
    gen.mkdir(mode=0o755)
    seen_at = home / MANIFESTS_REL
    for name, entry in known.items():
        if not (isinstance(entry, dict) and isinstance(name, str) and _MARKETPLACE.fullmatch(name)):
            continue
        loc = entry.get("installLocation")
        if not isinstance(loc, str) or not os.path.isabs(loc) or is_under(loc, shared):
            continue
        res = run(["head", "-c", str(MAX_MANIFEST + 1), "--",
                   os.path.join(loc, ".claude-plugin", "marketplace.json")],
                  user=uid, group=gid, extra_groups=[], capture_output=True, text=True, timeout=30)
        if res.returncode != 0 or len(res.stdout) > MAX_MANIFEST:
            continue
        try:
            manifest = json.loads(res.stdout)
        except ValueError:
            continue
        if not isinstance(manifest, dict):
            continue
        dest = gen / name / ".claude-plugin"
        dest.mkdir(mode=0o755, parents=True)
        os.chmod(gen / name, 0o755)
        _farm_plugins(gen / name, manifest, installed.get(name) or {}, uid, gid, run, runner_id)
        (dest / "marketplace.json").write_text(json.dumps(manifest))
        os.chmod(dest / "marketplace.json", 0o644)
        entry["installLocation"] = str(seen_at / name)
        if isinstance(entry.get("source"), dict) and entry["source"].get("source") == "directory":
            entry["source"]["path"] = str(seen_at / name)
    # The copied file is a hard link to the runner's own: replace the link, never write through it.
    known_path.unlink()
    known_path.write_text(json.dumps(known, indent=2))
    os.chmod(known_path, 0o644)
    rels.append(f"g:{MANIFESTS_REL}")


def _installed_plugins(tmp: pathlib.Path, home: pathlib.Path, rels: list) -> dict:
    """{marketplace: {plugin: its folder in the FARM's copy of the cache}}, from the farm's copy of
    installed_plugins.json. Only a plain path inside the runner's plugin cache counts."""
    file_rel, cache_rel = "f:.claude/plugins/installed_plugins.json", ".claude/plugins/cache"
    if file_rel not in rels or cache_rel not in rels:
        return {}
    try:
        doc = json.loads((tmp / str(rels.index(file_rel)) / "installed_plugins.json").read_text())
        plugins = dict(doc["plugins"])
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    cache, copied = home / cache_rel, tmp / str(rels.index(cache_rel))
    out: dict = {}
    for key, entry in plugins.items():
        plugin, _, marketplace = str(key).partition("@")
        entry = entry[0] if isinstance(entry, list) and entry else entry
        path = entry.get("installPath") if isinstance(entry, dict) else None
        if not (_MARKETPLACE.fullmatch(plugin) and _MARKETPLACE.fullmatch(marketplace)
                and isinstance(path, str) and os.path.isabs(path)):
            continue
        path = os.path.normpath(path)
        if path != str(cache) and is_under(path, cache):
            out.setdefault(marketplace, {})[plugin] = copied / os.path.relpath(path, cache)
    return out


def _farm_plugins(folder: pathlib.Path, manifest: dict, installed: dict, uid: int, gid: int, run,
                  runner_id: str) -> None:
    """Copy a marketplace's installed plugins into `folder`/plugins (hard links, made as the
    runner), and point the manifest's entries at them."""
    entries = manifest.get("plugins")
    wanted = [e for e in entries if isinstance(e, dict) and isinstance(e.get("name"), str)
              and e["name"] in installed] if isinstance(entries, list) else []
    if not wanted:
        return
    base = folder / "plugins"
    base.mkdir(mode=0o755)
    os.chown(base, uid, gid)
    for entry in wanted:
        name = entry["name"]
        res = run(["cp", "-al", "--", str(installed[name]), str(base / name)], user=uid, group=gid,
                  extra_groups=[], capture_output=True, text=True, timeout=300)
        if res.returncode != 0:
            _log(f"runner {runner_id}: plugin {name} not shared ({(res.stderr or '').strip()[:200]})")
            continue
        entry["source"] = f"./plugins/{name}"
    if isinstance(manifest.get("metadata"), dict):
        manifest["metadata"].pop("pluginRoot", None)   # it would be put before the paths above


#: Farms being made, each with the event its maker sets when it ends: two turns starting at once make
#: one, and the second waits for it.
_FARMING: dict[str, threading.Event] = {}
_FARMING_LOCK = threading.Lock()


def _make_farm(farm: pathlib.Path, home: pathlib.Path, rels: list, uid: int, gid: int, run,
               runner_id: str) -> bool:
    """Make the farm, or wait for the thread already making it. -> is it there."""
    with _FARMING_LOCK:
        maker = _FARMING.get(str(farm))
        if maker is None:
            _FARMING[str(farm)] = threading.Event()
    if maker is not None:
        maker.wait(FARM_WAIT_SECONDS)
        return (farm / ".done").exists()
    try:
        return _copy_farm(farm, home, rels, uid, gid, run, runner_id)
    finally:
        with _FARMING_LOCK:
            _FARMING.pop(str(farm)).set()


def _plugins_left_out(tmp: pathlib.Path, home: pathlib.Path, rels: list) -> list[str]:
    """The plugins the copied list says are installed, whose folder the runner has and the copy has not."""
    cache = home / ".claude/plugins/cache"
    return sorted(plugin for plugins in _installed_plugins(tmp, home, rels).values() for plugin, copied in plugins.items()
                  if not copied.is_dir() and (cache / copied.relative_to(tmp).relative_to(copied.relative_to(tmp).parts[0])).is_dir())


def _copy_farm(farm: pathlib.Path, home: pathlib.Path, rels: list, uid: int, gid: int, run,
               runner_id: str, again: bool = True) -> bool:
    tmp = farm.with_name(f".{farm.name}.{os.getpid()}.{threading.get_ident()}")
    try:
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir(mode=0o755)
        for i, rel in enumerate(rels):
            dest = tmp / str(i)
            dest.mkdir(mode=0o755)
            os.chown(dest, uid, gid)
            if rel.startswith("f:"):
                src, to = str(home / rel[2:]), str(dest / pathlib.PurePath(rel[2:]).name)
            else:
                src, to = f"{home / rel}/.", f"{dest}/"
            res = run(["cp", "-al", "--", src, to], user=uid, group=gid,
                      extra_groups=[], capture_output=True, text=True, timeout=300)
            if res.returncode != 0:
                _log(f"runner {runner_id}: no plugin farm ({(res.stderr or '').strip()[:200]})")
                return False
            if rel.startswith("f:"):
                # Root reads this one, may write another in its place, and mounts it: the folder it is
                # in stops being the runner's first.
                os.chown(dest, os.geteuid(), os.getegid())
                if not stat.S_ISREG(os.lstat(to).st_mode):
                    _log(f"runner {runner_id}: no plugin farm ({rel[2:]} isn't a plain file)")
                    return False
            else:
                # What is shared here is for every turn, and an installer may leave its folder 0700
                # (ACE's packages, made with mktemp: its servers died at start). A copied folder is
                # the farm's own, unlike a file, so this leaves the runner's as it was.
                run(["find", str(dest), "-type", "d", "!", "-perm", "-005", "-exec", "chmod", "go+rx", "{}", "+"],
                    user=uid, group=gid, extra_groups=[], capture_output=True, text=True, timeout=300)
        if missing := _plugins_left_out(tmp, home, rels):
            # Installed between the copy of the cache and that of the list: a turn would load neither the
            # old nor the new one (canopy's is its rails), with no error.
            _log(f"runner {runner_id}: {', '.join(missing)} installed while the plugins were copied; copying again")
            if again:
                return _copy_farm(farm, home, rels, uid, gid, run, runner_id, again=False)
            return False
        rels = list(rels)
        _farm_manifests(tmp, home, rels, uid, gid, run, runner_id)
        (tmp / ".done").write_text("\n".join([*rels, FARM_LAYOUT]) + "\n")
        if (farm / ".done").exists():
            return True
        shutil.rmtree(farm, ignore_errors=True)
        os.rename(tmp, farm)
        return True
    except (OSError, subprocess.SubprocessError) as exc:
        _log(f"runner {runner_id}: no plugin farm ({exc})")
        return False
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def _farm_layout(farm: pathlib.Path) -> set:
    """What of the runner's home a farm copies (its folders' own additions, "g:", aside)."""
    try:
        return {r for r in (farm / ".done").read_text().splitlines() if r and not r.startswith("g:")}
    except OSError:
        return set()


def _farm_binds(farm: pathlib.Path, home: pathlib.Path) -> list[tuple[str, str]]:
    rels = [r for r in (farm / ".done").read_text().splitlines() if r and not r.startswith("v:")]
    out = []
    for i, rel in enumerate(rels):
        if rel.startswith("f:"):
            out.append((str(farm / str(i) / pathlib.PurePath(rel[2:]).name), str(home / rel[2:])))
        else:   # a copied folder, or one the farm made itself ("g:")
            out.append((str(farm / str(i)), str(home / rel.removeprefix("g:"))))
    return out


def _newest_farm(share: pathlib.Path) -> pathlib.Path | None:
    done = [f for f in share.iterdir() if not f.name.startswith(".") and (f / ".done").is_file()]
    return max(done, key=lambda f: (f / ".done").stat().st_mtime, default=None)


def farms_mounted(share: pathlib.Path, *, proc: pathlib.Path = pathlib.Path("/proc")) -> set[str] | None:
    """The farms any process on this machine has mounted, by name; None when that cannot be known."""
    return mounted_under(share, 2, proc=proc)


def mounted_under(folder: pathlib.Path, parts: int, *, proc: pathlib.Path = pathlib.Path("/proc")) -> set[str] | None:
    """The entries of `folder` any process on this machine has mounted (or mounted something from), by
    name; None when that cannot be known. Matched on the last `parts` of its path, which start at the
    runner's id: a mount names its source from the top of its filesystem."""
    pattern = re.compile("/" + "/".join(map(re.escape, folder.parts[-parts:])) + r"/([^/\s]+)")
    found: set[str] = set()
    try:
        pids = [p for p in os.listdir(proc) if p.isdigit()]
    except OSError:
        return None
    if not pids:
        return None
    for pid in pids:
        try:
            found.update(pattern.findall((proc / pid / "mountinfo").read_text()))
        except (FileNotFoundError, ProcessLookupError):
            continue   # it ended
        except OSError as exc:
            if exc.errno in (errno.EINVAL, errno.ESRCH):
                continue   # ending: it has no mounts left
            return None
    return found


def _alive(pid: str) -> bool:
    return pid.isdigit() and os.path.exists(f"/proc/{pid}")


def prune_farms(share: pathlib.Path, *, now: float | None = None, mounted=farms_mounted) -> None:
    """Remove ONE farm no turn uses (never the latest used), and any left half made. One a
    pass: `maintain` has more to do each minute than delete 100,000 files several times over."""
    now = now or time.time()
    farms = sorted((f for f in share.iterdir() if f.is_dir() and not f.is_symlink() and not f.name.startswith(".")),
                   key=lambda f: f.stat().st_mtime, reverse=True)
    old = farms[FARMS_KEPT:]
    in_use = mounted(share) if old else None
    for f in reversed(old):
        age = FARM_MIN_AGE_SECONDS if in_use is None else FARM_UNUSED_SECONDS
        if f.name not in (in_use or ()) and now - f.stat().st_mtime > age:
            # Out of sight first, so no turn starts on a farm half gone. Cut short, it is one
            # "being made" below.
            going = f.with_name(f".{f.name}.{time.time_ns()}")
            os.rename(f, going)
            shutil.rmtree(going, ignore_errors=True)
            break
    # One being made (".<farm>.<pid>.<thread>") when its process ended, a restarted broker or a
    # finished self check: nothing else removes it.
    for f in share.iterdir():
        maker = f.name.split(".")[2:3] if f.name.count(".") == 3 else []
        if f.name.startswith(".") and f.is_dir() and not f.is_symlink() \
                and (now - f.stat().st_mtime > FARM_MAKING_SECONDS or (maker and not _alive(maker[0]))):
            shutil.rmtree(f, ignore_errors=True)

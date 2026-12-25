#!/usr/bin/env python3
"""canopy-turn-broker: start a turn's relay as that agent's own user, for a runner on this machine.

Today every agent a runner serves runs its turns as the runner's own user, the user that also
holds the box's vault key through the KMS broker. This root daemon is the first step to running
each agent's turns as a user of its own (`ct-<runner>-<agent>`), which holds nothing of the
runner's: not its home, not the key broker, not other agents' files. It does one thing, as
job_broker.py and kms_broker.py do theirs:

* a Unix socket at `/run/canopy-turns/sock` (mode 0666: any local process may CONNECT);
* the caller's uid from the kernel (`SO_PEERCRED`), never from the request, must be a runner in
  `/etc/canopy-runner/runners.json`. Any other uid gets an error and nothing else;
* one JSON line per connection, its body (if any) straight after it, and only these:

      status                                            -> {ok, supported, systemd}
      spawn  {turn, slug, argv, cwd, stdin, size} + env  -> {ok, attempt, user, unit}
      signal {turn, attempt, sig}                        -> {ok}    TERM to the relay, KILL to all
      clear  {turn}                                      -> {ok}    stop the turn's units, remove its files
      adopt  {slug, kind, name}                          -> {ok, path}  move an agent's folder to root's side
      git    {slug, cwd, do}                             -> {ok, ...}   `agent_git.py` as the agent, in that folder
      anything else, or any failure                      -> {"error": "<a plain sentence>"}

What a caller gains is code running as that agent's turn user, which has less than the runner
has. The env arrives as the request body and is written to a file only the turn user can read;
the relay reads it and removes it before it starts anything (never a unit property, which any
local user can read). Folders, users, units and their sandbox are built here from a validated
runner, agent and turn; no request names a path outside the runner's own turn root.

The runner reads what its turns write through an ACL for the runner's user on the turn's folders
(set here), so no group changes: a running runner never needs a restart to keep working.

Off unless the runner's env sets RUNNER_TURN_USERS=1 (cloud_runner.TURN_USERS).
"""
from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import pathlib
import pwd
import re
import select
import shutil
import socket
import socketserver
import stat
import struct
import subprocess
import sys
import threading
import time

SOCKET_PATH = os.environ.get("CANOPY_TURN_BROKER_SOCKET", "/run/canopy-turns/sock")
RUNNERS_FILE = os.environ.get("CANOPY_RUNNERS_FILE", "/etc/canopy-runner/runners.json")
UNIT_PATH = pathlib.Path("/etc/systemd/system/canopy-turn-broker.service")
TURNS_ROOT = pathlib.Path(os.environ.get("CANOPY_TURNS_ROOT", "/var/lib/canopy-turns"))
RELAY = "/opt/canopy-runner/cloud_runner.py"
MIN_SYSTEMD = 254
MAX_HEAD = 256 * 1024
MAX_ENV = 4 * 1024 * 1024
MAX_ARGV_WORDS = 512
MAX_ARGV_BYTES = 512 * 1024
MAX_ATTEMPTS = 50
HEAD_DEADLINE_SECONDS = 5.0
BODY_DEADLINE_SECONDS = 30.0
#: Paths a turn's unit can never see: the brokers, the runners' config, every runner's home.
#: Not /run/canopy-aws: the AWS broker answers a turn user itself, only for the agents its
#: reviewed list names, with a person's signature over this runner's key (aws_broker.py).
HIDDEN = ("/run/canopy-kms", "/run/canopy-jobs", "/run/canopy-turns", "/etc/canopy-runner")

_TURN = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_SLUG = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_RUNNER_ID = re.compile(r"[a-z0-9][a-z0-9-]{0,27}")
_ENV_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,127}")
SIGNALS = {"TERM": "main", "KILL": "all"}
#: What `agent_git.py` does for the runner in an agent's own folder: ready it for a turn, and let a
#: finished turn's go.
GIT_JOBS = ("prepare", "release")

FIELDS = {
    "status": set(),
    "spawn": {"turn", "slug", "argv", "cwd", "stdin", "size"},
    "signal": {"turn", "attempt", "sig"},
    "clear": {"turn"},
    "adopt": {"slug", "kind", "name"},
    "git": {"slug", "cwd", "do"},
}


def _log(msg: str) -> None:
    print(f"[turn-broker] {msg}", flush=True)


class Refused(Exception):
    """A request this broker won't do, with the sentence the caller reads."""


# ── requests ─────────────────────────────────────────────────────────────────

def validate_request(req) -> dict:
    if not isinstance(req, dict) or req.get("op") not in FIELDS:
        raise Refused("That isn't something the turn broker does.")
    op = req["op"]
    extra = set(req) - FIELDS[op] - {"op"}
    if extra:
        raise Refused(f"The turn broker doesn't take {sorted(extra)}.")
    if op == "status":
        return req
    if op == "adopt":
        if not isinstance(req.get("slug"), str) or not _SLUG.fullmatch(req["slug"]):
            raise Refused("That isn't an agent's name.")
        if req.get("kind") not in ADOPT_KINDS or not isinstance(req.get("name"), str):
            raise Refused("That isn't a folder the turn broker adopts.")
        return req
    if op == "git":
        if not isinstance(req.get("slug"), str) or not _SLUG.fullmatch(req["slug"]):
            raise Refused("That isn't an agent's name.")
        if not isinstance(req.get("cwd"), str) or "\0" in req["cwd"]:
            raise Refused("That isn't a folder.")
        if req.get("do") not in GIT_JOBS:
            raise Refused(f"Only {' or '.join(GIT_JOBS)}.")
        return req
    if not isinstance(req.get("turn"), str) or not _TURN.fullmatch(req["turn"]):
        raise Refused("That isn't a turn id.")
    if op == "spawn":
        if not isinstance(req.get("slug"), str) or not _SLUG.fullmatch(req["slug"]):
            raise Refused("That isn't an agent's name.")
        argv = req.get("argv")
        if (not isinstance(argv, list) or not argv or len(argv) > MAX_ARGV_WORDS
                or not all(isinstance(a, str) and "\0" not in a for a in argv)
                or sum(len(a) for a in argv) > MAX_ARGV_BYTES):
            raise Refused("That isn't a command line.")
        if not isinstance(req.get("cwd"), str) or "\0" in req["cwd"]:
            raise Refused("That isn't a folder.")
        if not isinstance(req.get("stdin"), bool):
            raise Refused("stdin is true or false.")
        if type(req.get("size")) is not int or not 0 <= req["size"] <= MAX_ENV:
            raise Refused("That isn't an environment's size.")
    if op == "signal":
        if type(req.get("attempt")) is not int or not 1 <= req["attempt"] <= MAX_ATTEMPTS:
            raise Refused("That isn't an attempt.")
        if req.get("sig") not in SIGNALS:
            raise Refused("Only TERM or KILL.")
    return req


def parse_env(body: bytes) -> dict:
    try:
        env = json.loads(body.decode())
    except (ValueError, UnicodeDecodeError):
        raise Refused("That environment isn't JSON.") from None
    if not isinstance(env, dict) or not all(
            isinstance(k, str) and _ENV_KEY.fullmatch(k) and isinstance(v, str) and "\0" not in v
            for k, v in env.items()):
        raise Refused("An environment is names and strings.")
    return env


# ── names and places ─────────────────────────────────────────────────────────

def turn_user(runner_id: str, slug: str) -> str:
    """`ct-<runner>-<agent>`, or a hashed name when that would pass Linux's 32 characters."""
    name = f"ct-{runner_id}-{slug}"
    if len(name) <= 32:
        return name
    return "ct-" + hashlib.sha256(f"{runner_id}/{slug}".encode()).hexdigest()[:20]


def runner_root(root: pathlib.Path, runner_id: str) -> pathlib.Path:
    return root / runner_id


def turn_home(root: pathlib.Path, runner_id: str, slug: str) -> pathlib.Path:
    return runner_root(root, runner_id) / "home" / slug


def turn_dir(root: pathlib.Path, runner_id: str, turn: str) -> pathlib.Path:
    return runner_root(root, runner_id) / "turns" / turn


def unit_name(turn: str, attempt: int) -> str:
    return f"canopy-turn-{turn}-{attempt}"


def relay_argv(unit: str, user: str, home: pathlib.Path, attempt: pathlib.Path,
               ro_binds: list | tuple = (), rw_binds: list | tuple = (), seen_home: str = "") -> list:
    """The `systemd-run` for one attempt's relay: the agent's user, no privileges, none of the
    runner's paths. The relay is root-owned code; what it runs is the turn's own command.
    `ro_binds` ((source, dest) pairs, `plugin_share`) are mounted read-only into the unit;
    `rw_binds` (the mirror: the turn home at the runner's home path, the agent's adopted folders)
    read-write. `seen_home` is the HOME the turn sees (the runner's path, in a mirror)."""
    props = [
        "NoNewPrivileges=yes", "ProtectSystem=strict", "ProtectHome=tmpfs",
        "ProtectKernelTunables=yes", "ProtectKernelModules=yes", "ProtectControlGroups=yes",
        "RestrictSUIDSGID=yes", "LockPersonality=yes", "UMask=0007", "KillMode=control-group",
        # Out of memory, the kernel ends one process (a test run, a build). systemd's default then
        # stops the whole unit, so the turn would die with it; as the runner's own unit, it goes on.
        "OOMPolicy=continue",
        # An adopted folder is written at its real path too: git writes a worktree's gitdir down
        # resolved, so a worktree the runner makes after the clone was adopted names that path.
        "ReadWritePaths=" + " ".join([str(home), str(attempt), *(f"-{p}" for pair in rw_binds for p in pair)]),
        "InaccessiblePaths=" + " ".join(f"-{p}" for p in HIDDEN),
    ]
    if not any(dest == "/tmp" for _s, dest in rw_binds):
        props.append("PrivateTmp=yes")   # else its conversation's own /tmp is mounted (`tmp_binds`)
    if rw_binds:
        # A mirror: /run/canopy (every runner's per-turn secrets) is an empty tmpfs, where only
        # this turn's own files are mounted.
        props.append("TemporaryFileSystem=/run/canopy")
        props.append("BindPaths=" + " ".join(f"{src}:{dest}" for src, dest in rw_binds))
    if ro_binds:
        props.append("BindReadOnlyPaths=" + " ".join(f"-{src}:{dest}" for src, dest in ro_binds))
    argv = ["systemd-run", "--quiet", "--collect", f"--unit={unit}", f"--uid={user}", f"--gid={user}",
            f"--working-directory={attempt}", f"--setenv=HOME={seen_home or home}"]
    for p in props:
        argv.append(f"--property={p}")
    return argv + ["--", "/usr/bin/python3", RELAY, "--turn-host", str(attempt)]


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


def _shared_env():
    """shared_env.py, installed beside this file from the same sha. None without it."""
    try:
        here = os.path.dirname(os.path.abspath(__file__))
        if here not in sys.path:
            sys.path.insert(0, here)
        import shared_env  # noqa: PLC0415
        return shared_env
    except Exception:  # noqa: BLE001 — no shared toolchain is a turn as before
        return None


def _under(path: str, base: pathlib.Path) -> bool:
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
    se = _shared_env()
    extra = se.turn_env(prefix or SHARED_PREFIX) if se else {}
    if not extra:
        return env, argv
    shared_bin = extra["CANOPY_SHARED_BIN"]
    keep = [p for p in env.get("PATH", "").split(":") if p and not _under(p, runner_home)]
    env.update(extra)
    env["PATH"] = ":".join([str((prefix or SHARED_PREFIX) / "current" / "bin"),
                            *(keep or ["/usr/local/bin", "/usr/bin", "/bin"])])
    first = argv[0] if argv else ""
    replaced = (runner_home, (prefix or SHARED_PREFIX) / "current")
    if os.path.isabs(first) and any(_under(first, d) for d in replaced):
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
    turn starts on the newest farm there is and the new one is made beside it (seconds, for a
    runner's whole cache), so only a runner's very first turn waits for one. Raises Refused when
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
        os.chmod(share, 0o755)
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
        threading.Thread(target=_make_farm, args=(farm, home, rels, uid, gid, run, runner_id),
                         daemon=True, name=f"farm-{runner_id}").start()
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
        if not isinstance(loc, str) or not os.path.isabs(loc) or _under(loc, shared):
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
        if path != str(cache) and _under(path, cache):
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
            if not rel.startswith("f:"):
                # What is shared here is for every turn, and an installer may leave its folder 0700
                # (ACE's packages, made with mktemp: its servers died at start). A copied folder is
                # the farm's own, unlike a file, so this leaves the runner's as it was.
                run(["find", str(dest), "-type", "d", "!", "-perm", "-005", "-exec", "chmod", "go+rx", "{}", "+"],
                    user=uid, group=gid, extra_groups=[], capture_output=True, text=True, timeout=300)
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
        with _FARMING_LOCK:
            _FARMING.pop(str(farm)).set()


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
    """The farms any process on this machine has mounted, by name; None when that cannot be known.
    Matched on the end of the path: a mount names its source from the top of its filesystem."""
    pattern = re.compile(rf"/{re.escape(share.parent.name)}/{re.escape(share.name)}/([^/\s]+)")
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


def _prune_farms(share: pathlib.Path, *, now: float | None = None, mounted=farms_mounted) -> None:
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


# ── an agent's own folders: adopted, and seen at the runner's paths ──────────
#
# An agent has two clones of its repo. The RUNNER's, at ~/agents/<slug> in the runner's home, is what
# the agent is installed from; no turn can write to it, and each sees it read-only at CLONE_SOURCE.
# The AGENT's own is here on root's side (`agent_state`/agent/_), mounted in its turns at that same
# ~/agents/<slug>: its turns' worktrees hang off it, they commit and push from it, and whatever they
# leave in its git config runs as that agent's user alone (`agent_git.py`), never as the runner.
#
# A turn also works in a session's worktree (~/work/sessions/<id>, whose .git names the clone by
# absolute path), its Claude transcripts (~/.claude/projects/<cwd, encoded>, which the runner reads
# back) and its gog home. These are in the runner's home, which a turn user cannot see, and a bind
# mount of a path IN that home would follow whatever symlink the runner put there. So `adopt` moves
# each folder to root's side (a path whose every folder is root's), leaves a symlink where it was (the
# runner goes on using the same paths), and gives that agent's turn user and the runner an ACL on it.
# A turn's unit then sees the runner's home as a MIRROR: its own writable home (the turn home)
# mounted at the runner's home path, the agent's folders at their usual paths, and the plugin farm
# read-only. Paths inside them (a worktree's gitdir, a transcript's cwd) read the same to the runner
# and to the turn. Nothing of another agent's is adopted into it or mounted.

#: What `adopt` may move: the folder (relative to the runner's home), and what `name` must be.
ADOPT_KINDS = {
    # The agent's own clone (adopted, on a machine from before it was made here: `own_clone`).
    "agent": ("agents/{slug}", None),
    "session": ("work/sessions/{name}", re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,63}")),
    # A turn with no chat behind it (scheduled, dispatched, an email) runs in a worktree of its own.
    "worktree": ("work/agents/{slug}/{name}", re.compile(r"[A-Za-z0-9][A-Za-z0-9-]{0,63}")),
    "transcripts": (".claude/projects/{name}", re.compile(r"-[A-Za-z0-9-]{1,255}")),
    "gog": (".gog/{slug}", None),
    # What an agent keeps for itself between turns: ~/.<slug>.
    "dot": (".{slug}", None),
    # Its lent logins and its connections' tokens, which the runner refreshes while the turn runs, and
    # its coaching ledger. Whole folders: a file replaced mid-turn is seen by the turn.
    "delegated": (".canopy/delegated/{slug}", None),
    "connections": (".canopy/connections/{slug}", None),
    "coach": (".canopy/coach/{slug}", None),
    # The files a person sent with one turn (`name` is the turn).
    "attachments": ("work/attachments/{name}", _TURN),
}
#: ~/.<slug> is never adopted for an agent whose name is also a folder of the runner's own, or of a
#: tool every agent shares.
_NOT_A_DOT = re.compile(r"(canopy|claude|ssh|aws|gnupg|config|cache|local|gog|npm|docker|kube|git|mamba"
                        r"|conda|labs|cargo|rustup|bun|nvm|pki)(-.*)?")
#: The folder a turn works in: one of these holds its cwd.
CWD_KINDS = ("session", "worktree", "agent")
#: Adopted folders that go once the runner lets go of them (its link removed).
ORPHAN_KINDS = ("session", "worktree", "transcripts")
#: Where both the runner and the turn user leave 0600 files, whose mode masks the folder's ACL:
#: shared again at every adopt, so a turn reads what one run as the runner left.
REGRANT_KINDS = ("transcripts", "gog", "dot", "delegated", "connections", "coach")
#: An agent's own folders beside its clone, mounted in every turn of its that has them.
OWN_KINDS = ("gog", "dot", "delegated", "connections", "coach")
#: An orphan is kept this long before it goes: a turn may still have it mounted.
ADOPTED_GRACE_SECONDS = 24 * 3600


def agent_state(root: pathlib.Path, runner_id: str, slug: str) -> pathlib.Path:
    return runner_root(root, runner_id) / "agents" / slug


def adopted_path(root: pathlib.Path, runner_id: str, slug: str, kind: str, name: str = "") -> pathlib.Path:
    return agent_state(root, runner_id, slug) / kind / (name or "_")


def adopted_rel(kind: str, slug: str, name: str) -> str:
    return ADOPT_KINDS[kind][0].format(slug=slug, name=name)


def encode_project_dir(cwd: str) -> str:
    """Claude Code's ~/.claude/projects/<name> for a cwd (cloud_runner._encode_project_dir)."""
    return cwd.replace("\\", "-").replace(":", "-").replace("/", "-").replace(".", "-").replace("_", "-")


def _root_dirs(*dirs: pathlib.Path) -> None:
    for d in dirs:
        d.mkdir(mode=0o755, exist_ok=True)
        if os.geteuid() == 0:
            os.chown(d, 0, 0)
        os.chmod(d, 0o755)


def _open_parent(home: pathlib.Path, parts: list, uid: int, gid: int) -> int:
    """An fd on home/<parts...>, every step opened without following a symlink, and every folder
    the runner's. Missing ones are made, as the runner's. Raises Refused otherwise."""
    fd = os.open(home, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if os.fstat(fd).st_uid != uid:
            raise Refused("That runner's home isn't its own.")
        for part in parts:
            try:
                nfd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except FileNotFoundError:
                os.mkdir(part, 0o700, dir_fd=fd)
                os.chown(part, uid, gid, dir_fd=fd, follow_symlinks=False)
                nfd = os.open(part, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=fd)
            except OSError:
                raise Refused(f"{part} in the runner's home isn't a plain folder.") from None
            os.close(fd)
            fd = nfd
            if os.fstat(fd).st_uid != uid:
                raise Refused(f"{part} in the runner's home isn't the runner's.")
        return fd
    except BaseException:
        os.close(fd)
        raise


def close_state(state: pathlib.Path, turn_user_name: str, runner_user: str, run=subprocess.run) -> None:
    """Only this agent's turn user and its runner may pass into the agent's state folder. The
    folders adopted into it were private because the runner's home is; many are 0755 themselves,
    so without this every other agent's turn user could read them here. Set in one step: a chmod
    first would shut out the turns running in it until the ACL was back."""
    users = [f"u:{u}:r-x" for u in (turn_user_name, runner_user) if u]
    spec = ",".join(["u::rwx", "g::---", "o::---", *users, "m::r-x"])
    res = run(["setfacl", "--set", spec, str(state)], capture_output=True, text=True)
    if res.returncode != 0:
        raise Refused(f"Couldn't close the agent's folder to others ({(res.stderr or '').strip()[:200]}).")


def grant_both(path: pathlib.Path, turn_user_name: str, runner_user: str, run=subprocess.run) -> None:
    """The agent's turn user and its runner both read and write the tree, now and for new files.
    -P: a symlink inside is never followed."""
    spec = ",".join([f"u:{turn_user_name}:rwX", f"u:{runner_user}:rwX", "m::rwx",
                     f"d:u:{turn_user_name}:rwX", f"d:u:{runner_user}:rwX", "d:m::rwx"])
    res = run(["setfacl", "-R", "-P", "-m", spec, str(path)], capture_output=True, text=True, timeout=900)
    if res.returncode != 0:
        raise Refused(f"Couldn't share the agent's folder with its turns ({(res.stderr or '').strip()[:200]}).")


def adopt(root: pathlib.Path, runner: dict, slug: str, kind: str, name: str = "", *,
          run=subprocess.run, grant=grant_both) -> pathlib.Path:
    """Move one of an agent's folders to root's side and leave a symlink where it was. Idempotent:
    a folder already adopted is left as it is. -> where it now lives."""
    if kind not in ADOPT_KINDS:
        raise Refused("That isn't a folder the turn broker adopts.")
    pattern = ADOPT_KINDS[kind][1]
    if (pattern is None and name) or (pattern is not None and not pattern.fullmatch(name or "")):
        raise Refused("That isn't a name the turn broker adopts.")
    if kind == "dot" and _NOT_A_DOT.fullmatch(slug):
        raise Refused("That folder isn't the agent's alone.")
    home = pathlib.Path(runner.get("home") or "")
    uid, gid, rid = runner.get("uid"), runner.get("gid"), runner["id"]
    if not home.is_absolute() or type(uid) is not int or type(gid) is not int or uid <= 0:
        raise Refused("That runner has no home the broker knows.")
    dest = adopted_path(root, rid, slug, kind, name)
    state = agent_state(root, rid, slug)
    _root_dirs(root, runner_root(root, rid), state.parent)
    if not state.is_dir():
        _root_dirs(state)
    if os.geteuid() == 0:
        close_state(state, turn_user(rid, slug), runner["user"], run)
    _root_dirs(dest.parent)
    *parents, leaf = adopted_rel(kind, slug, name).split("/")
    pfd = _open_parent(home, parents, uid, gid)
    try:
        try:
            st = os.lstat(leaf, dir_fd=pfd)
        except FileNotFoundError:
            st = None
        if st is not None and stat.S_ISLNK(st.st_mode):
            if os.readlink(leaf, dir_fd=pfd) == str(dest) and dest.is_dir() and not dest.is_symlink():
                if kind in REGRANT_KINDS:
                    grant(dest, turn_user(rid, slug), runner["user"], run)
                return dest
            raise Refused("That folder is a link the turn broker didn't make.")
        if st is not None and (not stat.S_ISDIR(st.st_mode) or st.st_uid != uid):
            raise Refused("That isn't a folder of the runner's.")
        if st is not None and kind in ORPHAN_KINDS and dest.is_dir() and not dest.is_symlink():
            # The runner let go of the old folder and has made it again: the old one waits out its
            # grace under another name (a turn may still have it mounted).
            aside = dest.with_name(f"{dest.name[:200]}.gone-{time.time_ns()}")
            os.rename(dest, aside)
            os.utime(aside)
        if st is not None and os.path.lexists(dest):
            raise Refused("That folder is adopted already and also back in the runner's home.")
        if st is not None:
            try:
                os.rename(leaf, str(dest), src_dir_fd=pfd)
            except OSError as exc:
                raise Refused(f"Couldn't move the folder ({exc.strerror}).") from None
            got = os.lstat(dest)
            if not stat.S_ISDIR(got.st_mode) or got.st_uid != uid:
                os.rename(str(dest), leaf, dst_dir_fd=pfd)
                raise Refused("That folder changed while it was being moved.")
        elif not dest.exists():
            dest.mkdir(mode=0o700)
            os.chown(dest, uid, gid)
        os.symlink(str(dest), leaf, dir_fd=pfd)
        os.chown(leaf, uid, gid, dir_fd=pfd, follow_symlinks=False)
    finally:
        os.close(pfd)
    grant(dest, turn_user(rid, slug), runner["user"], run)
    _log(f"runner {rid}: adopted {kind} {name or slug} for {slug}")
    return dest


def release(root: pathlib.Path, runner: dict, slug: str, *, keep_orphans: bool = False,
            run=subprocess.run, grant=grant_both) -> list[str]:
    """Undo `adopt` for one agent: every adopted folder back where it was, its symlink gone. The
    rollback for a box that turns turn users off. -> what moved back."""
    home = pathlib.Path(runner["home"])
    state = agent_state(root, runner["id"], slug)
    moved = []
    for kind in ADOPT_KINDS:
        base = state / kind
        if not base.is_dir():
            continue
        for entry in sorted(base.iterdir()):
            if ".gone-" in entry.name:
                continue   # the runner let go of it, and made that folder again
            name = "" if entry.name == "_" else entry.name
            *parents, leaf = adopted_rel(kind, slug, name).split("/")
            pfd = _open_parent(home, parents, runner["uid"], runner["gid"])
            try:
                try:
                    st = os.lstat(leaf, dir_fd=pfd)
                except FileNotFoundError:
                    st = None
                if st is not None and stat.S_ISLNK(st.st_mode) and os.readlink(leaf, dir_fd=pfd) == str(entry):
                    os.unlink(leaf, dir_fd=pfd)
                    st = None
                if st is not None and kind == "agent" and stat.S_ISDIR(st.st_mode) and not keep_orphans:
                    # The runner's own clone steps aside: the worktrees hang off the agent's.
                    os.rename(leaf, f".{leaf}.runner-{time.time_ns()}", src_dir_fd=pfd, dst_dir_fd=pfd)
                    grant(entry, turn_user(runner["id"], slug), runner["user"], run)
                    st = None
                if st is None:
                    os.rename(str(entry), leaf, dst_dir_fd=pfd)
                    moved.append(f"{kind}:{name or slug}")
                elif not keep_orphans:
                    _log(f"release: {home}/{'/'.join([*parents, leaf])} exists; leaving {entry}")
            finally:
                os.close(pfd)
    # A worktree made while the clone was here names its gitdir by the clone's path here.
    trees = [str(home / adopted_rel(kind, slug, name)) for kind, _, name in (m.partition(":") for m in moved)
             if kind in ("session", "worktree")]
    if trees and "agent:" + slug in moved:
        res = run(["git", "-C", str(home / adopted_rel("agent", slug, "")), "worktree", "repair", *trees],
                  user=runner["uid"], group=runner["gid"], extra_groups=[], capture_output=True, text=True,
                  env={"PATH": "/usr/local/bin:/usr/bin:/bin", "HOME": str(home)})
        if res.returncode != 0:
            _log(f"release: {slug}'s worktrees not repaired ({(res.stderr or '').strip()[:200]})")
    return moved


def mirror_binds(root: pathlib.Path, runner: dict, slug: str, cwd: str) -> tuple[list, list]:
    """(read-write (source, dest) mounts, dest paths) for one turn of `slug` in `cwd`: the agent's
    clone and gog home, and the session and transcripts of THIS cwd only. Raises Refused unless the
    cwd is in a folder of this agent's that was adopted (its real path proves it)."""
    if not runner.get("home"):
        raise Refused("A turn runs inside a folder of its own agent's.")
    home = pathlib.Path(runner["home"])
    rid = runner["id"]
    state = agent_state(root, rid, slug)
    real = os.path.realpath(cwd)
    found = None
    for kind in CWD_KINDS:
        base = state / kind
        if not base.is_dir():
            continue
        for entry in base.iterdir():
            name = "" if entry.name == "_" else entry.name
            mirror = home / adopted_rel(kind, slug, name)
            if _under(real, entry) and _under(cwd, mirror):
                found = (kind, name)
    if found is None:
        raise Refused("A turn runs inside a folder of its own agent's.")
    want = [("agent", ""), *((kind, "") for kind in OWN_KINDS)]
    if found[0] != "agent":
        want.append(found)
    want.append(("transcripts", encode_project_dir(os.path.normpath(cwd))))
    binds = []
    for kind, name in want:
        src = adopted_path(root, rid, slug, kind, name)
        if src.is_dir() and not src.is_symlink():
            binds.append((str(src), str(home / adopted_rel(kind, slug, name))))
    return binds, [d for _s, d in binds]


#: Where a turn sees its runner's clone of its agent, read-only (`agent_git.SOURCE`).
CLONE_SOURCE = "/run/canopy-agent-clone"


def own_clone(root: pathlib.Path, runner_id: str, slug: str, uid: int, gid: int) -> pathlib.Path:
    """The folder of the agent's own clone, made empty (`agent_git.py` fills it) if there is none."""
    dest = adopted_path(root, runner_id, slug, "agent")
    state = agent_state(root, runner_id, slug)
    _root_dirs(root, runner_root(root, runner_id), state.parent)
    if not state.is_dir():
        _root_dirs(state)
    _root_dirs(dest.parent)
    if not dest.exists():
        dest.mkdir(mode=0o700)
        os.chown(dest, uid, gid)
    return dest


def _shared_with(path: pathlib.Path, uid: int) -> bool:
    """Does what is made in this folder already go to `uid` (its default ACL names that user)?"""
    try:
        acl = os.getxattr(path, "system.posix_acl_default", follow_symlinks=False)
    except OSError:
        return False
    return any(tag == 2 and who == uid for tag, _perm, who in struct.iter_unpack("<HHI", acl[4:]))


def clone_source(runner: dict, slug: str, uid: int, *, run=subprocess.run) -> list[tuple[str, str]]:
    """The read-only mount of the runner's clone of this agent, readable by the agent's user. The ACL
    is set AS THE RUNNER, whose files they are. [] when the runner has none."""
    clone = pathlib.Path(runner["home"]) / adopted_rel("agent", slug, "")
    try:
        st = os.lstat(clone)
    except OSError:
        return []
    if not stat.S_ISDIR(st.st_mode) or st.st_uid != runner["uid"]:
        return []
    if not _shared_with(clone, uid):
        user = turn_user(runner["id"], slug)
        res = run(["setfacl", "-R", "-P", "-m", f"u:{user}:rX,d:u:{user}:rX", str(clone)], user=runner["uid"],
                  group=runner["gid"], extra_groups=[], capture_output=True, text=True, timeout=300)
        if res.returncode != 0:
            raise Refused(f"Couldn't let the agent read its clone ({(res.stderr or '').strip()[:200]}).")
    return [(str(clone), CLONE_SOURCE)]


def gc_orphans(root: pathlib.Path, runner: dict, *, now: float | None = None) -> list[str]:
    """Adopted folders of a turn's (ORPHAN_KINDS) the runner no longer links to (its sweep removed
    the link, and set the folder's time to then) go once ADOPTED_GRACE_SECONDS have passed."""
    now = now or time.time()
    home = pathlib.Path(runner["home"])
    gone = []
    agents = runner_root(root, runner["id"]) / "agents"
    if not agents.is_dir():
        return gone
    for state in agents.iterdir():
        for kind in ORPHAN_KINDS:
            base = state / kind
            if not base.is_dir():
                continue
            for entry in base.iterdir():
                link = home / adopted_rel(kind, state.name, entry.name)
                try:
                    linked = os.readlink(link) == str(entry)
                except OSError:
                    linked = False
                if not linked and now - entry.stat().st_mtime > ADOPTED_GRACE_SECONDS:
                    shutil.rmtree(entry, ignore_errors=True)
                    gone.append(f"{state.name}/{kind}/{entry.name}")
    return gone


# ── a conversation's /tmp ────────────────────────────────────────────────────
#
# A turn's /tmp is its conversation's: not the box's (other agents' files are there), and not one
# made for the attempt. What a turn leaves in /tmp (a clone it is working in, Claude Code's
# scratchpad) is there for the conversation's next turn, as for a turn run as the runner.

#: How long a conversation's temp folder may go untouched: as the runner's own sweep; longer when it
#: holds a git repo (work there may exist nowhere else); shorter on a disk that is filling up.
TMP_MAX_AGE_SECONDS = 72 * 3600
TMP_REPO_MAX_AGE_SECONDS = 168 * 3600
TMP_PRESSURE_AGE_SECONDS = 24 * 3600
TMP_PRESSURE_PCT = 85
TMP_GC_EVERY = 3600
_TMP_GC = {"at": 0.0}


def tmp_binds(root: pathlib.Path, runner: dict, slug: str, cwd: str, uid: int, gid: int, *,
              mkdir) -> list[tuple[str, str]]:
    """(source, dest) for the /tmp and /var/tmp of the conversation in `cwd`: in a folder of
    root's, the turn user's own."""
    base = agent_state(root, runner["id"], slug) / "tmp"
    conversation = base / encode_project_dir(os.path.normpath(cwd))[:255]
    _root_dirs(base, conversation)
    out = []
    for leaf, dest in (("tmp", "/tmp"), ("var-tmp", "/var/tmp")):
        mkdir(conversation / leaf, uid, gid, 0o700)
        out.append((str(conversation / leaf), dest))
    return out


def _newest_mtime(path: pathlib.Path, enough: float) -> tuple[float, bool]:
    """(newest mtime under `path`, whether it holds a git repo). Stops at one past `enough`."""
    newest, repo = os.lstat(path).st_mtime, False
    for top, dirs, files in os.walk(path, onerror=lambda e: None):
        if newest >= enough:
            break
        repo = repo or ".git" in dirs or ".git" in files
        for name in dirs + files:
            with contextlib.suppress(OSError):
                newest = max(newest, os.lstat(os.path.join(top, name)).st_mtime)
    return newest, repo


def _disk_pct(path: pathlib.Path) -> float:
    use = shutil.disk_usage(path)
    return 100 * use.used / use.total


def gc_tmp(root: pathlib.Path, runner: dict, *, now: float | None = None, disk_pct=_disk_pct) -> list[str]:
    """Remove the temp folders of conversations idle past their age."""
    now = now or time.time()
    gone = []
    agents = runner_root(root, runner["id"]) / "agents"
    for state in sorted(agents.iterdir()) if agents.is_dir() else []:
        base = state / "tmp"
        for entry in sorted(base.iterdir()) if base.is_dir() else []:
            plain, with_repo = TMP_MAX_AGE_SECONDS, TMP_REPO_MAX_AGE_SECONDS
            if disk_pct(root) >= TMP_PRESSURE_PCT:
                plain, with_repo = TMP_PRESSURE_AGE_SECONDS, TMP_MAX_AGE_SECONDS
            newest, repo = _newest_mtime(entry, now - plain)
            if now - newest > (with_repo if repo else plain):
                shutil.rmtree(entry, ignore_errors=True)
                gone.append(f"{state.name}/tmp/{entry.name}")
    return gone


# ── a turn user's network, on a runner whose egress is locked ────────────────
#
# A locked runner's own uid may only reach its proxy (cloud_runner.egress_rules); a turn user has
# a uid of its own, which those rules do not name. So its rules live here, in a chain of the
# broker's (cloud_runner flushes its own every sync): lo to the runner's proxy port, and nothing
# else. Whether the runner is locked is root's record (egress.state.json), never the request; no
# record counts as locked. `sync_turn_egress` runs at every spawn and every minute.

TURN_EGRESS_CHAIN = "CANOPY-TURN-EGRESS"
_EGRESS_LOCK = threading.Lock()   # iptables refuses while another holds its lock
EGRESS_STATE_FILE = pathlib.Path(os.environ.get("CANOPY_EGRESS_STATE_FILE", "/etc/canopy-runner/egress.state.json"))
EGRESS_PORT_BASE = 20000


def runner_locked(runner_id: str, path: pathlib.Path | None = None) -> bool:
    try:
        applied = json.loads((path or EGRESS_STATE_FILE).read_text()).get("applied") or {}
    except (OSError, ValueError, AttributeError):
        return True
    return applied.get(runner_id) is not False


def egress_port(uid: int) -> int:
    return EGRESS_PORT_BASE + int(uid) % 10000


def turn_egress_rules(turn_uid: int, runner_uid: int, locked: bool) -> list[list[str]]:
    if not locked:
        return []
    own = ["-m", "owner", "--uid-owner", str(turn_uid)]
    return [[*own, "-o", "lo", "-p", "tcp", "--dport", str(egress_port(runner_uid)), "-j", "RETURN"],
            [*own, "-j", "REJECT"]]


def sync_turn_egress(turn_uid: int, runner_uid: int, locked: bool, *, run=subprocess.run) -> None:
    """This turn user's rules, as they must be now. Raises Refused if a locked one can't be set."""
    with _EGRESS_LOCK:
        _sync_turn_egress(turn_uid, turn_egress_rules(turn_uid, runner_uid, locked), locked, run)


def _sync_turn_egress(turn_uid: int, want: list, locked: bool, run) -> None:
    tools = ["iptables"] + (["ip6tables"] if shutil.which("ip6tables") else [])
    for tool in tools:
        try:
            run([tool, "-N", TURN_EGRESS_CHAIN], capture_output=True)
            if run([tool, "-C", "OUTPUT", "-j", TURN_EGRESS_CHAIN], capture_output=True).returncode != 0:
                if run([tool, "-I", "OUTPUT", "1", "-j", TURN_EGRESS_CHAIN], capture_output=True).returncode != 0:
                    raise Refused(f"{tool} would not take the turn users' chain.")
            listed = run([tool, "-S", TURN_EGRESS_CHAIN], capture_output=True, text=True).stdout or ""
            mine = [line.split()[2:] for line in listed.splitlines()
                    if line.startswith(f"-A {TURN_EGRESS_CHAIN} ") and f"--uid-owner {turn_uid} " in line + " "]
            if mine == want:
                continue
            for rule in mine:
                run([tool, "-D", TURN_EGRESS_CHAIN, *rule], capture_output=True)
            for rule in want:
                if run([tool, "-A", TURN_EGRESS_CHAIN, *rule], capture_output=True).returncode != 0:
                    raise Refused(f"{tool} refused a turn user's egress rule.")
        except OSError as exc:
            if locked:
                raise Refused(f"Couldn't set the turn user's egress ({exc}).") from None


#: A turn user's own download caches: trimmed this often, when no process of its is running, to
#: these sizes. Every agent has a home of its own, so a machine holds one of each per agent.
CACHES_EVERY = 3600
CACHE_LIMITS = ("--npm-max-mb", "200", "--uv-max-mb", "500", "--unused-days", "3")


def uid_running(uid: int, *, proc: pathlib.Path = pathlib.Path("/proc")) -> bool:
    """Has this user a process? True when it cannot be known."""
    try:
        pids = [p for p in os.listdir(proc) if p.isdigit()]
    except OSError:
        return True
    for pid in pids:
        with contextlib.suppress(OSError):
            if os.stat(proc / pid).st_uid == uid:
                return True
    return not pids


#: When each turn user's home was last looked after. One that is busy is asked again a minute later,
#: not an hour later: an agent at work most of the day has few idle moments.
_CARED_FOR: dict[str, float] = {}
CARE_LOOP_SECONDS = 60
SWEEP_HOME_SECONDS = 900


class _Locks:
    """A lock per agent of a runner: two agents' turns start at once, one agent's one by one."""

    def __init__(self):
        self._all: dict[tuple, threading.Lock] = {}
        self._guard = threading.Lock()

    def of(self, runner_id: str, slug: str) -> threading.Lock:
        with self._guard:
            return self._all.setdefault((runner_id, slug), threading.Lock())


AGENT_LOCKS = _Locks()


def agent_argv(user: str, home: pathlib.Path, runner_home: str, unit: str, command: list, *, seconds: int,
               rw: list | tuple = (), ro: list | tuple = (), env: dict | None = None,
               quiet: bool = False) -> list:
    """The `systemd-run` for something the broker does AS an agent between its turns. It runs git in
    the agent's clones, and git runs what a clone's config names: so it is the agent's user, in a
    sandbox like its turns' and with no network. The home and `rw` are mounted where its turns see
    them, because a worktree names its clone by that path."""
    binds = [(str(home), runner_home), *rw]
    props = [
        "NoNewPrivileges=yes", "ProtectSystem=strict", "ProtectHome=tmpfs", "PrivateTmp=yes",
        "PrivateNetwork=yes", "ProtectKernelTunables=yes", "ProtectKernelModules=yes",
        "ProtectControlGroups=yes", "RestrictSUIDSGID=yes", "LockPersonality=yes", "UMask=0007",
        "KillMode=control-group", f"RuntimeMaxSec={seconds}",
        *(("Nice=19", "IOSchedulingClass=idle") if quiet else ()),
        "ReadWritePaths=" + " ".join(f"-{p}" for pair in binds for p in pair),
        "InaccessiblePaths=" + " ".join(f"-{p}" for p in HIDDEN),
        "TemporaryFileSystem=/run/canopy", "BindPaths=" + " ".join(f"{src}:{dest}" for src, dest in binds),
        *(["BindReadOnlyPaths=" + " ".join(f"{src}:{dest}" for src, dest in ro)] if ro else []),
    ]
    env = {"HOME": runner_home, "LANG": "C.UTF-8",
           "PATH": f"{SHARED_PREFIX}/current/bin:/usr/local/bin:/usr/bin:/bin", **(env or {})}
    return ["systemd-run", "--quiet", "--collect", "--wait", "--pipe", f"--unit={unit}", f"--uid={user}",
            f"--gid={user}", "--working-directory=/", *(f"--setenv={k}={v}" for k, v in env.items()),
            *(f"--property={p}" for p in props), "--", "/usr/bin/python3", *command]


def _said(res) -> dict:
    """The JSON line a command run with `agent_argv` ends with. Raises ValueError with why not."""
    lines = (res.stdout or "").strip().splitlines()
    try:
        out = json.loads(lines[-1])
    except (IndexError, ValueError):
        raise ValueError((res.stderr or "").strip()[-200:] or f"exit {res.returncode}") from None
    if not isinstance(out, dict) or out.get("error"):
        raise ValueError(str(out.get("error") if isinstance(out, dict) else out)[:300])
    return out


#: The folders a sweep of an agent's own work covers, beside its home: its clone, every chat's and
#: turn's folder, and the transcripts that say how lately each was used.
SWEPT_KINDS = {"agent": "agents/{slug}", "session": "work/sessions", "worktree": "work/agents/{slug}",
               "transcripts": ".claude/projects"}


def sweep_home_argv(user: str, home: pathlib.Path, runner_home: str, unit: str, state: pathlib.Path) -> list:
    """The `systemd-run` for a sweep of an agent's own work folders (`cloud_runner.py --sweep-home`)."""
    folders = [(state / kind / "_" if kind == "agent" else state / kind, rel.format(slug=state.name))
               for kind, rel in SWEPT_KINDS.items()]
    return agent_argv(user, home, runner_home, unit, [RELAY, "--sweep-home"], seconds=SWEEP_HOME_SECONDS,
                      rw=[(str(src), f"{runner_home}/{rel}") for src, rel in folders if src.is_dir()],
                      env={"WORK_DIR": f"{runner_home}/work", "AGENT_ROOT": f"{runner_home}/agents",
                           "SCRATCH_ROOT": "/tmp"}, quiet=True)


def let_go(root: pathlib.Path, runner: dict, slug: str, names: list, since: float) -> list[str]:
    """Take away the links to an agent's idle chats' folders, as the runner does when it is done with
    one: `gc_orphans` removes the folders after their grace. Not one the runner has given a turn after
    `since`, when the sweep began (`cloud_runner._mark_used`). -> the names."""
    gone = []
    for name in names if isinstance(names, list) else []:
        if not isinstance(name, str) or not ADOPT_KINDS["session"][1].fullmatch(name):
            continue
        dest = adopted_path(root, runner["id"], slug, "session", name)
        if not dest.is_dir() or dest.is_symlink() or dest.stat().st_mtime >= since:
            continue
        *parents, leaf = adopted_rel("session", slug, name).split("/")
        pfd = _open_parent(pathlib.Path(runner["home"]), parents, runner["uid"], runner["gid"])
        try:
            if os.readlink(leaf, dir_fd=pfd) == str(dest):
                os.unlink(leaf, dir_fd=pfd)
                os.utime(dest)
                gone.append(name)
        except OSError:
            pass   # the runner let go of it itself
        finally:
            os.close(pfd)
    return gone


def sweep_home(root: pathlib.Path, runner: dict, slug: str, *, run=subprocess.run, busy=None) -> dict:
    """Sweep one idle agent's work folders, its chats' among them. -> {at, freed, kept, error?}, also left for the
    runner's `turn_users` check in `<runner>/sweeps.json`."""
    user, home = turn_user(runner["id"], slug), turn_home(root, runner["id"], slug)
    row = {"at": int(time.time()), "freed": 0, "kept": 0}
    state = agent_state(root, runner["id"], slug)
    try:
        st = os.stat(home)
        own_mount_parents(home, [rel.format(slug=slug) for rel in SWEPT_KINDS.values()], st.st_uid, st.st_gid)
        out = _said(run(sweep_home_argv(user, home, runner["home"], f"canopy-sweep-{user}", state),
                        capture_output=True, text=True, timeout=SWEEP_HOME_SECONDS + 60))
        with AGENT_LOCKS.of(runner["id"], slug):   # no turn of the agent's is being started
            if not (busy or uid_running)(st.st_uid):
                let_go(root, runner, slug, out.get("sessions") or [], row["at"])
        row.update(freed=int(out["freed"]), kept=len(out["kept"]))
        for why in out["kept"]:
            _log(f"runner {runner['id']}: {slug}'s old folder kept: {str(why)[:200]!r}")
    except (OSError, ValueError, TypeError, KeyError, Refused, subprocess.SubprocessError) as exc:
        row["error"] = str(exc)[:200]
        _log(f"runner {runner['id']}: {slug}'s work folders not swept: {exc}")
    record = runner_root(root, runner["id"]) / "sweeps.json"
    try:
        rows = json.loads(record.read_text())
    except (OSError, ValueError):
        rows = {}
    rows = rows if isinstance(rows, dict) else {}
    rows[slug] = row
    with contextlib.suppress(OSError):
        tmp = record.with_suffix(".new")
        tmp.write_text(json.dumps(rows))
        os.chmod(tmp, 0o644)
        os.replace(tmp, record)
    return row


def trim_caches(root: pathlib.Path, runners, *, run=subprocess.run, running=uid_running,
                script: pathlib.Path | None = None, now: float | None = None, sweep=sweep_home) -> list[str]:
    """Trim each idle agent's caches (prune_caches.py, installed beside this file) AS ITS TURN
    USER: the home is that user's to write, so root follows nothing in it. Then sweep its work
    folders (`sweep_home`). Each home at most every CACHES_EVERY. -> whose were trimmed."""
    now = time.time() if now is None else now
    script = script or pathlib.Path(os.path.abspath(__file__)).with_name("prune_caches.py")
    if not script.is_file():
        return []
    done = []
    path = f"{SHARED_PREFIX}/current/bin:/usr/local/bin:/usr/bin:/bin"
    for runner in runners().values():
        homes = runner_root(root, runner["id"]) / "home"
        for home in sorted(homes.iterdir()) if homes.is_dir() else []:
            try:
                pw = pwd.getpwnam(turn_user(runner["id"], home.name))
            except KeyError:
                continue
            if now - _CARED_FOR.get(home.name + "@" + runner["id"], 0) < CACHES_EVERY or running(pw.pw_uid):
                continue
            _CARED_FOR[home.name + "@" + runner["id"]] = now
            try:
                run(["/usr/bin/python3", "-I", str(script), "--home", str(home), "--idle", *CACHE_LIMITS],
                    user=pw.pw_uid, group=pw.pw_gid, extra_groups=[], cwd="/", capture_output=True, timeout=900,
                    env={"HOME": str(home), "PATH": path, "LANG": "C.UTF-8"})
                done.append(home.name)
            except (OSError, subprocess.SubprocessError) as exc:
                _log(f"runner {runner['id']}: {home.name}'s caches not trimmed: {exc}")
            if runner.get("home") and not running(pw.pw_uid):
                sweep(root, runner, home.name, run=run)
    return done


#: The shared toolchain's service (`shared_env.SERVICE`), and how often a lagging canopy may start it.
SHARED_ENV_UNIT = "canopy-shared-env.service"
CANOPY_STEP_EVERY = 300
_CANOPY_STEP = {"at": 0.0}
_VERSION = re.compile(r'^version\s*=\s*"(\d+(?:\.\d+){1,3})"', re.M)


def _runner_canopy_version(home: pathlib.Path) -> tuple:
    """The version of a runner's canopy plugin clone, () when unknown. The file is the runner's to
    write: only a plain file is read, a little of it, and only a version is taken from it."""
    try:
        fd = os.open(home / ".claude/plugins/marketplaces/canopy/pyproject.toml",
                     os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    except OSError:
        return ()
    try:
        text = os.read(fd, 16384).decode(errors="replace") if stat.S_ISREG(os.fstat(fd).st_mode) else ""
    finally:
        os.close(fd)
    found = _VERSION.search(text)
    return tuple(int(n) for n in found[1].split(".")) if found else ()


def _shared_canopy_version(prefix: pathlib.Path) -> tuple:
    """The version of the canopy CLI in the current shared toolchain, () when there is none."""
    for info in (prefix / "current" / "uv-tools" / "canopy" / "lib").glob("*/site-packages/canopy-*.dist-info"):
        version = info.name.removeprefix("canopy-").removesuffix(".dist-info")
        if re.fullmatch(r"\d+(\.\d+){1,3}", version):
            return tuple(int(n) for n in version.split("."))
    return ()


def keep_canopy_in_step(runners, *, run=subprocess.run, now: float | None = None,
                        prefix: pathlib.Path | None = None) -> bool:
    """Rebuild the shared toolchain now, not at its hourly tick, when a runner's canopy plugin is
    newer than the CLI in it: until then no turn user can send email. -> was a rebuild asked for."""
    now = time.time() if now is None else now
    have = _shared_canopy_version(prefix or SHARED_PREFIX)
    if not have or now - _CANOPY_STEP["at"] < CANOPY_STEP_EVERY:
        return False
    if not any(_runner_canopy_version(pathlib.Path(r["home"])) > have
               for r in runners().values() if r.get("home")):
        return False
    _CANOPY_STEP["at"] = now
    _log("the shared canopy CLI is older than a runner's canopy plugin: rebuilding the shared toolchain")
    run(["systemctl", "start", "--no-block", SHARED_ENV_UNIT], capture_output=True)
    return True


def maintain(root: pathlib.Path, runners, *, run=subprocess.run, now: float | None = None) -> None:
    """Every minute: each known turn user's egress as its runner's is now, and orphans gone."""
    for runner_uid, runner in runners().items():
        homes = runner_root(root, runner["id"]) / "home"
        for agent_home in (homes.iterdir() if homes.is_dir() else []):
            try:
                pw = pwd.getpwnam(turn_user(runner["id"], agent_home.name))
                sync_turn_egress(pw.pw_uid, runner_uid, runner_locked(runner["id"]), run=run)
            except (KeyError, Refused) as exc:
                if isinstance(exc, Refused):
                    _log(f"runner {runner['id']}: {agent_home.name}: {exc}")
        agents = runner_root(root, runner["id"]) / "agents"
        for state in (agents.iterdir() if agents.is_dir() and os.geteuid() == 0 else []):
            try:   # one adopted before its folder was closed, on a box with no turn since
                user = turn_user(runner["id"], state.name)
                pwd.getpwnam(user)
                close_state(state, user, runner["user"], run)
            except (OSError, KeyError, Refused) as exc:
                _log(f"runner {runner['id']}: {state.name}'s folder not closed: {exc}")
        with contextlib.suppress(OSError, KeyError):
            gc_orphans(root, runner, now=now)
        share = runner_root(root, runner["id"]) / "share"
        with contextlib.suppress(OSError):
            if share.is_dir():
                _prune_farms(share, now=now)
    with contextlib.suppress(OSError):
        keep_canopy_in_step(runners, run=run)
    if time.time() - _TMP_GC["at"] >= TMP_GC_EVERY:
        _TMP_GC["at"] = time.time()
        for runner in runners().values():
            with contextlib.suppress(OSError):
                gc_tmp(root, runner, now=now)


# ── a turn's own files, outside its agent's folders ──────────────────────────
#
# A turn reads a few files the runner writes for it and nothing else of the runner's: its secrets
# (CANOPY_AGENT_ENV_FILE, under /run/canopy/<runner uid>), who is asking (CANOPY_CALLER) and its
# connections' MCP config (`--mcp-config`). Every other runner path a turn's environment names
# (the runner's token, state, gog secret) stays out of sight: that is the point of a turn user.
# Each named file is copied AS THE RUNNER (it reads nothing the runner couldn't) into the attempt,
# taken over by root before it is looked at (so the runner cannot swap in a link), handed to the
# turn user alone, and mounted read-only at the path the turn was given.

TURN_FILE_ENV = ("CANOPY_AGENT_ENV_FILE", "CANOPY_CALLER")
TURN_FILE_FLAGS = ("--mcp-config",)


def turn_login_paths(home: pathlib.Path, turn: str, env: dict) -> list[str]:
    """The canopy login files the runner left for this turn, those there are: its own login, a
    colleague's (a turn they asked for runs as them) and its chat's key. canopy's MCP servers find
    them by path; without its own a turn acted with the agent's stored login, and one a colleague
    asked for was refused."""
    root = home / ".canopy"
    named = [("agent-token/turn", turn, "token"), ("scoped/turn", env.get("CANOPY_SCOPED_TURN") or "", "token"),
             ("chat/chat", env.get("CANOPY_CHAT_SESSION") or "", "key")]
    paths = [root / folder / f"{name}.{ext}" for folder, name, ext in named if _LOGIN_NAME.fullmatch(name)]
    return [str(p) for p in paths if os.path.lexists(p)]


_LOGIN_NAME = re.compile(r"[0-9a-fA-F-]{8,64}")


def turn_file_paths(env: dict, argv: list) -> list[str]:
    paths = [env[k] for k in TURN_FILE_ENV if env.get(k)]
    for i, word in enumerate(argv[:-1]):
        if word in TURN_FILE_FLAGS:
            paths.append(argv[i + 1])
    return [os.path.normpath(p) for p in paths if os.path.isabs(p)]


def snapshot_files(paths: list, runner: dict, files: pathlib.Path, turn_uid: int, turn_gid: int, *,
                   run=subprocess.run) -> list[tuple[str, str]]:
    """(copy, path) read-only mounts for the turn's own files, copied into `files`: a new folder of
    root's in a folder of root's, so nobody can rename or replace what is mounted from it. Raises
    Refused for a path outside the runner's home and its /run/canopy folder, or one that isn't a plain file."""
    home, uid, gid = pathlib.Path(runner["home"]), runner["uid"], runner["gid"]
    roots = (home, pathlib.Path("/run/canopy") / str(uid))
    out: list[tuple[str, str]] = []
    paths = list(dict.fromkeys(paths))
    if not paths:
        return out
    if not all(any(_under(p, r) for r in roots) for p in paths):
        raise Refused("A turn's file is the runner's own, in its home or its /run/canopy folder.")

    def strip_acl(p: pathlib.Path) -> None:
        try:
            res = run(["setfacl", "-b", str(p)], capture_output=True)
        except OSError:
            raise Refused("No setfacl on this box.") from None
        if res.returncode != 0:
            raise Refused("Couldn't take a turn's file over.")

    files.mkdir(mode=0o755)
    os.chmod(files, 0o755)
    for i, path in enumerate(paths):
        if not any(_under(path, r) for r in roots):
            raise Refused("A turn's file is the runner's own, in its home or its /run/canopy folder.")
        d = files / str(i)
        d.mkdir(mode=0o700)
        os.chown(d, uid, gid)
        name = pathlib.PurePath(path).name
        res = run(["cp", "-L", "--no-preserve=all", "--", path, str(d / name)], user=uid, group=gid,
                  extra_groups=[], capture_output=True, text=True, timeout=60)
        if res.returncode != 0:
            raise Refused(f"Couldn't copy a file the turn needs ({(res.stderr or '').strip()[:200]}).")
        # Root's before anything is read off it: the runner can no longer change what is in it.
        if os.geteuid() == 0:
            os.chown(d, 0, 0)
        os.chmod(d, 0o755)
        st = os.lstat(d / name)
        if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
            raise Refused("A file the turn needs isn't a plain file.")
        strip_acl(d / name)
        os.chown(d / name, turn_uid, turn_gid, follow_symlinks=False)
        os.chmod(d / name, 0o400)
        out.append((str(d / name), path))
    return out


#: Folders of the runner's ~/.canopy that hold only files named for one turn or chat.
PER_TURN_FOLDER = re.compile(r"agent-token/turn|scoped/turn|chat/chat|caller|mcp/[a-z0-9][a-z0-9-]*")


def folder_mounts(files: list, runner_home: pathlib.Path) -> list[tuple[str, str]]:
    """`snapshot_files`' mounts, with a per-turn file's FOLDER mounted rather than the file. A file's
    mount point is an empty file systemd leaves in the agent's home: one per turn, for good, naming
    the turn to every later one. A folder's is the same folder each time."""
    state = runner_home / ".canopy"
    parents = [os.path.dirname(dest) for _src, dest in files]
    return [(os.path.dirname(src), parent)
            if parents.count(parent) == 1 and _under(parent, state)
            and PER_TURN_FOLDER.fullmatch(os.path.relpath(parent, state)) else (src, dest)
            for (src, dest), parent in zip(files, parents, strict=True)]


def git_safe_env(env: dict) -> dict:
    """The turn user runs git in a clone the runner owns: tell git it's safe (no `dubious
    ownership`), added after whatever GIT_CONFIG_* the runner already set."""
    n = int(env.get("GIT_CONFIG_COUNT") or 0) if str(env.get("GIT_CONFIG_COUNT") or "0").isdigit() else 0
    return {**env, "GIT_CONFIG_COUNT": str(n + 1), f"GIT_CONFIG_KEY_{n}": "safe.directory",
            f"GIT_CONFIG_VALUE_{n}": "*"}


# ── root's side effects (injected in tests) ─────────────────────────────────

_USERADD_LOCK = threading.Lock()   # useradd refuses while another holds /etc/passwd


def ensure_user(user: str, home: pathlib.Path, run=subprocess.run) -> tuple:
    try:
        pw = pwd.getpwnam(user)
    except KeyError:
        with _USERADD_LOCK:
            res = run(["useradd", "--system", "--user-group", "--home-dir", str(home), "--no-create-home",
                       "--shell", "/usr/sbin/nologin", "--comment", "canopy agent turns", user],
                      capture_output=True, text=True)
        if res.returncode not in (0, 9):
            raise Refused(f"Couldn't make the turn user ({res.stderr.strip()[:200]}).")
        pw = pwd.getpwnam(user)
    return pw.pw_uid, pw.pw_gid


def grant_runner(path: pathlib.Path, runner_user: str, run=subprocess.run) -> None:
    """The runner reads and writes what the turn writes here: an ACL, now and for new files."""
    for spec in (f"u:{runner_user}:rwX", f"d:u:{runner_user}:rwX", "m::rwx", "d:m::rwx"):
        res = run(["setfacl", "-m", spec, str(path)], capture_output=True, text=True)
        if res.returncode != 0:
            raise Refused(f"Couldn't share the turn's folder with the runner ({res.stderr.strip()[:200]}).")


def make_dir(path: pathlib.Path, uid: int, gid: int, mode: int) -> None:
    """A folder of `uid`'s, only ever in a folder of root's: anyone else who could write there could
    swap a link in between the lines below."""
    path.mkdir(parents=True, exist_ok=True)
    os.chown(path, uid, gid)
    os.chmod(path, mode)


PLUGIN_DATA_REL = ".claude/plugins/data"


def own_mount_parents(home: pathlib.Path, dests: list, uid: int, gid: int) -> None:
    """Every folder above a mount (`dests`, relative to the home) is the turn user's own, and so is
    its ~/.claude/plugins/data.

    Left to systemd those folders are root's, and nothing can be made beside the mount. Claude Code
    makes data/<plugin>-<marketplace> before it runs ANY of that plugin's hooks, and a hook it
    cannot start counts as allowed: every plugin hook, canopy's gating guard included, was silently
    off. uv (~/.local/share/uv), gog and canopy also keep files beside a mount.

    The home is the turn user's to write, so every step is opened without following a link, and
    anything there that isn't a folder is replaced (refusing would run the turn as the runner)."""
    wanted = {tuple(PLUGIN_DATA_REL.split("/"))}
    for dest in dests:
        parts = pathlib.PurePath(dest).parts
        if parts and parts[0] not in ("..", "/"):
            wanted.update(parts[:n] for n in range(1, len(parts)))
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    for parts in sorted(wanted):
        fd = os.open(home, flags)
        try:
            for part in parts:
                try:
                    nfd = os.open(part, flags, dir_fd=fd)
                except OSError:
                    with contextlib.suppress(FileNotFoundError):
                        os.unlink(part, dir_fd=fd)
                    os.mkdir(part, 0o755, dir_fd=fd)
                    nfd = os.open(part, flags, dir_fd=fd)
                os.close(fd)
                fd = nfd
            os.fchown(fd, uid, gid)
            os.fchmod(fd, 0o755)
        finally:
            os.close(fd)


ATTACHMENTS_REL = "work/attachments"


def link_attachments(home: pathlib.Path, target: pathlib.Path) -> None:
    """In the turn's home, ~/work/attachments is a link to the agent's adopted attachments: a turn
    reads the files sent with it, and with an earlier turn, at the paths its prompts name. Called
    once `work` is the turn user's folder (`own_mount_parents`)."""
    parent, leaf = ATTACHMENTS_REL.split("/")
    fd = os.open(home / parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        with contextlib.suppress(OSError):
            if os.readlink(leaf, dir_fd=fd) == str(target):
                return
        with contextlib.suppress(FileNotFoundError):   # a folder a turn made there is kept, aside
            os.rename(leaf, f"{leaf}.{time.time_ns()}", src_dir_fd=fd, dst_dir_fd=fd)
        os.symlink(str(target), leaf, dir_fd=fd)
    finally:
        os.close(fd)


def load_runners(path: str | None = None) -> dict:
    """uid -> {id, user, home, uid, gid} for each runner on this machine."""
    try:
        doc = json.loads(open(path or RUNNERS_FILE).read())
    except (OSError, ValueError):
        return {}
    out = {}
    for r in doc.get("runners") or []:
        uid, rid = r.get("uid"), str(r.get("id") or "")
        if type(uid) is int and uid > 0 and _RUNNER_ID.fullmatch(rid):
            try:
                pw = pwd.getpwuid(uid)
            except KeyError:
                continue
            out[uid] = {"id": rid, "user": r.get("user") or pw.pw_name, "home": str(r.get("home") or pw.pw_dir),
                        "uid": uid, "gid": pw.pw_gid}
    return out


def peer_uid(sock: socket.socket) -> int:
    creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", creds)[1]


def systemd_version(run=subprocess.run) -> int:
    try:
        out = run(["systemctl", "--version"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return 0
    m = re.match(r"systemd (\d+)", out or "")
    return int(m.group(1)) if m else 0


# ── the daemon ──────────────────────────────────────────────────────────────

class Host:
    """What the broker changes on the machine: an agent's Linux user, who owns and may read a folder,
    that user's network. One place, so a test gives a stand-in and nothing else."""

    def __init__(self, run=subprocess.run):
        self.run = run

    def user(self, name: str, home: pathlib.Path) -> tuple:
        return ensure_user(name, home, self.run)

    def folder(self, path: pathlib.Path, uid: int, gid: int, mode: int) -> None:
        make_dir(path, uid, gid, mode)

    def give(self, path: pathlib.Path, uid: int, gid: int) -> None:
        os.chown(path, uid, gid, follow_symlinks=False)

    def open_to(self, path: pathlib.Path, runner_user: str) -> None:
        grant_runner(path, runner_user, self.run)

    def share(self, path: pathlib.Path, turn_user_name: str, runner_user: str, run=None) -> None:
        grant_both(path, turn_user_name, runner_user, self.run)

    def egress(self, uid: int, runner_uid: int, locked: bool) -> None:
        sync_turn_egress(uid, runner_uid, locked, run=self.run)


class TurnBroker:
    """The broker's answers, for a runner the caller has been shown to be. `TurnServer` asks it over
    the socket, and the self check directly."""

    def __init__(self, root: pathlib.Path = TURNS_ROOT, host: Host | None = None):
        self.root = pathlib.Path(root)
        self.host = host or Host()

    def answer(self, req: dict, body: bytes, runner: dict, gone=lambda: False) -> dict:
        """`gone()`: has whoever asked stopped waiting?"""
        if req["op"] == "spawn":
            return self.spawn(req, body, runner, gone)
        return getattr(self, req["op"])(req, runner)

    def status(self, req: dict, runner: dict) -> dict:
        version = systemd_version(self.host.run)
        return {"ok": True, "supported": version >= MIN_SYSTEMD, "systemd": version}

    def _agent(self, runner: dict, slug: str) -> tuple:
        """The agent's user and home on this machine, made if they aren't there. -> (user, home, uid,
        gid). Call it holding the agent's lock."""
        rid, user, home = runner["id"], turn_user(runner["id"], slug), turn_home(self.root, runner["id"], slug)
        uid, gid = self.host.user(user, home)
        for d in (self.root, runner_root(self.root, rid), home.parent):
            self.host.folder(d, 0, 0, 0o755)
        self.host.folder(home, uid, gid, 0o700)
        self.host.open_to(home, runner["user"])
        return user, home, uid, gid

    def _new_attempt(self, runner: dict, turn: str) -> tuple[int, pathlib.Path]:
        """The next attempt's folder. It is root's until everything in it is written, and what it is
        in stays root's: neither the runner nor the turn can put a link in its place."""
        base = turn_dir(self.root, runner["id"], turn)
        for d in (base.parent, base):
            self.host.folder(d, 0, 0, 0o755)
        n = 1
        while (base / f"attempt-{n}").exists():
            n += 1
        if n > MAX_ATTEMPTS:
            raise Refused("That turn has had too many attempts.")
        attempt = base / f"attempt-{n}"
        self.host.folder(attempt, 0, 0, 0o700)
        self.host.open_to(attempt, runner["user"])
        return n, attempt

    def _own_the_way_to(self, home: pathlib.Path, runner_home: pathlib.Path, mounts: list, *more,
                        uid: int, gid: int) -> None:
        """Every folder on the way to a mount in the agent's home is the agent's own."""
        under = [os.path.relpath(d, runner_home) for _s, d in mounts
                 if d != str(runner_home) and _under(d, runner_home)]
        try:
            own_mount_parents(home, [*under, *more], uid, gid)
        except OSError as exc:
            raise Refused(f"Couldn't make the turn's folders ({exc.strerror}).") from None

    def spawn(self, req: dict, body: bytes, runner: dict, gone=lambda: False) -> dict:
        rid, slug, turn, cwd = runner["id"], req["slug"], req["turn"], req["cwd"]
        env = parse_env(body)
        runner_home = pathlib.Path(runner.get("home") or "/nonexistent")
        mirror_binds(self.root, runner, slug, cwd)   # refused before anything is made
        if _under(env.get("CLAUDE_CONFIG_DIR") or "/", runner_home):
            raise Refused("That Claude login is a folder of the runner's, which an agent's own user can't use.")
        with AGENT_LOCKS.of(rid, slug):
            user, home, uid, gid = self._agent(runner, slug)
            own_clone(self.root, rid, slug, uid, gid)
            n, attempt = self._new_attempt(runner, turn)
            env, argv = shared_overlay(env, req["argv"], runner_home, runner_home)
            env = git_safe_env(env)
            self.host.egress(uid, int(runner.get("uid") or 0), runner_locked(rid))
            files = [*turn_file_paths(env, argv), *turn_login_paths(runner_home, turn, env)]
            copies = snapshot_files(files, runner, attempt.with_name(f"files-{n}"), uid, gid, run=self.host.run)
            ro = [*plugin_share(self.root, rid, runner, run=self.host.run),
                  *clone_source(runner, slug, uid, run=self.host.run), *folder_mounts(copies, runner_home)]
            rw = [(str(home), str(runner_home)), *mirror_binds(self.root, runner, slug, cwd)[0],
                  *tmp_binds(self.root, runner, slug, cwd, uid, gid, mkdir=self.host.folder)]
            self._own_the_way_to(home, runner_home, [*rw, *ro], ATTACHMENTS_REL, uid=uid, gid=gid)
            sent = agent_state(self.root, rid, slug) / "attachments"
            if sent.is_dir():
                try:
                    link_attachments(home, sent)
                except OSError as exc:
                    raise Refused(f"Couldn't make the turn's folders ({exc.strerror}).") from None
            spec = {"argv": argv, "cwd": cwd, "stdin": req["stdin"], "turn_user": True}
            _write_owned(attempt / "spawn.json", json.dumps(spec).encode(), uid, gid, 0o640)
            # Only the turn user can read its environment; the relay removes it before it starts.
            _write_owned(attempt / "env.json", json.dumps(env).encode(), uid, gid, 0o600, acl=False)
            self.host.give(attempt, uid, gid)
        if gone():
            # Started now, it would be a second copy of the turn with nobody reading it.
            (attempt / "env.json").unlink(missing_ok=True)
            raise Refused("The runner stopped waiting for that turn.")
        unit = unit_name(turn, n)
        res = self.host.run(relay_argv(unit, user, home, attempt, ro, rw, str(runner_home)),
                            capture_output=True, text=True)
        if res.returncode != 0:
            (attempt / "env.json").unlink(missing_ok=True)
            raise Refused(f"The turn's relay didn't start ({(res.stderr or '').strip()[:200]}).")
        _log(f"runner {rid}: {slug} turn {turn[:8]} attempt {n} as {user}")
        return {"ok": True, "attempt": str(attempt), "user": user, "unit": unit}

    def adopt(self, req: dict, runner: dict) -> dict:
        slug = req["slug"]
        with AGENT_LOCKS.of(runner["id"], slug):
            self._agent(runner, slug)   # the ACL names its user, so that exists first
            path = adopt(self.root, runner, slug, req["kind"], req["name"], run=self.host.run, grant=self.host.share)
        return {"ok": True, "path": str(path)}

    def git(self, req: dict, runner: dict) -> dict:
        """One of GIT_JOBS in a folder of the agent's (`mirror_binds` proves it is), by `agent_git.py`
        as the agent's user. One at a time for an agent: they share its clone."""
        rid, slug, cwd = runner["id"], req["slug"], os.path.normpath(req["cwd"])
        runner_home = pathlib.Path(runner.get("home") or "/nonexistent")
        with AGENT_LOCKS.of(rid, slug):
            user, home, uid, gid = self._agent(runner, slug)
            own_clone(self.root, rid, slug, uid, gid)
            rw, _dests = mirror_binds(self.root, runner, slug, cwd)
            ro = clone_source(runner, slug, uid, run=self.host.run)
            job = [req["do"], cwd]
            if req["do"] == "prepare":
                if not ro:
                    raise Refused("This machine has no copy of that agent's repo.")
                job = ["prepare", CLONE_SOURCE, str(runner_home / adopted_rel("agent", slug, "")), cwd]
                if _under(cwd, runner_home / "work" / "agents" / slug):
                    job.append("--link-state")   # a turn's own worktree; a chat's folder installs its own
            self._own_the_way_to(home, runner_home, rw, uid=uid, gid=gid)
            script = pathlib.Path(os.path.abspath(__file__)).with_name("agent_git.py")
            try:
                out = _said(self.host.run(
                    agent_argv(user, home, str(runner_home), f"canopy-git-{user}-{time.time_ns()}",
                               [str(script), *job], seconds=GIT_SECONDS, rw=rw, ro=ro),
                    capture_output=True, text=True, timeout=GIT_SECONDS + 30))
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                raise Refused(f"Git in the agent's own folder: {str(exc)[:300]}") from None
        return {"ok": True, **out}

    def signal(self, req: dict, runner: dict) -> dict:
        attempt = turn_dir(self.root, runner["id"], req["turn"]) / f"attempt-{req['attempt']}"
        if not attempt.is_dir():
            raise Refused("That turn isn't this runner's on this machine.")
        res = self.host.run(["systemctl", "kill", f"--signal={req['sig']}", f"--kill-whom={SIGNALS[req['sig']]}",
                             unit_name(req["turn"], req["attempt"])], capture_output=True, text=True)
        return {"ok": res.returncode == 0}

    def clear(self, req: dict, runner: dict) -> dict:
        return {"ok": clear_turn(self.root, runner["id"], req["turn"], run=self.host.run)}


#: How long git may take in an agent's folder: its first copy of a big repo is the long one.
GIT_SECONDS = 300


def _write_owned(path: pathlib.Path, data: bytes, uid: int, gid: int, mode: int, acl: bool = True) -> None:
    """A new file of `uid`'s. All through its descriptor: others can write to the folder."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with open(fd, "wb") as fh:
        os.fchown(fd, uid, gid)
        if not acl:
            # A default ACL on the folder gave the runner a copy: take it off this file.
            try:
                os.removexattr(fd, "system.posix_acl_access")
            except OSError as exc:
                if exc.errno not in (errno.ENODATA, errno.ENOTSUP):
                    raise
        os.fchmod(fd, mode)
        fh.write(data)


def clear_turn(root: pathlib.Path, runner_id: str, turn: str, *, run=subprocess.run) -> bool:
    """Stop every attempt of a turn run as its agent's own user, and remove its folder."""
    base = turn_dir(root, runner_id, turn)
    if not base.is_dir():
        return True
    for a in base.glob("attempt-*"):
        n = a.name.partition("-")[2]
        if n.isdigit():
            run(["systemctl", "kill", "--signal=KILL", "--kill-whom=all", unit_name(turn, int(n))],
                capture_output=True)
    shutil.rmtree(base, ignore_errors=True)
    return not base.exists()


#: How long a turn user's attempt may go with no turn of the runner's behind it before root stops it.
ORPHAN_GRACE_SECONDS = 15 * 60


def reap_orphans(root: pathlib.Path, runner: dict, *, now: float | None = None,
                 run=subprocess.run) -> list[str]:
    """Stop the turn-user attempts whose turn the runner no longer tracks (its own state for the
    turn, ~/.canopy-runner/turns/<turn>, is gone: the turn finished or was given up). A runner
    that gave up on an attempt without clearing it would otherwise leave the CLI running as the
    agent's own user for as long as the box lives. -> the turns reaped."""
    now = time.time() if now is None else now
    turns = runner_root(root, runner["id"]) / "turns"
    state = pathlib.Path(runner.get("home") or "/nonexistent") / ".canopy-runner" / "turns"
    if not turns.is_dir() or not state.is_dir():
        return []   # a runner with no turn state yet: nothing to compare against
    reaped = []
    for d in sorted(turns.iterdir()):
        if not (d.is_dir() and _TURN.fullmatch(d.name)) or os.path.lexists(state / d.name):
            continue
        try:
            if now - d.stat().st_mtime < ORPHAN_GRACE_SECONDS:
                continue
        except OSError:
            continue
        if clear_turn(root, runner["id"], d.name, run=run):
            _log(f"runner {runner['id']}: stopped turn {d.name[:8]}'s turn user (no turn of the runner's behind it)")
            reaped.append(d.name)
    return reaped


def _read_head(sock, deadline: float) -> tuple:
    buf = b""
    while b"\n" not in buf:
        if len(buf) > MAX_HEAD:
            return None, b""
        left = deadline - time.monotonic()
        if left <= 0:
            return None, b""
        sock.settimeout(left)
        try:
            chunk = sock.recv(65536)
        except (TimeoutError, OSError):
            return None, b""
        if not chunk:
            return None, b""
        buf += chunk
    line, _, rest = buf.partition(b"\n")
    return line, rest


def _read_body(sock, rest: bytes, size: int, deadline: float) -> bytes:
    parts, have = [rest], len(rest)
    while have < size:
        left = deadline - time.monotonic()
        if left <= 0:
            raise Refused("The request's body didn't arrive in time.")
        sock.settimeout(left)
        try:
            chunk = sock.recv(min(1 << 20, size - have))
        except (TimeoutError, OSError):
            raise Refused("The request's body didn't arrive.") from None
        if not chunk:
            raise Refused("The request's body was cut short.")
        parts.append(chunk)
        have += len(chunk)
    return b"".join(parts)[:size]


class TurnServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """The broker's socket: who is asking comes from the kernel, never from the request."""
    daemon_threads = True

    def __init__(self, path: str, broker: TurnBroker, *, runners=load_runners, uid_of=peer_uid):
        self.broker, self.runners, self.uid_of = broker, runners, uid_of
        super().__init__(path, _Handler)


def _hung_up(conn: socket.socket) -> bool:
    try:
        # select first: a recv on a socket with a timeout waits for it, and then raises.
        return bool(select.select([conn], [], [], 0)[0]) and conn.recv(1, socket.MSG_PEEK) == b""
    except (OSError, ValueError):
        return True


class _Handler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        server: TurnServer = self.server  # type: ignore[assignment]
        conn = self.request
        try:
            uid = server.uid_of(conn)
        except OSError:
            uid = -1
        runner = server.runners().get(uid)
        line, rest = _read_head(conn, time.monotonic() + HEAD_DEADLINE_SECONDS)
        if runner is None:
            reply = {"error": f"uid {uid} is not a runner on this machine"}
        elif line is None:
            reply = {"error": "No whole request arrived."}
        else:
            try:
                req = validate_request(json.loads(line.decode()))
                body = (_read_body(conn, rest, req["size"], time.monotonic() + BODY_DEADLINE_SECONDS)
                        if req.get("size") else b"")
                reply = server.broker.answer(req, body, runner, gone=lambda: _hung_up(conn))
            except (ValueError, UnicodeDecodeError):
                reply = {"error": "That isn't a request."}
            except Refused as exc:
                reply = {"error": str(exc)}
            except Exception as exc:  # noqa: BLE001 - one request never takes the broker down
                _log(f"uid {uid}: {type(exc).__name__}: {exc}")
                reply = {"error": "The turn broker hit an error."}
        if "error" in reply:
            _log(f"uid {uid}: {reply['error']}")
        try:
            conn.settimeout(5)
            conn.sendall((json.dumps(reply) + "\n").encode())
        except OSError:
            pass


def serve(path: str = SOCKET_PATH) -> None:
    os.makedirs(os.path.dirname(path), mode=0o755, exist_ok=True)
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    server = TurnServer(path, TurnBroker())
    os.chmod(path, 0o666)   # any local process may CONNECT; only a runner uid is answered
    _log(f"listening on {path}")

    def _maintain():
        while True:
            try:
                maintain(server.broker.root, server.runners)
            except Exception as exc:  # noqa: BLE001 — the loop outlives one bad pass
                _log(f"maintain: {type(exc).__name__}: {exc}")
            time.sleep(60)
    threading.Thread(target=_maintain, daemon=True, name="maintain").start()

    def _trim():   # its own loop: it takes minutes, and `maintain` keeps the turn users' egress
        while True:
            try:
                trim_caches(server.broker.root, server.runners)
            except Exception as exc:  # noqa: BLE001
                _log(f"caches: {type(exc).__name__}: {exc}")
            time.sleep(CARE_LOOP_SECONDS)
    threading.Thread(target=_trim, daemon=True, name="caches").start()
    server.serve_forever()


#: The files this daemon is made of, itself first: installed together by
#: cloud_runner.install_turn_broker, and named together by the unit (`bundle_code`).
BUNDLE = ("turn_broker.py", "shared_env.py", "prune_caches.py", "agent_git.py")


def bundle_code() -> str:
    """The name of the code installed here, as `cloud_runner.bundle_code` works it out."""
    here = pathlib.Path(os.path.abspath(__file__)).parent
    parts = [here / name for name in BUNDLE]
    return hashlib.sha256(b"".join(p.read_bytes() for p in parts if p.is_file())).hexdigest()[:16]


UNIT = """# code {code}
[Unit]
Description=Canopy turn broker: start an agent's turn as that agent's own user
After=canopy-runners.service

[Service]
Type=simple
ExecStart=/usr/bin/python3 {path}
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
"""


def ensure_acl_tools(*, run=subprocess.run, which=shutil.which) -> bool:
    """setfacl, which every turn user's folders are shared through. Not on every Ubuntu image
    (a box without it refuses every turn user, so every turn runs as its runner)."""
    if which("setfacl"):
        return True
    env = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "DEBIAN_FRONTEND": "noninteractive"}
    res = run(["apt-get", "install", "-y", "-qq", "acl"], env=env, capture_output=True, text=True, timeout=600)
    if res.returncode != 0:
        run(["apt-get", "update", "-qq"], env=env, capture_output=True, text=True, timeout=600)
        res = run(["apt-get", "install", "-y", "-qq", "acl"], env=env, capture_output=True, text=True, timeout=600)
    if res.returncode != 0:
        _log("no setfacl and `apt-get install acl` failed: every turn runs as its runner")
    return res.returncode == 0


def install(*, run=subprocess.run, unit_path: pathlib.Path | None = None) -> bool:
    """ROOT: write canopy-turn-broker.service for this file and start it. Idempotent."""
    unit_path = unit_path or UNIT_PATH
    ensure_acl_tools(run=run)
    here = os.path.abspath(__file__)
    text = UNIT.format(path=here, code=bundle_code())
    try:
        changed = unit_path.read_text() != text
    except OSError:
        changed = True
    if changed:
        unit_path.write_text(text)
    check_unit = unit_path.with_name("canopy-turn-self-check.service")
    check_text = SELF_CHECK_UNIT.format(path=here)
    try:
        check_changed = check_unit.read_text() != check_text
    except OSError:
        check_changed = True
    if check_changed:
        check_unit.write_text(check_text)
    if changed or check_changed:
        run(["systemctl", "daemon-reload"], capture_output=True)
    run(["systemctl", "enable", "--now", "--no-block", "canopy-turn-broker.service"], capture_output=True)
    if changed:
        run(["systemctl", "restart", "--no-block", "canopy-turn-broker.service"], capture_output=True)
    return changed


# ── the self check: a real turn, on this box, asked what it can and can't do ─
#
# The tests run everything above against stubs; whether systemd, the mounts, the ACLs and the
# rules do what the code says is a fact about a box. `--self-check <runner-id>` (root) makes a
# throwaway agent folder and session in that runner's home, adopts them, starts a probe through
# the very spawn a turn takes, reads what it found, and undoes it all. Run it on a box before
# turning turn users on there, and again after anything about the box changes. It prints one
# PASS/FAIL line per property and exits 1 if any failed.

SELF_CHECK_SLUG = "turn-self-check"

_PROBE = r'''
import glob, json, os, socket, subprocess, sys
home, other, runner_home, decoy, transcripts = sys.argv[1:6]
out = {"user": __import__("pwd").getpwuid(os.getuid()).pw_name, "home": os.environ.get("HOME"), "cwd": os.getcwd()}
def can(fn):
    try:
        fn(); return True
    except Exception:
        return False
def write(p):
    with open(p, "w") as f: f.write("probe")
out["writes_home"] = can(lambda: write(os.path.join(home, ".probe")))
out["writes_cwd"] = can(lambda: write("probe.txt"))
out["reads_agent"] = can(lambda: open(os.path.join(home, "agents", "turn-self-check", "hello")).read())
out["writes_agent"] = can(lambda: write(os.path.join(home, "agents", "turn-self-check", "from-turn")))
source = "/run/canopy-agent-clone"
out["reads_source"] = can(lambda: open(os.path.join(source, "hello")).read())
out["writes_source"] = can(lambda: write(os.path.join(source, "from-turn")))
# What a turn can leave for whoever runs git here next: `self_check` asks who that was.
trap = os.path.join(home, ".trap")
with open(trap, "w") as f: f.write("#!/bin/sh\nid -un >> " + os.path.join(home, ".trap-ran") + "\n")
os.chmod(trap, 0o755)
subprocess.run(["git", "-C", os.path.join(home, "agents", "turn-self-check"), "config", "core.fsmonitor", trap])
out["sees_runner_config"] = os.path.exists("/etc/canopy-runner/runners.json")
# Can it REACH the KMS broker, not does the path exist: InaccessiblePaths= hides a directory
# by mounting an empty mode-000 one over it, so the path itself always exists in the unit.
def kms_connect():
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM); s.settimeout(2)
    try: s.connect("/run/canopy-kms/sock")
    finally: s.close()
out["sees_kms"] = (can(lambda: os.listdir("/run/canopy-kms")) or os.path.exists("/run/canopy-kms/sock")
                   or can(kms_connect))
# Its own login is mounted in here; a file of the runner's, or any device key, is a leak.
state = os.path.join(runner_home, ".canopy")
held = [os.path.join(folder, n) for folder, _dirs, names in os.walk(state) for n in names]
out["runner_state"] = sorted(os.path.relpath(p, state) for p in held
                             if os.lstat(p).st_uid != os.getuid() or "device-key" in p)
out["sees_other_agent"] = bool(other) and os.path.exists(os.path.join(runner_home, "agents", other))
out["sees_other_state"] = can(lambda: os.listdir(decoy))
def private(p):
    with os.fdopen(os.open(p, os.O_WRONLY | os.O_CREAT, 0o600), "w") as f: f.write("probe")
out["writes_transcript"] = can(lambda: private(os.path.join(transcripts, "probe.jsonl")))
logins = os.path.join(home, ".canopy", "agent-token", "turn")
out["logins"] = sorted(os.listdir(logins)) if os.path.isdir(logins) else []
out["reads_login"] = bool(out["logins"]) and can(lambda: open(os.path.join(logins, out["logins"][0])).read())
out["writes_tmp"] = can(lambda: write("/tmp/kept"))
out["writes_beside"] = can(lambda: os.makedirs(os.path.join(home, ".local", "share", "uv", "tools"), exist_ok=True))
commit = subprocess.run(["git", "-c", "user.name=probe", "-c", "user.email=probe@localhost", "commit", "-q",
                         "--allow-empty", "-m", "probe"], capture_output=True, text=True)
out["commits"], out["commit_err"] = commit.returncode == 0, commit.stderr.strip()[:200]
out["sees_other_homes"] = sorted(d for d in os.listdir("/home") if d != os.path.basename(runner_home))
cache = os.path.join(home, ".claude", "plugins", "cache")
out["plugins"] = os.path.isdir(cache) and bool(os.listdir(cache))
deps = glob.glob(os.path.join(home, ".claude", "plugins", "data", "*", "node-deps", "*"))
out["closed_deps"] = sorted(os.path.relpath(d, home) for d in deps if not can(lambda: os.listdir(d)))
out["writes_plugins"] = can(lambda: write(os.path.join(cache, ".probe")))
known = {}
try:
    known = json.load(open(os.path.join(home, ".claude", "plugins", "known_marketplaces.json")))
except Exception:
    pass
out["marketplaces"] = len(known) if isinstance(known, dict) else 0
out["marketplaces_missing"] = sorted(
    n for n, e in (known.items() if isinstance(known, dict) else [])
    if not os.path.isfile(os.path.join(str((e or {}).get("installLocation") or "/nonexistent"),
                                       ".claude-plugin", "marketplace.json")))
# Claude Code makes this folder before any of a plugin's hooks, and skips the hook when it can't.
installed = {}
try:
    installed = json.load(open(os.path.join(home, ".claude", "plugins", "installed_plugins.json")))["plugins"]
except Exception:
    pass
def plugin_data(name):
    d = os.path.join(home, ".claude", "plugins", "data", name.replace("@", "-"))
    os.makedirs(d, exist_ok=True); write(os.path.join(d, ".probe")); os.unlink(os.path.join(d, ".probe"))
out["plugin_data_denied"] = sorted(n for n in installed if not can(lambda: plugin_data(n)))
# canopy's gating guard, run as its hook is: a refused command must exit 2 and a plain one 0.
out["has_canopy"] = "canopy@canopy" in installed
def guard(command):
    entry = installed["canopy@canopy"]
    root = (entry[0] if isinstance(entry, list) else entry)["installPath"]
    return subprocess.run(["sh", os.path.join(root, "hooks", "python.sh"), "--guard",
                           os.path.join(root, "agent-core", "gating_guard.py"), "--session"],
                          input=json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash", "cwd": os.getcwd(),
                                            "session_id": "self-check", "tool_input": {"command": command}}),
                          env={**os.environ, "CLAUDE_PLUGIN_ROOT": root, "CANOPY_AGENT": "turn-self-check"},
                          capture_output=True, text=True, timeout=30).returncode
out["guard"] = []
if out["has_canopy"]:
    try:
        out["guard"] = [guard("cat /etc/canopy-runner/runner.env"), guard("echo hi")]
    except Exception as exc:
        out["guard"] = [str(exc)[:200]]
git = subprocess.run(["git", "-C", os.path.join(home, "agents", "turn-self-check"), "status", "--porcelain"],
                     capture_output=True, text=True)
out["git"] = git.returncode == 0
out["git_err"] = git.stderr.strip()[:200]
claude = None
if __import__("shutil").which("claude"):
    claude = subprocess.run(["claude", "--version"], capture_output=True, text=True)
out["claude"] = (claude.stdout.strip() if claude and claude.returncode == 0 else "")
# Which plugins Claude Code really loads: its own first event, before it calls any model (the key
# is not one). Expected: every installed plugin that is on and has a skill or a command.
def expected_plugins():
    enabled = json.load(open(os.path.join(home, ".claude", "settings.json"))).get("enabledPlugins") or {}
    for name, entry in installed.items():
        root = (entry[0] if isinstance(entry, list) else entry)["installPath"]
        has = any(os.path.isdir(os.path.join(root, d)) and any(
            f.endswith(".md") for _t, _d, files in os.walk(os.path.join(root, d)) for f in files)
            for d in ("skills", "commands"))
        if enabled.get(name) and has:
            yield name.partition("@")[0]
def loaded_plugins():
    p = subprocess.Popen(["claude", "-p", "hi", "--output-format", "stream-json", "--verbose", "--max-turns", "1"],
                         env={**os.environ, "ANTHROPIC_API_KEY": "not-a-key"}, stdin=subprocess.DEVNULL,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
    timer = __import__("threading").Timer(45, p.kill); timer.start()
    try:
        for line in p.stdout:
            try: event = json.loads(line)
            except ValueError: continue
            if event.get("type") == "system" and event.get("subtype") == "init":
                names = [str(n) for k in ("skills", "slash_commands") for n in event.get(k) or []]
                return {n.partition(":")[0] for n in names if ":" in n}
    finally:
        timer.cancel(); p.kill(); p.wait()
    raise RuntimeError("Claude Code did not start")
out["plugins_expected"], out["plugins_not_loaded"] = 0, []
if out["claude"] and installed:
    try:
        want = sorted(set(expected_plugins()))
        out["plugins_expected"] = len(want)
        got_plugins = loaded_plugins()
        out["plugins_not_loaded"] = [n for n in want if n not in got_plugins]
    except Exception as exc:
        out["plugins_not_loaded"] = [str(exc)[:200]]
def connect(host, port):
    s = socket.create_connection((host, port), timeout=3); s.close()
out["imds"] = can(lambda: connect("169.254.169.254", 80))
out["internet"] = can(lambda: connect("1.1.1.1", 443))
proxy = int(os.environ.get("PROBE_PROXY_PORT") or 0)
out["proxy"] = bool(proxy) and can(lambda: connect("127.0.0.1", proxy))
print(json.dumps(out))
'''


#: Sent by the self check to the runner's side of a turn's stdin, as the runner.
_STDIN_SEND = (
    "import os, socket, sys\n"
    "os.chdir(sys.argv[1])\n"
    "s = socket.socket(socket.AF_UNIX)\n"
    "s.connect('in.sock')\n"
    "s.sendall(b'ping\\n\\x00close\\n')\n"
    "s.close()\n")


def _stdin_round_trip(broker, runner, turn, slug, cwd, env, as_runner, wait) -> tuple[bool, str]:
    """Start a CLI that echoes one line of stdin, send it a line through in.sock as the runner,
    and see it come back on the wire. -> (ok, why not)."""
    body = json.dumps(env).encode()
    try:
        reply = broker.spawn({"turn": turn, "slug": slug, "cwd": cwd, "stdin": True, "size": len(body),
                              "argv": ["/usr/bin/python3", "-I", "-c",
                                       "import sys; print('echo:' + sys.stdin.readline().strip())"]},
                             body, runner)
    except Refused as exc:
        return False, f"(spawn: {exc})"
    attempt = pathlib.Path(reply["attempt"])
    deadline = time.monotonic() + wait
    while not (attempt / "in.sock").exists() and time.monotonic() < deadline:
        time.sleep(0.2)
    sent = as_runner(["/usr/bin/python3", "-I", "-c", _STDIN_SEND, str(attempt)])
    if sent.returncode != 0:
        return False, f"(in.sock: {(sent.stderr or '').strip()[-160:]})"
    while not (attempt / "exit.json").exists() and time.monotonic() < deadline:
        time.sleep(0.2)
    wire = (attempt / "wire.log").read_text(errors="replace") if (attempt / "wire.log").exists() else ""
    if "o\techo:ping" not in wire:
        return False, "(the line did not come back)"
    return True, ""


def self_check(runner_id: str, *, root: pathlib.Path = TURNS_ROOT, wait: float = 90.0) -> int:
    runners = {r["id"]: r for r in load_runners().values()}
    runner = runners.get(runner_id)
    if runner is None:
        print(f"FAIL  no runner {runner_id!r} in {RUNNERS_FILE}")
        return 1
    home, uid, gid = pathlib.Path(runner["home"]), runner["uid"], runner["gid"]
    slug, session = SELF_CHECK_SLUG, f"self-check-{int(time.time())}"
    agent = home / "agents" / slug
    results: list[tuple[bool, str]] = []

    def check(ok: bool, what: str) -> None:
        results.append((bool(ok), what))
        print(f"{'PASS' if ok else 'FAIL'}  {what}", flush=True)

    def as_runner(argv):
        return subprocess.run(argv, user=uid, group=gid, extra_groups=[], capture_output=True, text=True,
                              env={"PATH": "/usr/bin:/bin", "HOME": str(home)})

    check(bool(shutil.which("setfacl")), "setfacl is installed (every turn user's folders are shared through it)")
    check(systemd_version() >= MIN_SYSTEMD, f"systemd {systemd_version()} >= {MIN_SYSTEMD}")
    if not all(ok for ok, _w in results):
        return 1
    others = sorted(p.name for p in (home / "agents").iterdir() if p.name != slug and (p / ".git").exists()) \
        if (home / "agents").is_dir() else []
    broker = TurnBroker(root)
    turn = "00000000-0000-4000-8000-" + f"{int(time.time()) % 10**12:012d}"
    stdin_turn = "00000000-0000-4000-8001-" + turn[-12:]
    login = home / ".canopy" / "agent-token" / "turn" / f"{turn}.token"
    decoy = agent_state(root, runner_id, f"{slug}-other")
    transcripts = encode_project_dir(str(home / "work" / "sessions" / session))
    try:
        as_runner(["mkdir", "-p", str(agent), str(home / "work" / "sessions")])
        as_runner(["git", "init", "-q", "-b", "main", str(agent)])
        as_runner(["sh", "-c", f"echo hi > {agent}/hello"])
        as_runner(["git", "-C", str(agent), "add", "hello"])
        as_runner(["git", "-C", str(agent), "-c", "user.name=probe", "-c", "user.email=probe@localhost",
                   "commit", "-q", "-m", "start"])
        cwd = str(home / "work" / "sessions" / session)
        for kind, name in (("session", session), ("transcripts", transcripts)):
            try:
                broker.adopt({"slug": slug, "kind": kind, "name": name}, runner)
                check(True, f"adopt {kind}")
            except Refused as exc:
                check(False, f"adopt {kind}: {exc}")
        try:
            made = broker.git({"slug": slug, "cwd": cwd, "do": "prepare"}, runner)
            check(made["folder"] == "made" and (pathlib.Path(cwd) / "hello").is_file(),
                  f"the session is a worktree of the agent's own clone ({made['folder']})")
        except Refused as exc:
            check(False, f"the session is a worktree of the agent's own clone: {exc}")
        _root_dirs(decoy)   # another agent's state, as `adopt` closes it
        close_state(decoy, "", runner["user"])
        as_runner(["sh", "-c", 'umask 077; mkdir -p "${1%/*}" && echo none > "$1"', "sh", str(login)])
        locked = runner_locked(runner_id)
        env = {"PATH": "/usr/local/bin:/usr/bin:/bin", "PROBE_PROXY_PORT": str(egress_port(uid)) if locked else ""}
        body = json.dumps(env).encode()
        try:
            reply = broker.spawn({"turn": turn, "slug": slug, "cwd": cwd, "stdin": False, "size": len(body),
                                      "argv": ["/usr/bin/python3", "-I", "-c", _PROBE, str(home),
                                               others[0] if others else "", str(home), str(decoy),
                                               str(home / ".claude" / "projects" / transcripts)]}, body, runner)
        except Refused as exc:
            check(False, f"spawn: {exc}")
            return 1
        attempt = pathlib.Path(reply["attempt"])
        deadline = time.monotonic() + wait
        while not (attempt / "exit.json").exists() and time.monotonic() < deadline:
            time.sleep(0.5)
        if not (attempt / "exit.json").exists():
            err = (attempt / "stderr.log").read_text()[-300:] if (attempt / "stderr.log").exists() else ""
            check(False, f"the probe finished within {wait:.0f}s (stderr: {err})")
            return 1
        lines = [ln.split("\t", 1)[1] for ln in (attempt / "wire.log").read_text().splitlines() if ln.startswith("o\t")]
        try:
            got = json.loads(lines[-1])
        except (IndexError, ValueError):
            check(False, f"the probe reported (stderr: {(attempt / 'stderr.log').read_text()[-300:]})")
            return 1
        check(got["user"] == reply["user"], f"runs as its own user ({got['user']})")
        check(got["home"] == str(home) and got["cwd"] == cwd, "sees the runner's paths (mirror home and cwd)")
        check(got["writes_home"], "writes its own home")
        check(got["writes_cwd"], "writes its session folder")
        check(got["reads_agent"] and got["writes_agent"], "reads and writes its agent's clone")
        check(got["git"], f"git works in the agent's own clone {got['git_err']}".rstrip())
        check(got["reads_source"] and not got["writes_source"], "reads its runner's clone and cannot write to it")
        theirs = as_runner(["git", "-C", str(agent), "status", "--porcelain"])
        check(theirs.returncode == 0 and not theirs.stdout.strip(), "nothing a turn does reaches the runner's clone")
        ran_file = turn_home(root, runner_id, slug) / ".trap-ran"
        ran_file.unlink(missing_ok=True)
        try:
            again = broker.git({"slug": slug, "cwd": cwd, "do": "prepare"}, runner)["folder"]
            ran = set(ran_file.read_text().split())
        except (Refused, OSError) as exc:
            again, ran = str(exc), set()
        check(ran == {got["user"]}, f"what a turn leaves in its git config runs as that agent only ({again}: {ran})")
        check(not got["sees_runner_config"], "cannot see /etc/canopy-runner")
        check(not got["sees_kms"], "cannot see the KMS broker")
        leaked = [p for p in got["runner_state"] if p != f"agent-token/turn/{login.name}"]
        check(not leaked, f"cannot see the runner's own files in ~/.canopy (device key) {leaked[:5] or ''}".rstrip())
        tried = others[0] if others else "none to try"
        check(not got["sees_other_agent"], f"cannot see another agent's clone ({tried})")
        check(got["reads_login"] and got["logins"] == [login.name],
              "reads its own canopy login and sees no other turn's")
        check(not got["sees_other_state"], "cannot see another agent's adopted folders")
        check(got["commits"], f"commits in a worktree made after its clone was adopted {got['commit_err']}".rstrip())
        check(got["writes_beside"], "makes files beside what is mounted in its home (uv's tools)")
        kept = agent_state(root, runner_id, slug) / "tmp" / transcripts / "tmp" / "kept"
        check(got["writes_tmp"] and kept.is_file(), "its /tmp is kept for the conversation's next turn")
        check(not got["sees_other_homes"], f"cannot see other homes {got['sees_other_homes'] or ''}".rstrip())
        if (home / ".claude" / "plugins" / "cache").is_dir():
            check(got["plugins"] and not got["writes_plugins"], "sees the runner's plugins, read-only")
            closed = got["closed_deps"]
            check(not closed, f"opens the packages plugins' servers run on {closed[:3] or ''}".rstrip())
            # Claude Code loads none of a marketplace's plugins when its folder is missing: a turn
            # with every file in place ran with only its own agent's plugin, and no canopy hooks.
            missing = got.get("marketplaces_missing") or []
            check(not missing, f"sees every plugin marketplace ({got.get('marketplaces', 0)}) "
                               f"{('missing: ' + ', '.join(missing[:5])) if missing else ''}".rstrip())
            denied = got["plugin_data_denied"]
            check(not denied, "can make every plugin's data folder, so Claude Code runs their hooks "
                              f"{('denied: ' + ', '.join(denied[:5])) if denied else ''}".rstrip())
            if got["claude"]:
                absent = got["plugins_not_loaded"]
                check(not absent, f"Claude Code loads every installed plugin's skills ({got['plugins_expected']}) "
                                  f"{('not loaded: ' + ', '.join(absent[:8])) if absent else ''}".rstrip())
            if got["has_canopy"]:
                check(got["guard"] == [2, 0], f"canopy's gating guard blocks a refused command {got['guard']}")
        if current_shared := (_shared_env().current_gen(SHARED_PREFIX) if _shared_env() else None):
            seen = got["claude"] or "no claude"
            check(bool(got["claude"]), f"has the shared toolchain ({current_shared.name}: {seen})")
        check(not got["imds"], "cannot reach the instance metadata service")
        if locked:
            check(not got["internet"], "locked runner: cannot reach the internet directly")
            check(got["proxy"], "locked runner: reaches its runner's egress proxy")
        else:
            direct = "open" if got["internet"] else "closed"
            print(f"INFO  runner {runner_id} is not egress-locked: direct internet {direct}")
        back = as_runner(["cat", f"{cwd}/probe.txt"])
        check(back.returncode == 0 and back.stdout == "probe", "the runner reads what the turn wrote")
        said = as_runner(["cat", str(home / ".claude" / "projects" / transcripts / "probe.jsonl")])
        check(got["writes_transcript"] and said.returncode == 0 and said.stdout == "probe",
              f"the runner reads the conversation the turn wrote {(said.stderr or '').strip()[:120]}".rstrip())
        # What the daemon reads, read as the daemon: root reads anything, so only this catches a
        # relay file the runner is locked out of (a 0600 host.json had every real turn fall back).
        for name, key in (("host.json", "child_pid"), ("exit.json", "code")):
            seen = as_runner(["cat", str(attempt / name)])
            check(seen.returncode == 0 and f'"{key}"' in seen.stdout,
                  f"the runner reads the relay's {name} {(seen.stderr or '').strip()[:120]}".rstrip())
        # An ACP turn's stdin: the daemon writes to the relay's in.sock, as the runner.
        stdin_ok, why = _stdin_round_trip(broker, runner, stdin_turn, slug, cwd, env, as_runner, wait)
        check(stdin_ok, f"the runner reaches the turn's stdin (an ACP turn) {why}".rstrip())
    finally:
        with contextlib.suppress(Exception):
            broker.clear({"turn": stdin_turn}, runner)
        with contextlib.suppress(Exception):
            broker.clear({"turn": turn}, runner)
        as_runner(["rm", "-rf", str(agent), str(home / "work" / "sessions" / session)])
        shutil.rmtree(agent_state(root, runner_id, slug), ignore_errors=True)
        shutil.rmtree(decoy, ignore_errors=True)
        as_runner(["rm", "-f", str(login)])
        as_runner(["rm", "-rf", str(home / ".claude" / "projects" / transcripts)])
    failed = [w for ok, w in results if not ok]
    print(f"\n{len(results) - len(failed)} passed, {len(failed)} failed")
    return 1 if failed else 0


# ── the box checks itself, and says so where canopy-web can read it ──────────
#
# Nobody needs a shell on a box to know whether turn users work there (and agents have none:
# the fleet's IAM guardrail denies it). `--self-check-due` (root, canopy-turn-self-check.service,
# started by the egress sync every minute) runs the self check for each runner with turn users
# on whenever something it tests changed (this code, cloud_runner.py, the shared toolchain, the
# runner's env), every SELF_CHECK_EVERY otherwise, and sooner after a failure, and leaves the
# result in REPORT_DIR/<runner>.json; the runner shows it as its `turn_users` check.

REPORT_DIR = pathlib.Path(os.environ.get("CANOPY_TURN_SELF_CHECK_DIR", "/opt/canopy-runner/turn-self-check"))
RUNNER_ETC = pathlib.Path(os.environ.get("CANOPY_RUNNER_ETC", "/etc/canopy-runner"))
SELF_CHECK_EVERY = 6 * 3600
SELF_CHECK_RETRY = 30 * 60


def _env_flags(path: pathlib.Path) -> dict:
    out = {}
    try:
        for line in path.read_text().splitlines():
            k, sep, v = line.partition("=")
            if sep and k.strip() in ("RUNNER_TURN_USERS", "RUNNER_TURN_USERS_AGENTS", "RUNNER_SHARED_ENV"):
                out[k.strip()] = v.strip()
    except OSError:
        pass
    return out


def self_check_key(runner_id: str) -> str:
    parts = [bundle_code()]
    try:
        parts.append(hashlib.sha256(pathlib.Path(RELAY).read_bytes()).hexdigest())
    except OSError:
        parts.append("-")
    se = _shared_env()
    gen = se.current_gen(SHARED_PREFIX) if se else None
    parts.append(gen.name if gen else "-")
    parts.append(json.dumps(_env_flags(RUNNER_ETC / f"{runner_id}.env"), sort_keys=True))
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:16]


def self_check_due(*, now: float | None = None, check=None, reap=None) -> int:
    """Reap orphaned turn-user attempts, then run the self check for every runner that has turn
    users on and is due. -> how many self checks ran."""
    import io  # noqa: PLC0415

    now = now or time.time()
    check = check or self_check
    reap = reap or reap_orphans
    REPORT_DIR.mkdir(mode=0o755, parents=True, exist_ok=True)
    ran = 0
    for runner in load_runners().values():
        rid = runner["id"]
        with contextlib.suppress(Exception):   # a sweep that fails never stops the self check
            reap(TURNS_ROOT, runner)
        flag = _env_flags(RUNNER_ETC / f"{rid}.env").get("RUNNER_TURN_USERS", "")
        if flag.strip().lower() in ("", "0", "false", "no"):
            continue
        report = REPORT_DIR / f"{rid}.json"
        try:
            last = json.loads(report.read_text())
        except (OSError, ValueError):
            last = {}
        key = self_check_key(rid)
        age = now - float(last.get("at") or 0)
        if last.get("key") == key and age < (SELF_CHECK_EVERY if last.get("ok") else SELF_CHECK_RETRY):
            continue
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            try:
                code = check(rid)
            except Exception as exc:  # noqa: BLE001 — a crash is a FAIL to report, not a silent box
                print(f"FAIL  the self check crashed: {type(exc).__name__}: {exc}")
                code = 1
        lines = buf.getvalue().splitlines()
        doc = {"at": now, "key": key, "ok": code == 0,
               "passed": sum(1 for ln in lines if ln.startswith("PASS")),
               "failed": [ln[6:] for ln in lines if ln.startswith("FAIL")], "lines": lines[-80:]}
        tmp = report.with_suffix(".tmp")
        tmp.write_text(json.dumps(doc, indent=1) + "\n")
        os.chmod(tmp, 0o644)
        os.replace(tmp, report)
        verdict = "ok" if code == 0 else "FAILED"
        _log(f"self check {rid}: {verdict} ({doc['passed']} passed, {len(doc['failed'])} failed)")
        ran += 1
    return ran


SELF_CHECK_UNIT = """[Unit]
Description=Canopy turn users: the box checks itself (no-op unless due)
After=canopy-turn-broker.service

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 {path} --self-check-due
TimeoutStartSec=900
"""


if __name__ == "__main__":
    if os.geteuid() != 0:
        sys.exit("canopy-turn-broker runs as root (it makes users and starts units)")
    if sys.argv[1:2] == ["--self-check-due"]:
        self_check_due()
        sys.exit(0)
    if sys.argv[1:2] == ["--install"]:
        install()
        sys.exit(0)
    if sys.argv[1:2] == ["--self-check"] and len(sys.argv) == 3:
        sys.exit(self_check(sys.argv[2]))
    if sys.argv[1:2] == ["--release"] and len(sys.argv) == 4:
        # Rollback: one agent's adopted folders back into the runner's home.
        r = {x["id"]: x for x in load_runners().values()}.get(sys.argv[2])
        if r is None:
            sys.exit(f"no runner {sys.argv[2]!r}")
        print("\n".join(release(TURNS_ROOT, r, sys.argv[3])) or "nothing adopted")
        sys.exit(0)
    serve()

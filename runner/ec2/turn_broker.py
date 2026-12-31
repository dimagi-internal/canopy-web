#!/usr/bin/env python3
"""canopy-turn-broker: start a turn's relay as that agent's own user, for a runner on this machine.

A runner's own user holds the box's vault key, through the KMS broker. So an agent's turns don't
run as it: each agent has a user of its own (`ct-<runner>-<agent>`), which holds nothing of the
runner's: not its home, not the key broker, not other agents' files. This root daemon makes that
user and starts its turns. The parts are the files beside it:

* `turn_names.py`: where things are and what they are called;
* `turn_users.py`: an agent's Linux user, what it owns and its network;
* `turn_folders.py`: an agent's folders on root's side, and the mirror of the runner's home its turns see;
* `turn_farm.py`: the shared toolchain and the runner's plugins, read-only;
* `turn_upkeep.py`: what is trimmed, swept and reaped;
* `turn_self_check.py`: whether all of it holds on this box.

How it is asked (the socket, its handler and the unit are `broker_base.py`, as for job_broker.py):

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

A runner uses it with RUNNER_TURN_USERS=1 in its env (cloud_runner.TURN_USERS), which
canopy-web sets unless told otherwise (apps/harness/box_features.py).
"""
from __future__ import annotations

import errno
import json
import os
import pathlib
import re
import select
import shutil
import socket
import stat
import subprocess
import sys
import threading
import time

from broker_base import (
    Refused,
    RunnerRequest,
    Server,
    bundle_code,
    install_daemon,
    leave_turn_note,
    listen,
    logger,
    peer_uid,
    read_body,
    systemd_version,
    turn_user,
    write_unit,
)
from turn_farm import is_under, plugin_share, shared_overlay
from turn_folders import (
    ADOPT_KINDS,
    CLONE_SOURCE,
    adopt,
    adopted_rel,
    agent_state,
    clone_source,
    grant_both,
    mirror_binds,
    own_clone,
    release,
    tmp_binds,
)
from turn_names import (
    HIDDEN,
    RELAY,
    SLUG,
    TURN_ID,
    TURNS_ROOT,
    load_runners,
    runner_root,
    turn_dir,
    turn_home,
    unit_name,
)
from turn_upkeep import (
    AGENT_LOCKS,
    CARE_LOOP_SECONDS,
    agent_argv,
    clear_tmp,
    clear_turn,
    maintain,
    run_reply,
    trim_caches,
)
from turn_users import (
    ATTACHMENTS_REL,
    ensure_user,
    grant_runner,
    link_attachments,
    make_dir,
    own_mount_parents,
    runner_locked,
    sync_turn_egress,
)

_log = logger("turn-broker")

SOCKET_PATH = os.environ.get("CANOPY_TURN_BROKER_SOCKET", "/run/canopy-turns/sock")
UNIT_PATH = pathlib.Path("/etc/systemd/system/canopy-turn-broker.service")
MIN_SYSTEMD = 254
MAX_ENV = 4 * 1024 * 1024
MAX_ARGV_WORDS = 512
MAX_ARGV_BYTES = 512 * 1024
MAX_ATTEMPTS = 50
#: More than the other daemons take: a start waits here while its agent's git runs.
MAX_CONNECTIONS = 64
BODY_DEADLINE_SECONDS = 30.0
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
        if not isinstance(req.get("slug"), str) or not SLUG.fullmatch(req["slug"]):
            raise Refused("That isn't an agent's name.")
        if req.get("kind") not in ADOPT_KINDS or not isinstance(req.get("name"), str):
            raise Refused("That isn't a folder the turn broker adopts.")
        return req
    if op == "git":
        if not isinstance(req.get("slug"), str) or not SLUG.fullmatch(req["slug"]):
            raise Refused("That isn't an agent's name.")
        if not isinstance(req.get("cwd"), str) or "\0" in req["cwd"]:
            raise Refused("That isn't a folder.")
        if req.get("do") not in GIT_JOBS:
            raise Refused(f"Only {' or '.join(GIT_JOBS)}.")
        return req
    if not isinstance(req.get("turn"), str) or not TURN_ID.fullmatch(req["turn"]):
        raise Refused("That isn't a turn id.")
    if op == "spawn":
        if not isinstance(req.get("slug"), str) or not SLUG.fullmatch(req["slug"]):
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
        # Another user's processes (their command lines carry prompts), its message queues and System V
        # shared memory stay unseen.
        "ProtectProc=invisible", "PrivateIPC=yes",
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


# ── a turn's own files, outside its agent's folders ──────────────────────────
#
# A turn reads a few files the runner writes for it and nothing else of the runner's: its secrets
# (CANOPY_AGENT_ENV_FILE and CANOPY_ON_USE_FILE, under /run/canopy/<runner uid>), who is asking (CANOPY_CALLER) and its
# connections' MCP config (`--mcp-config`). Every other runner path a turn's environment names
# (the runner's token, state, gog secret) stays out of sight: that is the point of a turn user.
# Each named file is copied AS THE RUNNER (it reads nothing the runner couldn't) into the attempt,
# taken over by root before it is looked at (so the runner cannot swap in a link), handed to the
# turn user alone, and mounted read-only at the path the turn was given.

TURN_FILE_ENV = ("CANOPY_AGENT_ENV_FILE", "CANOPY_ON_USE_FILE", "CANOPY_CALLER")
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
    if not all(any(is_under(p, r) for r in roots) for p in paths):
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
        if not any(is_under(path, r) for r in roots):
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
            if parents.count(parent) == 1 and is_under(parent, state)
            and PER_TURN_FOLDER.fullmatch(os.path.relpath(parent, state)) else (src, dest)
            for (src, dest), parent in zip(files, parents, strict=True)]


def git_safe_env(env: dict) -> dict:
    """The turn user runs git in a clone the runner owns: tell git it's safe (no `dubious
    ownership`), added after whatever GIT_CONFIG_* the runner already set."""
    n = int(env.get("GIT_CONFIG_COUNT") or 0) if str(env.get("GIT_CONFIG_COUNT") or "0").isdigit() else 0
    return {**env, "GIT_CONFIG_COUNT": str(n + 1), f"GIT_CONFIG_KEY_{n}": "safe.directory",
            f"GIT_CONFIG_VALUE_{n}": "*"}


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
                 if d != str(runner_home) and is_under(d, runner_home)]
        try:
            own_mount_parents(home, [*under, *more], uid, gid)
        except OSError as exc:
            raise Refused(f"Couldn't make the turn's folders ({exc.strerror}).") from None

    def spawn(self, req: dict, body: bytes, runner: dict, gone=lambda: False) -> dict:
        rid, slug, turn, cwd = runner["id"], req["slug"], req["turn"], req["cwd"]
        env = parse_env(body)
        runner_home = pathlib.Path(runner.get("home") or "/nonexistent")
        mirror_binds(self.root, runner, slug, cwd)   # refused before anything is made
        if is_under(env.get("CLAUDE_CONFIG_DIR") or "/", runner_home):
            raise Refused("That Claude login is a folder of the runner's, which an agent's own user can't use.")
        with AGENT_LOCKS.of(rid, slug):
            user, home, uid, gid = self._agent(runner, slug)
            own_clone(self.root, rid, slug, uid, gid)
            n, attempt = self._new_attempt(runner, turn)
            leave_turn_note(attempt.parent, slug, env.get("CANOPY_CHAT_SESSION") or "")
            env, argv = shared_overlay(env, req["argv"], runner_home, runner_home)
            env = git_safe_env(env)
            self.host.egress(uid, int(runner.get("uid") or 0), runner_locked(rid))
            files = [*turn_file_paths(env, argv), *turn_login_paths(runner_home, turn, env)]
            copies = snapshot_files(files, runner, attempt.with_name(f"files-{n}"), uid, gid, run=self.host.run)
            ro = [*plugin_share(self.root, rid, runner, run=self.host.run),
                  *clone_source(runner, slug, uid, run=self.host.run), *folder_mounts(copies, runner_home)]
            rw = [(str(home), str(runner_home)), *mirror_binds(self.root, runner, slug, cwd)[0],
                  *tmp_binds(self.root, runner, slug, cwd, uid, gid, mkdir=self.host.folder)]
            env["TMPDIR"] = "/tmp"  # the conversation's own (tmp_binds), not whatever the runner has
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
                if is_under(cwd, runner_home / "work" / "agents" / slug):
                    job.append("--link-state")   # a turn's own worktree; a chat's folder installs its own
            self._own_the_way_to(home, runner_home, rw, uid=uid, gid=gid)
            script = HERE / "agent_git.py"
            try:
                out = run_reply(self.host.run(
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


# ── the daemon ──────────────────────────────────────────────────────────────

def _hung_up(conn: socket.socket) -> bool:
    try:
        # select first: a recv on a socket with a timeout waits for it, and then raises.
        return bool(select.select([conn], [], [], 0)[0]) and conn.recv(1, socket.MSG_PEEK) == b""
    except (OSError, ValueError):
        return True


class TurnRequest(RunnerRequest):
    name, log, ops = "turn broker", staticmethod(_log), FIELDS

    def caller(self, uid: int) -> dict | None:
        return self.server.runners().get(uid)

    def reply(self, req, rest: bytes, caller: dict) -> dict:
        conn, req = self.request, validate_request(req)
        body = read_body(conn, rest, req["size"], time.monotonic() + BODY_DEADLINE_SECONDS) if req.get("size") else b""
        return self.server.broker.answer(req, body, caller, gone=lambda: _hung_up(conn))


class TurnServer(Server):
    """The broker's socket: who is asking comes from the kernel, never from the request."""

    def __init__(self, path: str, broker: TurnBroker, *, runners=load_runners, uid_of=peer_uid):
        self.broker, self.runners = broker, runners
        super().__init__(path, TurnRequest, uid_of=uid_of, max_connections=MAX_CONNECTIONS)


def _every(seconds: float, what: str, job) -> None:
    """`job()` for as long as the daemon runs: the loop outlives one bad pass."""
    def loop():
        while True:
            try:
                job()
            except Exception as exc:  # noqa: BLE001
                _log(f"{what}: {type(exc).__name__}: {exc}")
            time.sleep(seconds)
    threading.Thread(target=loop, daemon=True, name=what).start()


def serve(path: str = SOCKET_PATH) -> None:
    server = listen(path, lambda p: TurnServer(p, TurnBroker()))
    _log(f"listening on {path}")
    root = server.broker.root
    _every(60, "maintain", lambda: maintain(root, server.runners))
    # Its own loop: it takes minutes, and `maintain` keeps the turn users' egress.
    _every(CARE_LOOP_SECONDS, "caches", lambda: trim_caches(root, server.runners))
    _every(CARE_LOOP_SECONDS, "tmp", lambda: clear_tmp(root, server.runners))
    server.serve_forever()


# ── the unit ────────────────────────────────────────────────────────────────

#: The files this daemon is made of, itself first: installed together by
#: cloud_runner.install_turn_broker, and named together by the unit (`broker_base.bundle_code`).
BUNDLE = ("turn_broker.py", "broker_base.py", "turn_names.py", "turn_farm.py", "turn_folders.py", "turn_users.py",
          "turn_upkeep.py", "turn_self_check.py", "shared_env.py", "prune_caches.py", "agent_git.py")
HERE = pathlib.Path(os.path.abspath(__file__)).parent

UNIT = """# code {code}
[Unit]
Description=Canopy turn broker: start an agent's turn as that agent's own user
After=canopy-runners.service

[Service]
Type=simple
ExecStart=/usr/bin/python3 {here}/turn_broker.py
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
"""

SELF_CHECK_UNIT = """[Unit]
Description=Canopy turn users: the box checks itself (no-op unless due)
After=canopy-turn-broker.service

[Service]
Type=oneshot
ExecStart=/usr/bin/python3 {here}/turn_self_check.py --due
TimeoutStartSec=900
"""


def ensure_acl_tools(*, run=subprocess.run, which=shutil.which) -> bool:
    """setfacl, which every turn user's folders are shared through. Not on every Ubuntu image
    (a box without it refuses every turn user, so no agent's turn starts there)."""
    if which("setfacl"):
        return True
    env = {"PATH": "/usr/sbin:/usr/bin:/sbin:/bin", "DEBIAN_FRONTEND": "noninteractive"}
    res = run(["apt-get", "install", "-y", "-qq", "acl"], env=env, capture_output=True, text=True, timeout=600)
    if res.returncode != 0:
        run(["apt-get", "update", "-qq"], env=env, capture_output=True, text=True, timeout=600)
        res = run(["apt-get", "install", "-y", "-qq", "acl"], env=env, capture_output=True, text=True, timeout=600)
    if res.returncode != 0:
        _log("no setfacl and `apt-get install acl` failed: no agent's turn can start here")
    return res.returncode == 0


def install(*, run=subprocess.run, unit_path: pathlib.Path | None = None) -> bool:
    """ROOT: canopy-turn-broker.service, started, and the self check's unit beside it."""
    unit_path = unit_path or UNIT_PATH
    ensure_acl_tools(run=run)
    write_unit(unit_path.with_name("canopy-turn-self-check.service"), SELF_CHECK_UNIT.format(here=HERE), run)
    return install_daemon(unit_path, UNIT.format(here=HERE, code=bundle_code(HERE, BUNDLE)), run)


def main(argv: list) -> None:
    if os.geteuid() != 0:
        sys.exit("canopy-turn-broker runs as root (it makes users and starts units)")
    if not argv:
        serve()
    elif argv == ["--install"]:
        install()
    elif argv[0] == "--release" and len(argv) == 3:
        # One agent's adopted folders back into the runner's home.
        runner = {x["id"]: x for x in load_runners().values()}.get(argv[1])
        if runner is None:
            sys.exit(f"no runner {argv[1]!r}")
        print("\n".join(release(TURNS_ROOT, runner, argv[2])) or "nothing adopted")
    else:
        # Never `serve` for something it doesn't know: a second broker takes the first one's socket.
        sys.exit("usage: turn_broker.py [--install | --release <runner-id> <agent>]")


if __name__ == "__main__":
    main(sys.argv[1:])

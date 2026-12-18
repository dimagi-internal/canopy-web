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
import hashlib
import json
import os
import pathlib
import pwd
import re
import shutil
import socket
import socketserver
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

FIELDS = {
    "status": set(),
    "spawn": {"turn", "slug", "argv", "cwd", "stdin", "size"},
    "signal": {"turn", "attempt", "sig"},
    "clear": {"turn"},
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


def inside(path: str, base: pathlib.Path) -> bool:
    try:
        resolved = pathlib.Path(os.path.realpath(path))
    except (OSError, ValueError):
        return False
    return resolved == base or base in resolved.parents


def relay_argv(unit: str, user: str, home: pathlib.Path, attempt: pathlib.Path,
               ro_binds: list | tuple = ()) -> list:
    """The `systemd-run` for one attempt's relay: the agent's user, no privileges, none of the
    runner's paths. The relay is root-owned code; what it runs is the turn's own command.
    `ro_binds` ((source, dest) pairs, `plugin_share`) are mounted read-only into the unit."""
    props = [
        "NoNewPrivileges=yes", "PrivateTmp=yes", "ProtectSystem=strict", "ProtectHome=tmpfs",
        "ProtectKernelTunables=yes", "ProtectKernelModules=yes", "ProtectControlGroups=yes",
        "RestrictSUIDSGID=yes", "LockPersonality=yes", "UMask=0007", "KillMode=control-group",
        f"ReadWritePaths={home} {attempt}",
        "InaccessiblePaths=" + " ".join(f"-{p}" for p in HIDDEN),
    ]
    if ro_binds:
        props.append("BindReadOnlyPaths=" + " ".join(f"-{src}:{dest}" for src, dest in ro_binds))
    argv = ["systemd-run", "--quiet", "--collect", f"--unit={unit}", f"--uid={user}", f"--gid={user}",
            f"--working-directory={attempt}", f"--setenv=HOME={home}"]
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
PLUGIN_SHARE = (".claude/plugins/cache", ".claude/plugins/data/*/node-deps", ".local/share/uv/python")
#: Farms kept per runner (the newest), and how old another must be before it goes: a running
#: turn has its farm mounted, and removing the files under a mount pulls them from the turn.
FARMS_KEPT = 2
FARM_MIN_AGE_SECONDS = 24 * 3600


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
    bin/. Without a published toolchain only HOME changes."""
    env = {**env, "HOME": str(turn_home)}
    se = _shared_env()
    extra = se.turn_env(prefix or SHARED_PREFIX) if se else {}
    if not extra:
        return env, argv
    shared_bin = extra["CANOPY_SHARED_BIN"]
    keep = [p for p in env.get("PATH", "").split(":") if p and not _under(p, runner_home)]
    env.update(extra)
    env["PATH"] = ":".join([shared_bin, *(keep or ["/usr/local/bin", "/usr/bin", "/bin"])])
    first = argv[0] if argv else ""
    if os.path.isabs(first) and _under(first, runner_home):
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
    runner's whole cache), so only a runner's very first turn waits for one. [] on anything
    unexpected: the turn runs without the runner's plugins rather than not at all."""
    home = pathlib.Path(runner.get("home") or "")
    uid, gid = runner.get("uid"), runner.get("gid")
    if not home.is_absolute() or type(uid) is not int or type(gid) is not int or uid <= 0:
        return []
    rels: list[str] = []
    for pattern in PLUGIN_SHARE:
        for p in sorted(home.glob(pattern)):
            rel = str(p.relative_to(home))
            if os.path.realpath(p) == str(p) and p.is_dir():
                rels.append(rel)
    if not rels:
        return []
    key_src = [str(uid)]
    for name in (".claude/plugins/installed_plugins.json", ".claude/plugins/cache", *rels):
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
            _prune_farms(share, keep=farm.name, now=now)
            return _farm_binds(farm, home)
        ready = _newest_farm(share)
        if ready is None:
            return _farm_binds(farm, home) if _make_farm(farm, home, rels, uid, gid, run, runner_id) else []
        threading.Thread(target=_make_farm, args=(farm, home, rels, uid, gid, run, runner_id),
                         daemon=True, name=f"farm-{runner_id}").start()
        return _farm_binds(ready, home)
    except OSError as exc:
        _log(f"runner {runner_id}: no plugin farm ({exc})")
        return []


#: Farms being made, so two turns starting at once make one.
_FARMING: set = set()
_FARMING_LOCK = threading.Lock()


def _make_farm(farm: pathlib.Path, home: pathlib.Path, rels: list, uid: int, gid: int, run,
               runner_id: str) -> bool:
    with _FARMING_LOCK:
        if str(farm) in _FARMING:
            return False
        _FARMING.add(str(farm))
    tmp = farm.with_name(f".{farm.name}.{os.getpid()}.{threading.get_ident()}")
    try:
        shutil.rmtree(tmp, ignore_errors=True)
        tmp.mkdir(mode=0o755)
        for i, rel in enumerate(rels):
            dest = tmp / str(i)
            dest.mkdir(mode=0o755)
            os.chown(dest, uid, gid)
            res = run(["cp", "-al", "--", f"{home / rel}/.", f"{dest}/"], user=uid, group=gid,
                      extra_groups=[], capture_output=True, text=True, timeout=300)
            if res.returncode != 0:
                _log(f"runner {runner_id}: no plugin farm ({(res.stderr or '').strip()[:200]})")
                return False
        (tmp / ".done").write_text("\n".join(rels) + "\n")
        if (farm / ".done").exists():
            return True
        shutil.rmtree(farm, ignore_errors=True)
        os.rename(tmp, farm)
        return True
    except OSError as exc:
        _log(f"runner {runner_id}: no plugin farm ({exc})")
        return False
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
        with _FARMING_LOCK:
            _FARMING.discard(str(farm))


def _farm_binds(farm: pathlib.Path, home: pathlib.Path) -> list[tuple[str, str]]:
    rels = [r for r in (farm / ".done").read_text().splitlines() if r]
    return [(str(farm / str(i)), str(home / rel)) for i, rel in enumerate(rels)]


def _newest_farm(share: pathlib.Path) -> pathlib.Path | None:
    done = [f for f in share.iterdir() if not f.name.startswith(".") and (f / ".done").is_file()]
    return max(done, key=lambda f: (f / ".done").stat().st_mtime, default=None)


def _prune_farms(share: pathlib.Path, *, keep: str, now: float | None = None) -> None:
    now = now or time.time()
    farms = sorted((f for f in share.iterdir() if f.is_dir() and not f.is_symlink() and not f.name.startswith(".")),
                   key=lambda f: f.stat().st_mtime, reverse=True)
    for f in farms[FARMS_KEPT:]:
        if f.name != keep and now - f.stat().st_mtime > FARM_MIN_AGE_SECONDS:
            shutil.rmtree(f, ignore_errors=True)


# ── root's side effects (injected in tests) ─────────────────────────────────

def ensure_user(user: str, home: pathlib.Path, run=subprocess.run) -> tuple:
    try:
        pw = pwd.getpwnam(user)
    except KeyError:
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
    path.mkdir(parents=True, exist_ok=True)
    os.chown(path, uid, gid)
    os.chmod(path, mode)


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

class TurnBroker(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def __init__(self, path: str, *, root: pathlib.Path = TURNS_ROOT, run=subprocess.run,
                 runners=load_runners, uid_of=peer_uid, ensure=ensure_user, grant=grant_runner,
                 mkdir=make_dir, share=plugin_share, overlay=shared_overlay):
        self.root = pathlib.Path(root)
        self.run, self.runners, self.uid_of = run, runners, uid_of
        self.share, self.overlay = share, overlay
        self.ensure, self.grant, self.mkdir = ensure, grant, mkdir
        self._lock = threading.Lock()
        super().__init__(path, _Handler)

    def dispatch(self, req: dict, body: bytes, runner: dict) -> dict:
        return getattr(self, f"_op_{req['op']}")(req, body, runner)

    def _op_status(self, req, body, runner) -> dict:
        version = systemd_version(self.run)
        return {"ok": True, "supported": version >= MIN_SYSTEMD, "systemd": version}

    def _op_spawn(self, req, body, runner) -> dict:
        rid, slug, turn = runner["id"], req["slug"], req["turn"]
        env = parse_env(body)
        user = turn_user(rid, slug)
        home = turn_home(self.root, rid, slug)
        if not inside(req["cwd"], home):
            raise Refused("A turn runs inside its agent's own folder.")
        with self._lock:
            uid, gid = self.ensure(user, home, self.run)
            for d in (self.root, runner_root(self.root, rid), home.parent, turn_dir(self.root, rid, turn).parent):
                self.mkdir(d, 0, 0, 0o755)
            self.mkdir(home, uid, gid, 0o700)
            self.grant(home, runner["user"], self.run)
            base = turn_dir(self.root, rid, turn)
            self.mkdir(base, uid, gid, 0o700)
            self.grant(base, runner["user"], self.run)
            n = 1
            while (base / f"attempt-{n}").exists():
                n += 1
            if n > MAX_ATTEMPTS:
                raise Refused("That turn has had too many attempts.")
            attempt = base / f"attempt-{n}"
            self.mkdir(attempt, uid, gid, 0o700)
            self.grant(attempt, runner["user"], self.run)
            env, argv = self.overlay(env, req["argv"], pathlib.Path(runner.get("home") or "/nonexistent"), home)
            binds = self.share(self.root, rid, runner, run=self.run)
            spec = {"argv": argv, "cwd": req["cwd"], "stdin": req["stdin"], "turn_user": True}
            self._write_owned(attempt / "spawn.json", json.dumps(spec).encode(), uid, gid, 0o640)
            # Only the turn user can read its environment; the relay removes it before it starts.
            self._write_owned(attempt / "env.json", json.dumps(env).encode(), uid, gid, 0o600, acl=False)
        unit = unit_name(turn, n)
        res = self.run(relay_argv(unit, user, home, attempt, binds), capture_output=True, text=True)
        if res.returncode != 0:
            (attempt / "env.json").unlink(missing_ok=True)
            raise Refused(f"The turn's relay didn't start ({(res.stderr or '').strip()[:200]}).")
        _log(f"runner {rid}: {slug} turn {turn[:8]} attempt {n} as {user}")
        return {"ok": True, "attempt": str(attempt), "user": user, "unit": unit}

    def _write_owned(self, path: pathlib.Path, data: bytes, uid: int, gid: int, mode: int,
                     acl: bool = True) -> None:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
        try:
            os.fchown(fd, uid, gid)
            os.write(fd, data)
        finally:
            os.close(fd)
        if not acl:
            # A default ACL on the folder gave the runner a copy: take it off this file.
            self.run(["setfacl", "-b", str(path)], capture_output=True)
        os.chmod(path, mode)

    def _op_signal(self, req, body, runner) -> dict:
        attempt = turn_dir(self.root, runner["id"], req["turn"]) / f"attempt-{req['attempt']}"
        if not attempt.is_dir():
            raise Refused("That turn isn't this runner's on this machine.")
        res = self.run(["systemctl", "kill", f"--signal={req['sig']}", f"--kill-whom={SIGNALS[req['sig']]}",
                        unit_name(req["turn"], req["attempt"])], capture_output=True, text=True)
        return {"ok": res.returncode == 0}

    def _op_clear(self, req, body, runner) -> dict:
        base = turn_dir(self.root, runner["id"], req["turn"])
        if not base.is_dir():
            return {"ok": True}
        for a in base.glob("attempt-*"):
            n = a.name.partition("-")[2]
            if n.isdigit():
                self.run(["systemctl", "kill", "--signal=KILL", "--kill-whom=all",
                          unit_name(req["turn"], int(n))], capture_output=True)
        shutil.rmtree(base, ignore_errors=True)
        return {"ok": not base.exists()}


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


class _Handler(socketserver.BaseRequestHandler):
    def handle(self) -> None:
        server: TurnBroker = self.server  # type: ignore[assignment]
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
                reply = server.dispatch(req, body, runner)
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
    server = TurnBroker(path)
    os.chmod(path, 0o666)   # any local process may CONNECT; only a runner uid is answered
    _log(f"listening on {path}")
    server.serve_forever()


UNIT = """[Unit]
Description=Canopy turn broker: start an agent's turn as that agent's own user
After=canopy-runners.service

[Service]
Type=simple
Environment=CANOPY_TURN_BROKER_SHA={sha}
ExecStart=/usr/bin/python3 {path}
Restart=always
RestartSec=5

[Install]
WantedBy=multi-user.target
"""


def install(*, run=subprocess.run, unit_path: pathlib.Path | None = None) -> bool:
    """ROOT: write canopy-turn-broker.service for this file and start it. Idempotent."""
    unit_path = unit_path or UNIT_PATH
    here = os.path.abspath(__file__)
    text = UNIT.format(path=here, sha=hashlib.sha256(pathlib.Path(here).read_bytes()).hexdigest())
    try:
        changed = unit_path.read_text() != text
    except OSError:
        changed = True
    if changed:
        unit_path.write_text(text)
        run(["systemctl", "daemon-reload"], capture_output=True)
    run(["systemctl", "enable", "--now", "--no-block", "canopy-turn-broker.service"], capture_output=True)
    if changed:
        run(["systemctl", "restart", "--no-block", "canopy-turn-broker.service"], capture_output=True)
    return changed


if __name__ == "__main__":
    if os.geteuid() != 0:
        sys.exit("canopy-turn-broker runs as root (it makes users and starts units)")
    if sys.argv[1:2] == ["--install"]:
        install()
        sys.exit(0)
    serve()

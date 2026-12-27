"""The turn broker's housekeeping: farms, orphans, /tmp, caches, idle chats, and attempts nobody tracks."""
from __future__ import annotations

import contextlib
import json
import os
import pathlib
import pwd
import re
import shutil
import stat
import subprocess
import threading
import time

from broker_base import Refused, logger, turn_user
from turn_farm import SHARED_PREFIX, prune_farms
from turn_folders import (
    ADOPT_KINDS,
    TMP_PRESSURE_PCT,
    _disk_pct,
    adopted_path,
    adopted_rel,
    agent_state,
    close_state,
    gc_orphans,
    gc_tmp,
    open_parent,
)
from turn_names import HIDDEN, RELAY, TURN_ID, runner_root, turn_dir, turn_home, unit_name
from turn_users import own_mount_parents, runner_locked, sync_turn_egress, uid_running

_log = logger("turn-broker")

#: How often the conversations' temp folders are looked at, and on a filling disk.
TMP_GC_EVERY, TMP_GC_EVERY_FULL = 3600, 1800
_TMP_GC = {"at": 0.0}
#: A turn user's own download caches: trimmed this often, when no process of its is running, to
#: these sizes. Every agent has a home of its own, so a machine holds one of each per agent.
CACHES_EVERY = 3600
CACHE_LIMITS = ("--npm-max-mb", "200", "--uv-max-mb", "500", "--unused-days", "3")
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
        "PrivateNetwork=yes", "PrivateIPC=yes", "ProtectProc=invisible", "ProtectKernelTunables=yes",
        "ProtectKernelModules=yes", "ProtectControlGroups=yes", "RestrictSUIDSGID=yes", "LockPersonality=yes",
        "UMask=0007", "KillMode=control-group", f"RuntimeMaxSec={seconds}",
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


def run_reply(res) -> dict:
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
        pfd = open_parent(pathlib.Path(runner["home"]), parents, runner["uid"], runner["gid"])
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
        out = run_reply(run(sweep_home_argv(user, home, runner["home"], f"canopy-sweep-{user}", state),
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
        _leave_record(record, rows)
    return row


def _leave_record(path: pathlib.Path, doc: dict) -> None:
    tmp = path.with_suffix(".new")
    tmp.write_text(json.dumps(doc))
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)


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
                if os.geteuid() == 0:
                    with contextlib.suppress(Refused):   # said by the next turn's start, which it refuses
                        close_state(share, "", runner["user"], run)
                prune_farms(share, now=now)
    with contextlib.suppress(OSError):
        keep_canopy_in_step(runners, run=run)


def clear_tmp(root: pathlib.Path, runners, *, now: float | None = None, disk_pct=_disk_pct, gc=gc_tmp) -> bool:
    """Clear idle conversations' temp folders when it is time. On a thread of its own: a full machine has
    a million files to remove. What went is left for the runner's `turn_users` check in `<runner>/tmp-sweep.json`.
    -> was it time."""
    now = time.time() if now is None else now
    try:
        every = TMP_GC_EVERY_FULL if disk_pct(root) >= TMP_PRESSURE_PCT else TMP_GC_EVERY
    except OSError:
        return False   # no runner has had a turn user yet
    if now - _TMP_GC["at"] < every:
        return False
    _TMP_GC["at"] = now
    for runner in runners().values():
        try:
            gone = gc(root, runner)
        except OSError as exc:
            _log(f"runner {runner['id']}: temp folders not cleared: {exc}")
            continue
        for name, freed in gone.items():
            _log(f"runner {runner['id']}: cleared {name} ({freed / 2**20:.0f} MB)")
        with contextlib.suppress(OSError):
            _leave_record(runner_root(root, runner["id"]) / "tmp-sweep.json",
                          {"at": int(now), "freed": sum(gone.values()), "conversations": len(gone)})
    return True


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
        if not (d.is_dir() and TURN_ID.fullmatch(d.name)) or os.path.lexists(state / d.name):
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

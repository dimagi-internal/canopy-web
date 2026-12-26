"""An agent's own Linux user: making it, what it owns on the way to a mount, and its network rules."""
from __future__ import annotations

import contextlib
import json
import os
import pathlib
import pwd
import shutil
import subprocess
import threading
import time

from broker_base import Refused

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
            # Twice: the self check, a process of its own, may change the chain between list and load.
            if not any(_replace_turn_rules(tool, turn_uid, want, run) for _ in range(2)):
                raise Refused(f"{tool} refused a turn user's egress rules.")
        except OSError as exc:
            if locked:
                raise Refused(f"Couldn't set the turn user's egress ({exc}).") from None


def _replace_turn_rules(tool: str, turn_uid: int, want: list, run) -> bool:
    """This user's rules in the chain become `want`, in one step: the user is never without the old
    ones or the new, and a refusal leaves the old. Other users' rules are left alone."""
    listed = run([tool, "-S", TURN_EGRESS_CHAIN], capture_output=True, text=True)
    if listed.returncode != 0:
        return False
    mine = [line.split()[2:] for line in (listed.stdout or "").splitlines()
            if line.startswith(f"-A {TURN_EGRESS_CHAIN} ") and f"--uid-owner {turn_uid} " in line + " "]
    if mine == want:
        return True
    lines = [f"{flag} {TURN_EGRESS_CHAIN} {' '.join(rule)}" for flag, rules in (("-D", mine), ("-A", want))
             for rule in rules]
    return run([f"{tool}-restore", "-w", "5", "--noflush"], input="\n".join(["*filter", *lines, "COMMIT", ""]),
               capture_output=True, text=True).returncode == 0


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


# ── root's side effects (injected in tests) ─────────────────────────────────

_USERADD_LOCK = threading.Lock()   # useradd refuses while another holds /etc/passwd


def ensure_user(user: str, home: pathlib.Path, run=subprocess.run) -> tuple:
    """The agent's user, made if it isn't there. Two agents never share one: a user of this name whose
    home is not this agent's is another's (`x`'s agent `y-z` and `x-y`'s agent `z` read alike)."""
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
    if os.path.normpath(pw.pw_dir) != os.path.normpath(home):
        raise Refused("Another agent on this machine has that user name: rename the runner or the agent.")
    return pw.pw_uid, pw.pw_gid


def close_state(folder: pathlib.Path, turn_user_name: str, runner_user: str, run=subprocess.run) -> None:
    """Only this agent's turn user ("" for none) and its runner may pass into a folder of root's: an
    agent's adopted folders, or a runner's plugin farms. What is in one was private because the
    runner's home is; much of it is 0755 itself, so without this every other turn user could read it
    here. A turn it is mounted in needs no way through it. Set in one step: a chmod first would shut
    out the turns running in it until the ACL was back."""
    users = [f"u:{u}:r-x" for u in (turn_user_name, runner_user) if u]
    spec = ",".join(["u::rwx", "g::---", "o::---", *users, "m::r-x"])
    res = run(["setfacl", "--set", spec, str(folder)], capture_output=True, text=True)
    if res.returncode != 0:
        raise Refused(f"Couldn't close the folder to others ({(res.stderr or '').strip()[:200]}).")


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

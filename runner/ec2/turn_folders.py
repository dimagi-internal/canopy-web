"""An agent's own folders, on root's side: adopted from the runner's home, seen by its turns at the runner's paths."""
from __future__ import annotations

import contextlib
import os
import pathlib
import pwd
import re
import shutil
import stat
import struct
import subprocess
import time

from broker_base import Refused, logger, turn_user
from turn_farm import is_under
from turn_names import TURN_ID, runner_root
from turn_users import close_state

_log = logger("turn-broker")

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
    "attachments": ("work/attachments/{name}", TURN_ID),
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


def root_dirs(*dirs: pathlib.Path) -> None:
    for d in dirs:
        d.mkdir(mode=0o755, exist_ok=True)
        if os.geteuid() == 0:
            os.chown(d, 0, 0)
        os.chmod(d, 0o755)


def open_parent(home: pathlib.Path, parts: list, uid: int, gid: int) -> int:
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


#: How many files one `setfacl` is given, each held open while it runs.
GRANT_BATCH = 100


def _shared_entries(top: pathlib.Path, owners: tuple):
    """(fd, is it a folder) for `top` and everything in it that may be shared: folders and plain
    files of `owners`. Every step is opened from the folder above it and no link is followed, so an fd
    is on what is in the tree, whatever a turn does there meanwhile. A file with a second name is
    passed over unless it is the first owner's (the turn's): the other name may be outside the tree.
    The caller closes each fd."""
    def opened(name, dir_fd=None):
        try:
            fd = os.open(name, os.O_PATH | os.O_NOFOLLOW, dir_fd=dir_fd)
        except FileNotFoundError:
            return None   # a turn is running in it, and removed that
        st = os.fstat(fd)
        folder = stat.S_ISDIR(st.st_mode)
        if st.st_uid in owners and (folder or (stat.S_ISREG(st.st_mode)
                                               and (st.st_nlink == 1 or st.st_uid == owners[0]))):
            return fd, folder
        os.close(fd)
        return None

    first = opened(top)
    if first is None:
        raise Refused("That isn't a folder of the agent's.")
    yield first
    for _top, dirs, files, dir_fd in os.fwalk(top):
        for name in [*dirs, *files]:
            got = opened(name, dir_fd)
            if got:
                yield got


def grant_both(path: pathlib.Path, turn_user_name: str, runner_user: str, run=subprocess.run, *,
               owners: tuple | None = None) -> None:
    """The agent's turn user and its runner both read and write the tree, now and for new files.
    `setfacl` is given open files, never a path a turn could change."""
    if owners is None:
        owners = tuple(pwd.getpwnam(u).pw_uid for u in (turn_user_name, runner_user))
    now = ",".join([f"u:{turn_user_name}:rwX", f"u:{runner_user}:rwX", "m::rwx"])
    new = ",".join([f"d:u:{turn_user_name}:rwX", f"d:u:{runner_user}:rwX", "d:m::rwx"])

    def grant(entries: list) -> None:
        for spec, fds in ((f"{now},{new}", [fd for fd, folder in entries if folder]),
                          (now, [fd for fd, folder in entries if not folder])):
            if not fds:
                continue
            res = run(["setfacl", "-m", spec, "--", *(f"/proc/self/fd/{fd}" for fd in fds)], pass_fds=fds,
                      capture_output=True, text=True, timeout=900)
            if res.returncode != 0:
                raise Refused("Couldn't share the agent's folder with its turns "
                              f"({(res.stderr or '').strip()[:200]}).")

    batch: list = []
    try:
        for entry in _shared_entries(path, owners):
            batch.append(entry)
            if len(batch) == GRANT_BATCH:
                grant(batch)
                while batch:
                    os.close(batch.pop()[0])
        grant(batch)
    except (OSError, RecursionError) as exc:
        raise Refused(f"Couldn't share the agent's folder with its turns ({type(exc).__name__}).") from None
    finally:
        for fd, _folder in batch:
            os.close(fd)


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
    root_dirs(root, runner_root(root, rid), state.parent)
    if not state.is_dir():
        root_dirs(state)
    if os.geteuid() == 0:
        close_state(state, turn_user(rid, slug), runner["user"], run)
    root_dirs(dest.parent)
    *parents, leaf = adopted_rel(kind, slug, name).split("/")
    pfd = open_parent(home, parents, uid, gid)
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
            pfd = open_parent(home, parents, runner["uid"], runner["gid"])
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
            if is_under(real, entry) and is_under(cwd, mirror):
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
    root_dirs(root, runner_root(root, runner_id), state.parent)
    if not state.is_dir():
        root_dirs(state)
    root_dirs(dest.parent)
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


def tmp_binds(root: pathlib.Path, runner: dict, slug: str, cwd: str, uid: int, gid: int, *,
              mkdir) -> list[tuple[str, str]]:
    """(source, dest) for the /tmp and /var/tmp of the conversation in `cwd`: in a folder of
    root's, the turn user's own."""
    base = agent_state(root, runner["id"], slug) / "tmp"
    conversation = base / encode_project_dir(os.path.normpath(cwd))[:255]
    root_dirs(base, conversation)
    out = []
    for leaf, dest in (("tmp", "/tmp"), ("var-tmp", "/var/tmp")):
        mkdir(conversation / leaf, uid, gid, 0o700)
        out.append((str(conversation / leaf), dest))
    return out


def turn_tmp_name(turn: str) -> str:
    """Short: a unix socket's whole path has 108 bytes, and tools make theirs under TMPDIR."""
    return f"turn-{turn[:13]}"


def turn_tmp(root: pathlib.Path, runner: dict, slug: str, cwd: str, turn: str, uid: int, gid: int) -> dict:
    """The turn's own folder in its conversation's /tmp (`tmp_binds`, made first), as the TMPDIR its
    tools use: `clear_turn_tmp` removes it with the turn. Claude Code's own folder, its scratchpad
    among it, would follow TMPDIR, so it is named too: it stays in /tmp for the next turn."""
    env = {"TMPDIR": "/tmp", "CLAUDE_CODE_TMPDIR": "/tmp"}
    tmp = agent_state(root, runner["id"], slug) / "tmp" / encode_project_dir(os.path.normpath(cwd))[:255] / "tmp"
    flags, name = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, turn_tmp_name(turn)
    # The agent's turns can write in /tmp, so nothing there is followed. Anything in the way: /tmp itself.
    with contextlib.suppress(OSError):
        parent = os.open(tmp, flags)
        try:
            with contextlib.suppress(FileExistsError):
                os.mkdir(name, 0o700, dir_fd=parent)
            fd = os.open(name, flags, dir_fd=parent)
            try:
                os.fchown(fd, uid, gid)
            finally:
                os.close(fd)
            env["TMPDIR"] = f"/tmp/{name}"
        finally:
            os.close(parent)
    return env


def clear_turn_tmp(root: pathlib.Path, runner_id: str, turn: str) -> None:
    """Remove a finished turn's TMPDIR (`turn_tmp`). One with a git repo in it stays with the
    conversation's /tmp (`gc_tmp`): work there may exist nowhere else."""
    if not TURN_ID.fullmatch(turn):
        return
    for path in (runner_root(root, runner_id) / "agents").glob(f"*/tmp/*/tmp/{turn_tmp_name(turn)}"):
        if path.is_symlink() or any(".git" in dirs or ".git" in files for _top, dirs, files in os.walk(path)):
            continue
        shutil.rmtree(path, ignore_errors=True)


def _newest_mtime(path: pathlib.Path, enough: float) -> tuple[float, bool]:
    """(newest mtime under `path`, whether it holds a git repo). Stops at one past `enough`, which
    is also the answer for a tree that cannot be walked."""
    newest, repo = os.lstat(path).st_mtime, False
    try:
        for _top, dirs, files, dir_fd in os.fwalk(path):
            if newest >= enough:
                break
            repo = repo or ".git" in dirs or ".git" in files
            for name in dirs + files:
                with contextlib.suppress(OSError):
                    newest = max(newest, os.lstat(name, dir_fd=dir_fd).st_mtime)
    except (OSError, RecursionError):
        newest = max(newest, enough)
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

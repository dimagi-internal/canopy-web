"""A session's WORK, packed on one box and unpacked on another — the code half
of a transfer (`apps/canopy_sessions/handoff.py` is the server half).

A transfer used to carry the conversation's history and nothing else: the new
box started in a fresh worktree and was told "anything never pushed did not
come with you". Replaying the transcript is no substitute — measured on one
session, 6 of 11 uncommitted files had been changed by shell commands the
transcript only names. A diff is exact. So the SOURCE runner packs its own
worktree with plain git (no Claude tokens: an account out of tokens still has a
working runner), canopy-web holds it, and the TARGET runner unpacks it before the
agent looks:

* the branch and HEAD sha;
* local-only commits (`git bundle` of HEAD against origin's default branch, so a
  commit whose remote branch was deleted after a squash merge still travels);
* the staged and the unstaged diff, separately, so the index comes back too;
* untracked, non-ignored files — never an ignored one, and never one whose name
  says it is a secret (`.env`, keys), which is skipped and NAMED;
* optionally the Claude transcript, so a box that runs Claude itself can resume
  the conversation rather than start cold.

Restore refuses rather than clobbers: a worktree that already has changes, or one
of a different repo, is left alone and the report says why. It then checks its
own work — `git status`, HEAD and the diff must equal what the source had.

A session whose folder is NOT a git checkout (an agent that works in a plain
folder) is packed as a FOLDER snapshot (`"kind": "folder"`): its files, with
their permissions and a checksum each, under the same skip rules as untracked
files. Restore lays them down (creating the folder if it is missing, never over a
different file already there) and checks every checksum instead of `git status`.
A GIT snapshot whose target folder is not a checkout (the target has no clone of
the repo) makes the folder one, from the snapshot's origin, and then restores as
usual; if that fails the folder is left as it was found.

The git CLONES a session made outside its checkout (`clones.py`) travel too: the ones
holding work that is on no remote (commits on any branch, changes, untracked files) are
packed the same way and restored under CLONES_DIR in the session's folder. One that could
not be carried is named (`clones_left`), and then the restore is not `ok`: the box it left
still holds the only copy. Not so a test copy (`_test_copy`), which travels when it can and is only
named when it cannot (`clones_tests`). The loose files of its scratch folder travel as well, under
SCRATCH_DIR: they are working files, so one that stays is named (`scratch.left`) and the
restore is `ok` without it. No remote URL is ever packed or reported, only the normalized repo.

Stdlib only, and imported by BOTH runners (the cloud box puts this package on its
path, `_expose_repo_packages`), so the two cannot disagree about the format.
"""
from __future__ import annotations

import base64
import contextlib
import fnmatch
import hashlib
import io
import json
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
import zlib
from pathlib import Path, PurePosixPath

from . import clones, platform_jobs
from .platform_jobs import no_window

FORMAT = 1

#: The whole archive, compressed. canopy-web refuses more than this too.
MAX_ARCHIVE_BYTES = 24 * 1024 * 1024
#: One untracked file. A bigger one is skipped and named, not silently dropped.
MAX_FILE_BYTES = 8 * 1024 * 1024
#: Upload chunk: the JSON request (base64, +33%) stays under Django's 2.5 MB
#: request-body ceiling.
CHUNK_BYTES = 1536 * 1024

#: Untracked files never carried even when not ignored: their name says secret.
SECRET_PATTERNS = (
    ".env", ".env.*", "*.env", ".envrc", "*.pem", "*.key", "*.p12", "*.pfx",
    "id_rsa*", "id_ed25519*", "id_ecdsa*", ".npmrc", ".pypirc", ".netrc",
    "*credentials*", "*secret*", ".git-credentials", "*.keystore",
)

#: Where the restore report lands: inside the worktree's own git dir, so it is
#: never part of `git status`, and the agent's first command can read it.
MARKER = "canopy-handoff.json"

#: The same report beside a FOLDER snapshot's files, where there is no git dir.
FOLDER_MARKER = ".canopy-handoff.json"

#: A folder snapshot carries at most this many files; more is refused, not truncated.
MAX_FOLDER_FILES = 5000
#: Directories a folder snapshot never walks into: what a `.gitignore` would leave
#: out of an untracked-file list (dependencies, caches, build output). Named as
#: skipped, so the target knows to recreate them.
FOLDER_SKIP_DIRS = frozenset({
    ".git", "node_modules", ".venv", "venv", "__pycache__", ".mypy_cache",
    ".pytest_cache", ".ruff_cache", ".tox", ".cache", "dist", "build", ".next",
})

#: The most a clone that travels with its whole history may take (`_only_here`). A test repo is far
#: smaller; a big project copied from a folder here must not push the conversation out of the move.
MAX_WHOLE_BYTES = 4 * 1024 * 1024
#: Where a move puts the session's clones, in its folder; kept out of `git status`
#: (`info/exclude`), and found there again by the next move.
CLONES_DIR = ".canopy-clones"
#: Clones looked at in one move, and the seconds they may take: canopy-web waits
#: `handoff.CAPTURE_WAIT` for the whole snapshot. Past either, the rest are named as left.
MAX_CLONES = 30
CLONES_SECONDS = 60.0
#: How much longer the clones past those limits are only LOOKED at, to name just those that hold work.
CLEAN_SECONDS = 20.0

#: Where a move puts the loose files of the session's scratch folder (`clones.scratchpads`), by the
#: Claude session they are of; hidden and found again as CLONES_DIR is.
SCRATCH_DIR = ".canopy-scratch"
#: What the session put in its agent's held folder (`clones.held`) travels as scratch files under this.
HELD = "held"
#: What one move takes of the scratch files: notes and scripts in use, not what has piled up. A machine is
#: replaced to start clean, so a file must be small and written lately, and all of them together are few.
MAX_SCRATCH_FILES = 200
MAX_SCRATCH_FILE_BYTES = 256 * 1024
MAX_SCRATCH_BYTES = 2 * 1024 * 1024
MAX_SCRATCH_AGE = 3 * 24 * 3600.0
#: A scratch folder with one of these in it is a cache or a database, whatever it is called (`pg`): made again,
#: never carried. Of a Python environment (`pyvenv.cfg`) only its own folders stay: a script beside them is work.
MADE_AGAIN = ("CACHEDIR.TAG", "PG_VERSION")
ENVIRONMENT = frozenset({"bin", "include", "lib", "lib64", "Scripts", "share"})
#: And the names packages are installed under.
PACKAGES = frozenset({"site-packages", "dist-packages"})
#: What somebody wrote, by its ending: it takes its place before data, which a download makes by the hundred.
WRITTEN = frozenset({".html", ".js", ".md", ".mjs", ".py", ".sh", ".sql", ".ts", ".tsx"})
#: How canopy names the folder of each helper agent in the session's scratch folder (canopy `helper_folder.py`).
HELPER_FOLDER = re.compile(r"helper-[0-9a-f]{6,}")
#: The seconds looking at them may take.
SCRATCH_SECONDS = 20.0
#: Why the rest stays: on purpose, so canopy-web does not tell the person about it (`handoff._BY_DESIGN`).
PILED_UP = "large or old scratch files stay behind"
#: Scratch files named one by one as left behind; the rest are counted.
MAX_LEFT_NAMED = 40

#: Reported on every heartbeat as `pack_check`: this code answers a `check` in `/handoffs`, which
#: asks whether a session could be packed whole now, while its run goes on. 2: on a cloud box, also
#: whether a closed session holds work that is nowhere else (`cloud_runner._check_closed`).
PACK_CHECK_VERSION = 2
#: How many recent commits `_find_record` compares a folder with, of main and of all branches.
RECORD_LOOK = 200

#: How long the agent's first command waits for the marker before giving up.
WAIT_SECONDS = 180


class SnapshotError(RuntimeError):
    """The work could not be packed (too big, not a git worktree, git failed)."""


def redact(text: str) -> str:
    """`text` without the login part of any URL in it: git's errors repeat a remote as it is
    written, and a cloud clone's can hold a token."""
    return re.sub(r"(\w+://)[^/\s'\"]*@", r"\1", text)


def _git(cwd: Path, *args: str, env: dict | None = None, timeout: float = 120,
         check: bool = True, text: bool = True, input=None):
    # Never take the index's lock only to refresh it: the session's own git may want it (`check`).
    env = {**(os.environ if env is None else env), "GIT_OPTIONAL_LOCKS": "0"}
    if until := getattr(_LIMIT, "until", None):
        timeout = min(timeout, max(0.1, until - time.monotonic()))
    # A file or branch name is bytes, not always UTF-8: kept as it is, and made readable only in what is
    # told to others (`_sayable`).
    how = {"encoding": "utf-8", "errors": "surrogateescape"} if text else {}
    proc = subprocess.run(["git", *args], cwd=str(cwd), capture_output=True,
                          timeout=timeout, env=env, input=input, **how, **no_window())
    if check and proc.returncode != 0:
        err = proc.stderr if text else proc.stderr.decode("utf-8", "replace")
        raise SnapshotError(f"git {args[0]} failed: {redact(' '.join(str(err).split()))[:300]}")
    return proc


def _sayable(doc):
    """`doc` for canopy-web, whose database takes no name that is not UTF-8: "?" for each such byte.
    The snapshot itself keeps the real name."""
    return json.loads(json.dumps(doc, ensure_ascii=False).encode("utf-8", "replace"))


def _why(exc: BaseException) -> str:
    """What to say of any exception: one that is not a told refusal is named by its kind too."""
    kind = "" if isinstance(exc, (SnapshotError, OSError, subprocess.SubprocessError)) else f"{type(exc).__name__}: "
    return redact(kind + str(exc))


def _in_use_elsewhere(worktree: Path, branch: str) -> bool:
    """Is `branch` checked out in another worktree of this clone? git 2.43 does not ask (newer refuses):
    `checkout -B` moves the branch under that checkout, whose files then look changed."""
    held = _git(worktree, "for-each-ref", "--format=%(worktreepath)", f"refs/heads/{branch}",
                check=False).stdout.strip()
    return bool(held) and os.path.isdir(held) and not os.path.samefile(held, worktree)


def _out(cwd: Path, *args: str, **kw) -> str:
    return _git(cwd, *args, **kw).stdout.strip()


def is_secret_name(path: str) -> bool:
    name = PurePosixPath(path).name.lower()
    return any(fnmatch.fnmatch(name, p) for p in SECRET_PATTERNS)


def status_entries(worktree: Path) -> list[str]:
    """`git status` as a sorted list of `XY path` entries, every untracked file
    listed on its own — the thing a restore must reproduce exactly."""
    raw = _git(worktree, "status", "--porcelain=v1", "-z", "--untracked-files=all").stdout
    entries, parts, i = [], raw.split("\0"), 0
    while i < len(parts):
        item = parts[i]
        i += 1
        if not item:
            continue
        if item[:1] in ("R", "C"):  # a rename carries its source as the next field
            item = f"{item} <- {parts[i] if i < len(parts) else ''}"
            i += 1
        entries.append(item)
    return sorted(entries)


def _diff_sha(worktree: Path, *how: str) -> str:
    raw = _git(worktree, "diff", "--binary", *how, "HEAD", text=False).stdout
    return hashlib.sha256(raw).hexdigest()


def _same_diff(worktree: Path, manifest: dict) -> bool:
    """Are `worktree`'s changes those of `manifest`? By whole file ids: git shortens them to what is unique
    in the clone at hand, so the same work read differently in a clone with less history. (A snapshot from
    older code has only the short form.)"""
    if want := manifest.get("diff_full_sha256"):
        return _diff_sha(worktree, "--full-index") == want
    return _diff_sha(worktree) == manifest.get("diff_sha256")


def normalize_remote(url: str) -> str:
    """github.com/org/repo for any spelling of it (https, ssh, with or without
    .git, with a token in it) — two checkouts of one repo compare equal."""
    u = (url or "").strip()
    if not u:
        return ""
    if "://" in u:
        u = re.split(r"[?#]", u.split("://", 1)[1], maxsplit=1)[0]
        host, slash, rest = u.partition("/")
        u = host.rsplit("@", 1)[-1] + slash + rest
    elif "@" in u and ":" in u:  # git@github.com:org/repo
        u = u.split("@", 1)[1].replace(":", "/", 1)
    u = u.rstrip("/")
    if u.endswith(".git"):
        u = u[:-4]
    return u.lower()


def _only_here(url: str) -> bool:
    """Is a remote's `url` missing, or a place on this machine (a path, `file://`)? Another machine
    cannot fetch from it. A `host:path` is a remote one, a Windows drive (`C:\\x`, `C:/x`) is not."""
    u = (url or "").strip()
    if not u or u.lower().startswith("file:"):
        return True
    if "://" in u:
        return False
    return bool(re.match(r"[A-Za-z]:[\\/]", u)) or not re.match(r"[^/\\]+:", u)


def _folder_origin(clone: Path, url: str) -> Path | None:
    """The folder on this machine `clone` was cloned from, None when it came from a real remote. Its
    origin may have been pointed at one since: git still notes where the clone came from."""
    if url and _only_here(url):
        said = url
    else:
        log = Path(os.path.join(clone, _out(clone, "rev-parse", "--git-path", "logs/refs/remotes/origin/HEAD", check=False)))
        try:
            first = log.read_text(errors="replace").split("\n", 1)[0] if log.is_file() else ""
        except OSError:
            first = ""
        said = first.partition("\tclone: from ")[2]
        if not said or not _only_here(said):
            return None
    return Path(os.path.join(clone, re.sub(r"^file://", "", said.strip(), flags=re.I)))


def _borrows_from(clone: Path) -> Path | None:
    """The folder whose objects `clone` uses (`git clone --shared`), which git notes apart from any remote."""
    note = Path(os.path.join(clone, _out(clone, "rev-parse", "--git-path", "objects/info/alternates", check=False)))
    try:
        said = Path(note.read_text(errors="replace").split("\n", 1)[0]) if note.is_file() else None
    except OSError:
        return None
    if said is None or said.name != "objects" or not said.is_absolute():
        return None
    return said.parent.parent if said.parent.name == ".git" else said.parent


def _came_from(clone: Path) -> tuple[str, str, Path | None]:
    """(the remote that counts as its origin, its url, the folder here it was made from)."""
    names = _out(clone, "remote").split()
    name = "origin" if "origin" in names or len(names) != 1 else names[0]
    url = _out(clone, "remote", "get-url", name, check=False)
    return name, url, _folder_origin(clone, url) or (None if url else _borrows_from(clone))


def _temp_roots() -> list[Path]:
    return [Path(os.path.realpath(p)) for p in {tempfile.gettempdir(), "/tmp"}]


def _test_copy(clone: Path) -> bool:
    """Is `clone` something to try things on: in the temporary folder, and with nowhere to push to, not even
    through the folder it was made from? Agents make dozens to test a fix, broken or huge ones on purpose,
    and each kept its machine. What it cannot tell is False."""
    try:
        if not any(Path(os.path.realpath(clone)).is_relative_to(r) for r in _temp_roots()):
            return False
        if any(not _only_here(_out(clone, "remote", "get-url", n, check=False)) for n in _out(clone, "remote").split()):
            return False
        folder = _came_from(clone)[2]
        return (folder is None or folder.is_dir()) and _only_here(_pushed(clone)[0])
    except (SnapshotError, OSError, subprocess.SubprocessError):
        return False


def _made_by_pytest(path: Path) -> bool:
    """Is `path` in a folder pytest gave a test, in the temporary folder? pytest empties those itself, and one run
    of a suite leaves dozens of repos in them, some with a remote. It numbers each folder (`test_x0`) and keeps a
    link beside it to the newest (`test_xcurrent`); without that link, False."""
    path = Path(os.path.realpath(path))
    for root in _temp_roots():
        for p in (path, *path.parents) if path.is_relative_to(root) else ():
            if p == root:
                break
            stem = p.name.rstrip("0123456789")
            newest = p.with_name(f"{stem}current")
            if stem != p.name and newest.is_symlink() and re.fullmatch(
                    re.escape(stem) + r"\d+", os.path.basename(os.readlink(newest))):
                return True
    return False


def _pushed(clone: Path, depth: int = 3) -> tuple[str, list[str], str]:
    """(origin as another machine can reach it, what of `clone` is on it, its default branch), the last
    two as `git rev-list` names them. In a clone of a folder here, `origin/x` is that folder's own
    branch, pushed or not: what counts there is what the folder itself got from the real remote. So too
    with its remote taken away, when it still borrows that folder's objects: its whole history cannot
    travel where the folder was cloned without the files of old commits (`--filter=blob:none`)."""
    name, url, folder = _came_from(clone)
    if folder is None and not url:
        return "", [], ""       # it may still list a remote's branches, but nobody can fetch them
    if folder is None:
        return url, ["--remotes" if name == "origin" else f"--remotes={name}"], _default_branch_ref(clone)
    real = "" if _only_here(url) else url
    known: set[str] = set()
    if real:   # fetched or pushed since it was pointed there: only those refs have a log of their own
        for ref in _out(clone, "for-each-ref", "--format=%(refname)", "refs/remotes/origin").splitlines():
            if ref != "refs/remotes/origin/HEAD" and os.path.isfile(
                    os.path.join(clone, _out(clone, "rev-parse", "--git-path", f"logs/{ref}"))):
                known.add(_out(clone, "rev-parse", ref))
    base = ""
    if depth and folder.is_dir():
        there, _, main = _pushed(folder, depth - 1)
        if there and not _only_here(there) and (not real or normalize_remote(real) == normalize_remote(there)):
            real = real or there
            # The folder's main may be newer than this clone: where the two meet is in both.
            for rev in ("refs/remotes/origin/HEAD", "HEAD") if main else ():
                sha = _out(clone, "rev-parse", "-q", "--verify", rev, check=False)
                met = sha and _out(folder, "merge-base", sha, main, check=False)
                if met and _has_commit(clone, met):
                    known.add(met)
                    base = met
            # Its own HEAD may be a commit the folder never saw: then the folder's main, where the clone has it.
            at = main and not base and _out(folder, "rev-parse", main)
            if at and _has_commit(clone, at):
                known.add(at)
                base = at
    if not base and (main := _default_branch_ref(clone)) and _out(clone, "rev-parse", main) in known:
        base = main
    return real, sorted(known), base


def _default_branch_ref(worktree: Path) -> str:
    """origin's default branch as this clone knows it (`origin/HEAD`, else main or
    master), "" when it has none. The one remote ref a merge never deletes."""
    ref = _out(worktree, "symbolic-ref", "-q", "refs/remotes/origin/HEAD", check=False)
    for cand in (ref, "refs/remotes/origin/main", "refs/remotes/origin/master"):
        if cand and _git(worktree, "rev-parse", "-q", "--verify", f"{cand}^{{commit}}",
                         check=False).returncode == 0:
            return cand
    return ""


def capture(worktree: Path, *, transcript: Path | None = None, session_log: Path | None = None,
            max_bytes: int = MAX_ARCHIVE_BYTES, session_id: str = "", prove: bool = False) -> tuple[bytes, dict]:
    """Pack `worktree`'s work, and that of the clones the session made. Returns (archive
    bytes, manifest).

    `transcript` is the conversation to carry, when it is wanted. `session_log` is the same
    file, given always: only read, to find the clones (`clones.find`), as is `session_id`.
    `prove`: no target unpacks this one soon, so unpack it here first and say in the manifest
    returned (`proof`) whether it gave the same work back (`proof_of`)."""
    archive, manifest = _capture_all(worktree, transcript, session_log, max_bytes, session_id)
    if prove:
        manifest = {**manifest, "proof": proof_of(Path(worktree), archive)}
    return archive, _sayable(manifest)


def _capture_all(worktree: Path, transcript: Path | None, session_log: Path | None, max_bytes: int,
                 session_id: str) -> tuple[bytes, dict]:
    log = session_log or transcript
    try:
        found, trouble = clones.find(worktree, log, session_id), ""
    except Exception as exc:  # noqa: BLE001 — the session's own work still travels, and this is said
        found, trouble = [], f"could not look for the clones this session made ({redact(str(exc))[:200]})"
    archive, manifest = _capture_one(worktree, transcript=transcript, max_bytes=max_bytes)
    carried, left, clean = _capture_clones(found, max_bytes, _scratch_roots(worktree))
    if trouble:
        left.append({"path": str(worktree), "repo": "", "why": trouble})
    if carried or left or clean:
        archive, manifest = _with_clones(archive, carried, left, clean, max_bytes)
    held, held_left = _held(log, manifest)
    try:
        scratch, scratch_left = scratch_files(worktree)
        return _with_scratch(archive, manifest, {**scratch, **held}, scratch_left, max_bytes, held, held_left)
    except (OSError, tarfile.TarError) as exc:   # working files never cost the work itself
        if held or held_left:   # but what was put aside to be kept is not a working file
            manifest["clones_left"] = [*(manifest.get("clones_left") or []), {
                "path": "~/" + HELD, "repo": "", "why": f"could not be packed ({redact(str(exc))[:200]})"}]
        manifest["scratch"] = {"files": {}, "left_count": 1, "left": [
            {"path": "all of it", "why": f"could not be packed ({redact(str(exc))[:200]})"}]}
        return archive, manifest


def _held(log: Path | None, manifest: dict) -> tuple[dict[str, Path], list[dict]]:
    """The files the session put in its agent's held folder, as scratch files under `HELD/<agent>/`, and
    what of them cannot travel with why. Names them, and what others put there, in `manifest`."""
    try:
        mine, others = clones.held(log)
    except Exception as exc:  # noqa: BLE001 — said, so that the machine is not let go on it
        return {}, [{"path": "~/" + HELD, "repo": "", "why": f"could not be looked at ({redact(str(exc))[:200]})"}]
    if not (mine or others):
        return {}, []
    manifest["held"], manifest["held_others"] = ([_held_name(p) for p in some] for some in (mine, others))
    files, left = {}, []
    for item in mine:
        def unread(exc, item=item) -> None:
            left.append({"path": str(item), "repo": "", "why": f"could not be read ({type(exc).__name__})"})

        found = ([Path(at) / n for at, _, names in os.walk(item, onerror=unread) for n in names]
                 if item.is_dir() else [item])
        for p in found:
            rel = f"{HELD}/{_held_name(item)}" + ("" if p == item else f"/{p.relative_to(item).as_posix()}")
            try:
                if p.is_symlink() or not p.is_file():
                    continue
                size = p.stat().st_size
            except OSError:
                left.append({"path": str(p), "repo": "", "why": "could not be read"})
                continue
            if is_secret_name(p.name):
                left.append({"path": str(p), "repo": "", "why": "its name says it holds a secret"})
            elif size > MAX_ARCHIVE_BYTES:
                left.append({"path": str(p), "repo": "", "why": f"over {MAX_ARCHIVE_BYTES // (1024 * 1024)} MB"})
            else:
                files[rel] = p
    return files, left


def _held_name(item: Path) -> str:
    """`ada/ticket-1` for `~/.ada/held/ticket-1`."""
    return f"{item.parent.parent.name.lstrip('.')}/{item.name}"


def own_work(manifest: dict) -> bool:
    """Does the snapshot hold, or name as left behind, anything that is not on a remote? (canopy-web's
    `handoff.own_work`.)"""
    return any(manifest.get(k) for k in ("local_commits", "staged_files", "unstaged_files", "untracked_files",
                                         "files", "skipped", "clones", "clones_left", "held"))


def check(folder: Path, session_log: Path | None, session_id: str = "") -> str:
    """Why the session of `folder` could not be packed whole now, "" when it could. Its run may
    be writing meanwhile, so a pack that broke on a file that changed is tried again."""
    for left in (2, 1, 0):
        try:
            _, manifest = capture(folder, session_log=session_log, session_id=session_id)
        except SnapshotError as exc:
            return redact(str(exc))
        except (OSError, subprocess.SubprocessError) as exc:
            if not left:
                return f"its files could not be read ({redact(str(exc))[:200]})"
        else:
            return why_not_whole(manifest)
    return ""


def why_not_whole(manifest: dict) -> str:
    """What a snapshot leaves behind that is nowhere else, without naming it: "" for nothing."""
    left = manifest.get("clones_left") or []
    return f"{len(left)} git clone(s) it made hold work that cannot be carried: {left[0]['why']}" if left else ""


def scratch_files(folder: Path) -> tuple[dict[str, Path], list[dict]]:
    """The loose files of the session's scratch folders that a move takes, as {`<Claude session>/<path>`:
    file}, and what stays with why. Small ones written lately: scripts and notes before data, the session's own before its helpers',
    what it works on now before what an earlier move brought, and the newest first. A clone in there travels as
    a clone, but one with no commit yet has nothing to pack it against: its files are loose ones. Of a file in both places, the one written last."""
    folder = Path(folder)
    seen: dict[str, tuple[bool, float, int, Path]] = {}     # brought by an earlier move, age, size, where
    left: list[dict] = []
    now, until = time.time(), time.monotonic() + SCRATCH_SECONDS
    roots = [(p.name, p) for p in sorted((folder / SCRATCH_DIR).glob("*")) if p.is_dir() and not p.is_symlink()]
    for brought, sid, root in (*((False, *x) for x in clones.scratchpads(folder)), *((True, *x) for x in roots)):
        def unread(exc, sid=sid) -> None:
            left.append({"path": sid, "why": f"could not be read ({type(exc).__name__})"})

        for at, dirs, names in os.walk(root, onerror=unread):
            if time.monotonic() > until:
                left.append({"path": sid, "why": "there was more than one move can look at"})
                break
            here = Path(at)
            rel_dir = PurePosixPath(sid) / here.relative_to(root).as_posix()
            keep = []
            for d in sorted(dirs):
                p = here / d
                if p.is_symlink() or d == ".git" or (clones.is_checkout(p) and _has_a_commit(p)):
                    continue
                if _made_again(p):
                    left.append({"path": f"{rel_dir / d}/", "why": "dependencies, caches or build output"})
                else:
                    keep.append(d)
            dirs[:] = keep
            for name in sorted(names):
                p, rel = here / name, str(rel_dir / name)
                try:
                    if p.is_symlink() or not p.is_file():
                        continue
                    st = p.stat()
                except OSError:
                    continue   # gone since it was listed
                if is_secret_name(name):
                    left.append({"path": rel, "why": "its name says it holds a secret"})
                elif rel not in seen or now - st.st_mtime < seen[rel][1]:
                    seen[rel] = (brought, now - st.st_mtime, st.st_size, p)
    found: dict[str, Path] = {}
    piled, room = [], MAX_SCRATCH_BYTES
    for rel, (_, age, size, p) in sorted(seen.items(), key=lambda x: _turn(x[0], *x[1][:2])):
        if (size > min(room, MAX_SCRATCH_FILE_BYTES) or age > MAX_SCRATCH_AGE or len(found) >= MAX_SCRATCH_FILES):
            piled.append((size, rel))
        else:
            found[rel], room = p, room - size
    if piled:
        # One line for them all: nobody has to read a list of what was left on purpose.
        names = ", ".join(rel for _, rel in sorted(piled, reverse=True)[:5])
        more = f" and {len(piled) - 5} more" if len(piled) > 5 else ""
        left.append({"path": f"{names}{more}, {sum(n for n, _ in piled) / 1048576:.1f} MB", "why": PILED_UP})
    return found, left


def _made_again(p: Path) -> bool:
    """Whether a scratch folder holds only what is made again: packages, an environment, a cache, a database."""
    def has(where: Path, name: str) -> bool:
        try:
            return (where / name).is_file()
        except OSError:
            return False    # not ours to look into: `os.walk` says so

    if p.name in FOLDER_SKIP_DIRS or p.name in PACKAGES:
        return True
    if has(p.parent, "pyvenv.cfg"):
        return p.name in ENVIRONMENT
    return not has(p, "pyvenv.cfg") and any(has(p, m) for m in MADE_AGAIN)


def _turn(rel: str, brought: bool, age: float) -> tuple:
    """When a scratch file takes its place, lowest first."""
    path = PurePosixPath(rel)
    helpers = len(path.parts) > 2 and bool(HELPER_FOLDER.fullmatch(path.parts[1]))
    return path.suffix not in WRITTEN, helpers, brought, age, rel


def _has_a_commit(checkout: Path) -> bool:
    return _git(checkout, "rev-parse", "-q", "--verify", "HEAD", check=False).returncode == 0


def _with_scratch(archive: bytes, manifest: dict, found: dict[str, Path], left: list[dict],
                  max_bytes: int, held=(), held_left=()) -> tuple[bytes, dict]:
    """`archive` with the scratch files that still fit in it: the session's current ones before what
    an earlier move brought, the smallest first. Those in `held` go before them all, and one that does
    not travel is work left behind, not a working file."""
    def leave_held(rows) -> None:
        if rows:
            manifest["clones_left"] = [*(manifest.get("clones_left") or []), *rows]

    leave_held(held_left)
    if not (found or left):
        return archive, {**manifest, "scratch": {"files": {}, "left": [], "left_count": 0}}   # it was looked at
    left, files = list(left), {}
    buf = io.BytesIO()
    room = max_bytes - len(archive) - 64 * 1024     # what is left for them, and their names
    sized = []
    for rel, p in found.items():
        with contextlib.suppress(OSError):          # gone since: it was a working file
            sized.append((SCRATCH_DIR in p.parts, p.stat().st_size, rel, p))
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for *_, rel, p in sorted(sized, key=lambda x: (x[2] not in held, x)):
            try:
                data, st = p.read_bytes(), p.stat()
            except OSError:
                continue
            # Counted as it will be packed, and its names here and in the manifest.
            cost = len(zlib.compress(data, 6)) + 2 * len(rel) + 200
            if cost > room:
                left.append({"path": rel, "why": f"no room for its {len(data) / 1048576:.1f} MB under the "
                                                 f"{max_bytes / 1048576:.1f} MB cap"})
                continue
            room -= cost
            info = tarfile.TarInfo(rel)
            info.size, info.mode, info.mtime = len(data), st.st_mode & 0o777, int(st.st_mtime)
            tar.addfile(info, io.BytesIO(data))
            files[rel] = {"sha256": hashlib.sha256(data).hexdigest(), "size": len(data)}
    manifest["scratch"] = {"files": files, "left": left[:MAX_LEFT_NAMED], "left_count": len(left)}
    leave_held([{"path": str(found[rel]), "repo": "", "why": "there was no room for it"} for rel in held
                if rel not in files])
    out = _repack(archive, set(_members(archive)) - {"manifest.json"}, manifest,
                  [("scratch.tar.gz", buf.getvalue())] if files else [])
    if len(out) > max_bytes:
        # Hardly any room was left at all. The one canopy-web is sent still names them.
        left += [{"path": rel, "why": f"no room under the {max_bytes / 1048576:.1f} MB cap"} for rel in files]
        leave_held([{"path": str(found[rel]), "repo": "", "why": "there was no room for it"} for rel in held if rel in files])
        return archive, {**manifest, "scratch": {"files": {}, "left": left[:MAX_LEFT_NAMED], "left_count": len(left)}}
    manifest["bytes"], manifest["sha256"] = len(out), hashlib.sha256(out).hexdigest()
    return out, manifest


def _repack(archive: bytes, keep, manifest: dict, more: list[tuple[str, bytes]]) -> bytes:
    """`archive` with only the members in `keep`, this manifest, and `more`."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as src, \
            tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for info in src.getmembers():   # keeps each file's own mode
            if info.name in keep:
                tar.addfile(info, src.extractfile(info))
        for name, data in (("manifest.json", json.dumps(manifest, indent=1).encode()), *more):
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o644
            tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


#: Runs one function of this module from the source in its argument (`command`).
_BOOT = """
import base64, json, sys, types, zlib
job = json.loads(zlib.decompress(base64.b64decode(sys.argv[1])))
pkg = sys.modules["canopy_runner"] = types.ModuleType("canopy_runner")
pkg.__path__ = []
for name, text in job["code"]:
    mod = types.ModuleType("canopy_runner." + name)
    mod.__package__ = "canopy_runner"
    sys.modules[mod.__name__] = mod
    setattr(pkg, name, mod)
    exec(compile(text, name + ".py", "exec"), mod.__dict__)
getattr(pkg.handoff, job["do"])(*job["args"])
"""


def command(do: str, args: list) -> list[str]:
    """What runs `do(*args)` of this module as another user of this machine, who sees no runner's home
    and so not the clone this code is in: the code goes along."""
    here = Path(__file__).parent
    job = {"code": [(n, (here / f"{n}.py").read_text()) for n in ("platform_jobs", "clones", "handoff")],
           "do": do, "args": args}
    return ["/usr/bin/python3", "-c", _BOOT, base64.b64encode(zlib.compress(json.dumps(job).encode())).decode()]


#: The longest a proof may take, all its git commands together.
PROVE_SECONDS = 120.0


def proof_of(worktree: Path, archive: bytes) -> dict:
    """Unpack `archive` in an empty folder of this machine, as another machine would, and compare:
    {"ok", "why"}. That folder gets nothing from here but the commits the snapshot builds on, and only
    those this machine knows to be on the remote: a commit that is neither there nor in the snapshot
    fails here, while the work still exists, and not on the day someone opens the chat. The remote is
    not asked. What cannot be tried is not proven. Never raises."""
    _LIMIT.until = until = time.monotonic() + PROVE_SECONDS
    wrong = []
    try:
        members = _members(archive)
        manifest = json.loads(members["manifest.json"])
        rows = manifest.get("clones") or []
        pieces = [(Path(manifest.get("cwd") or worktree), archive, "its own folder", False),
                  *((Path(r["path"]), members[r["member"]], f"the clone {r['path']}", True) for r in rows)]
        for source, data, what, clone in pieces:
            if time.monotonic() > until:
                raise SnapshotError("trying it out took too long")
            with tempfile.TemporaryDirectory(prefix="canopy-proof-") as tmp:
                to = Path(tmp) / "work"
                _give_bases(to, source, data, clone)
                report = _restore_one(to, data, env={**os.environ, "GIT_ALLOW_PROTOCOL": "none"})
                if not clone and report["restored"]:
                    _restore_scratch(to, archive, report)
                if not report["ok"]:
                    said = report.get("error") or ", ".join(str(m.get("what")) for m in report["mismatch"])
                    wrong.append(f"{what}: {said or 'it did not say what'}")
    except Exception as exc:  # noqa: BLE001 — whatever went wrong, it is not proven
        wrong.append(redact(str(exc))[:300] or type(exc).__name__)
    finally:
        _LIMIT.until = None
    return {"ok": not wrong, "why": "; ".join(wrong)[:400]}


def _give_bases(to: Path, source: Path, archive: bytes, clone: bool) -> None:
    """Make `to` a checkout holding just the commits that `archive` needs the remote to have, from
    `source`. Raises SnapshotError when one is not on the remote as far as `source` knows."""
    members = _members(archive)
    m = json.loads(members["manifest.json"])
    if m.get("kind") == "folder" or not m.get("repo"):
        return      # nothing comes from a remote: `_adopt` makes the folder
    bundles = [members[n] for n in ("local.bundle", "branches.bundle") if members.get(n)]
    needed = {sha for b in bundles for sha in _bases(b)}
    if not members.get("local.bundle"):
        needed.add(m["head"])
    pushed = _pushed(source)[1] if clone else ["--remotes"]
    to.mkdir(parents=True)
    _git(to, "init", "-q")
    _git(to, "remote", "add", "origin", f"https://{m['repo']}.git")
    for n, sha in enumerate(sorted(needed)):
        if int(_out(source, "rev-list", "--count", sha, "--not", *pushed) or 0):
            raise SnapshotError(f"commit {sha[:12]} is neither on the remote nor in the snapshot")
        _git(to, "fetch", "--quiet", "--depth", "1", "--no-tags", str(source), f"{sha}:refs/remotes/origin/base-{n}")


def _bases(bundle: bytes) -> list[str]:
    """The commits `bundle` builds on and does not hold."""
    return [line[1:].split(b" ", 1)[0].decode("ascii", "replace")
            for line in bundle.split(b"\n\n", 1)[0].splitlines() if line.startswith(b"-")]


def pack_into(out: str, folder: str, session_log: str, with_transcript: bool, session_id: str = "",
              prove: bool = False) -> None:
    """`capture` for a caller that is another user: the archive and its manifest, or why there is
    none, as files in `out`."""
    log = Path(session_log) if session_log else None
    try:
        archive, manifest = capture(Path(folder), transcript=log if with_transcript else None, session_log=log,
                                    session_id=session_id, prove=prove)
    except Exception as exc:  # noqa: BLE001 — without an answer, nobody can tell what stopped it
        answer = {"error": _sayable(_why(exc))[:1000]}
    else:
        (Path(out) / "pack.tar.gz").write_bytes(archive)
        answer = {"manifest": manifest}
    (Path(out) / "pack.json").write_text(json.dumps(answer))


def nothing_to_lose(folder: Path, session_log: Path | None, session_id: str = "") -> bool:
    """For a folder that is gone, or a plain one with nothing in it: no clone of the session
    holds work, and its scratch folder has no file."""
    return not clones_with_work(folder, session_log, session_id) and not scratch_files(folder)[0]


def clones_with_work(folder: Path, session_log: Path | None, session_id: str = "") -> list[str]:
    """The paths of the session's clones that hold work on no remote. For a box with no
    folder of the session left to pack: there may still be something to lose."""
    carried, left, _ = _capture_clones(clones.find(folder, session_log, session_id), MAX_ARCHIVE_BYTES,
                                       _scratch_roots(folder))
    return ([row["path"] for _, row in carried] + [row["path"] for row in left if not row["test"]]
            + [str(p) for p in clones.held(session_log)[0]])


def _scratch_roots(folder: Path) -> list[Path]:
    return [Path(os.path.realpath(p)) for _, p in clones.scratchpads(folder)]


def _capture_clones(found: list[Path], max_bytes: int, scratch=()
                    ) -> tuple[list[tuple[bytes, dict]], list[dict], list[dict]]:
    """(carried as (archive, its manifest row), left behind with why, clean) of `found`. One
    under `scratch` with no commit yet is left to `scratch_files`."""
    carried, left, clean = [], [], []
    made = {p for p in found if _made_by_pytest(p)}     # never packed, and never in the way of real work
    found = [p for p in found if p not in made]
    until = time.monotonic() + CLONES_SECONDS
    for n, path in enumerate(found):
        row = {"path": str(path), "repo": ""}
        if n >= MAX_CLONES or time.monotonic() > until:
            # Not packed, but one that was only read has nothing to lose: look, for a little longer.
            if time.monotonic() < until + CLEAN_SECONDS and _nothing_of_its_own(path):
                clean.append({**row, "branch": "", "skipped": []})
                continue
            left.append({**row, "why": "there were too many clones to pack in the time a move has"})
            continue
        try:
            url, pushed, _ = _pushed(path)
            row["repo"] = normalize_remote(url)
            if not _has_a_commit(path):
                if status_entries(path) and not any(path.is_relative_to(r) for r in scratch):
                    left.append({**row, "why": "it has no commit yet, so there is nothing to pack it against"})
                continue
            archive, m = _capture_one(path, clone=True,
                                      max_bytes=max_bytes if url and pushed else min(max_bytes, MAX_WHOLE_BYTES))
            row.update({k: m[k] for k in ("repo", "branch", "head", "local_commits", "staged_files",
                                          "unstaged_files", "untracked_files", "skipped", "branches")})
            stashes = len(_out(path, "stash", "list", check=False).splitlines())
        except Exception as exc:  # noqa: BLE001 — one clone never costs the rest, and it is said
            left.append({**row, "why": _why(exc)[:300]})
            continue
        # The stash is the clone's, shared by its worktrees: said once, by the clone.
        if stashes and (path / ".git").is_dir():
            left.append({"path": str(path), "repo": row["repo"],
                         "why": f"its {stashes} stash(es) are not carried"})
        if any(row[k] for k in ("local_commits", "staged_files", "unstaged_files", "untracked_files",
                                "branches")):
            carried.append((archive, row))
        elif not stashes:
            clean.append({k: row[k] for k in ("path", "repo", "branch", "skipped")})
    for row in left:
        row["test"] = _test_copy(Path(row["path"]))
    left += [{"path": str(p), "repo": "", "test": True, "why": "a run of pytest made it"} for p in sorted(made)]
    return carried, left, clean


def _nothing_of_its_own(clone: Path) -> bool:
    """Whether a clone plainly holds nothing that is not on its remote: every commit pushed, no change,
    no untracked file, no stash. Cheap; anything it cannot tell is False."""
    try:
        return not (_out(clone, "status", "--porcelain", timeout=5)
                    or int(_out(clone, "rev-list", "--count", "HEAD", "--branches", "--not", *_pushed(clone)[1], timeout=5))
                    or _out(clone, "stash", "list", timeout=5))
    except (SnapshotError, OSError, ValueError, subprocess.SubprocessError):
        return False


def _with_clones(archive: bytes, carried, left, clean, max_bytes: int) -> tuple[bytes, dict]:
    """`archive` with the clones in it. Over the cap, the transcript goes first (as for the
    session's own work), then the biggest clone, named as left behind."""
    members = _members(archive)
    manifest = json.loads(members.pop("manifest.json"))
    carried, left = list(carried), list(left)
    while True:
        taken, rows, packed = set(), [], []
        for n, (data, row) in enumerate(carried):
            base = re.sub(r"[^A-Za-z0-9._-]", "-", clones.name_of(row["path"])).lstrip(".") or "clone"
            name = next(x for x in (base, *(f"{base}-{i}" for i in range(2, len(carried) + 2))) if x not in taken)
            taken.add(name)
            rows.append({**row, "name": name, "member": f"clones/{n}.tar.gz"})
            packed.append((f"clones/{n}.tar.gz", data))
        manifest.update(clones=rows, clones_clean=clean, clones_left=[x for x in left if not x.get("test")],
                        clones_tests=[x for x in left if x.get("test")])
        out = _repack(archive, members, manifest, packed)
        if len(out) <= max_bytes:
            break
        if members.pop("transcript.jsonl", None) is not None:
            manifest["transcript"] = None
            manifest["transcript_dropped"] = "the transcript did not fit under the size cap"
        elif carried:
            big = max(carried, key=lambda c: len(c[0]))
            carried.remove(big)
            left.append({"path": big[1]["path"], "repo": big[1]["repo"], "test": _test_copy(Path(big[1]["path"])),
                         "why": f"its work is {len(big[0]) / 1048576:.1f} MB packed and does not fit under the "
                                f"{max_bytes / 1048576:.1f} MB cap"})
        else:
            raise SnapshotError(f"the work is {len(out) / 1048576:.1f} MB packed, "
                                f"over the {max_bytes / 1048576:.1f} MB cap")
    manifest["bytes"], manifest["sha256"] = len(out), hashlib.sha256(out).hexdigest()
    return out, manifest


def _unpushed_branches(clone: Path, current: str, pushed: list[str]) -> list[str]:
    """The clone's other local branches with commits on no remote (`pushed`: what is on one). None for an added
    worktree: its clone's branches may be another session's."""
    if not (clone / ".git").is_dir():
        return []
    names = _out(clone, "for-each-ref", "--format=%(refname:short)", "refs/heads").splitlines()
    return [b for b in names if b != current
            and int(_out(clone, "rev-list", "--count", f"refs/heads/{b}", "--not", *pushed) or 0)
            and not _landed(clone, f"refs/heads/{b}")]


def _landed(clone: Path, rev: str) -> bool:
    """Is everything `rev` changed already in the default branch, in one commit? That is a pull request
    merged by squash, its branch then deleted: its own commits are on no remote, and its work is done. Only
    as far as this clone has fetched. Anything it cannot tell is False, and the branch travels."""
    try:
        main = _default_branch_ref(clone)
        base = main and not _is_shallow(clone) and _out(clone, "merge-base", rev, main, check=False)
        if not base:
            return False
        rows = [r.split("\t", 2) for r in _out(clone, "diff", "--numstat", "--no-renames", "-z", base, rev).split("\0") if r]
        if not rows or any(added == "-" for added, *_ in rows):     # a patch id does not tell two binaries apart
            return False

        def ids(patch: str) -> set[str]:
            out = _git(clone, "patch-id", "--verbatim", input=patch, timeout=20).stdout
            return {line.split(" ", 1)[0] for line in out.splitlines()}

        how = ("--no-renames", "--no-color", "--no-ext-diff")
        mine = ids(_git(clone, "diff", *how, base, rev, timeout=20).stdout)
        merged = _git(clone, "log", "-p", "-n", "200", "--no-merges", *how, f"{base}..{main}", "--",
                      *(f":(literal,top){path}" for *_, path in rows), timeout=20).stdout
        return bool(mine) and mine <= ids(merged)
    except (SnapshotError, OSError, ValueError, subprocess.SubprocessError):
        return False


def _record(worktree: Path) -> Path | None:
    """Where the clone that `worktree` hangs off keeps its record of it; None for what is no worktree."""
    try:
        record = Path((worktree / ".git").read_text().partition("gitdir:")[2].strip())
    except (OSError, UnicodeDecodeError):
        return None
    return record if record.is_absolute() and record.parent.name == "worktrees" else None


def _nearest(worktree: Path, clone: Path, main: str) -> str:
    """The recent commit of `clone` that the files of `worktree` differ least from, "" for none. What
    it has to write goes to a folder of its own, not to the clone."""
    # The default branch first: of two that differ as little, the pushed one is right.
    recent = [*(_out(clone, "rev-list", f"--max-count={RECORD_LOOK}", main).split() if main else []),
              *_out(clone, "rev-list", f"--max-count={RECORD_LOOK}", "--branches", "--remotes").split()]
    best, least = "", None
    with tempfile.TemporaryDirectory(prefix="canopy-record-") as tmp:
        (Path(tmp) / "objects").mkdir()
        env = {**os.environ, "GIT_DIR": str(clone), "GIT_WORK_TREE": str(worktree),
               "GIT_INDEX_FILE": str(Path(tmp) / "index"), "GIT_OBJECT_DIRECTORY": str(Path(tmp) / "objects"),
               "GIT_ALTERNATE_OBJECT_DIRECTORIES": str(clone / "objects")}
        _git(worktree, "add", "--all", env=env)
        tree = _out(worktree, "write-tree", env=env)
        for sha in dict.fromkeys(recent):
            differs = len(_out(worktree, "diff-tree", "-r", "--name-only", sha, tree, env=env).splitlines())
            if least is None or differs < least:
                best, least = sha, differs
            if not differs:
                break
    return best


def _find_record(worktree: Path) -> None:
    """Make `worktree` a worktree of its clone again when git's record of it was pruned, its files as
    they are. The commit it was on went with the record: the recent one its files differ least from is
    taken, so a folder nobody changed shows no change, and what was changed is packed as a change.
    Staged files come back unstaged. A record that is there, or whose clone is gone, is left alone."""
    record = _record(worktree)
    if not record or record.exists() or not record.parent.parent.is_dir():
        return
    clone = record.parent.parent
    main = _out(clone, "rev-parse", "--verify", "--quiet", "refs/remotes/origin/HEAD", check=False) or _out(
        clone, "rev-parse", "--verify", "--quiet", "refs/remotes/origin/main", check=False)
    try:
        best = _nearest(worktree, clone, main) or main
    except (SnapshotError, subprocess.TimeoutExpired):
        best = main     # what differs from it shows as changed, and is packed
    if not best:
        return
    spare = worktree / f".canopy-{os.getpid()}"
    _git(clone, "worktree", "add", "--quiet", "--no-checkout", "--detach", str(spare), best)
    made = Path(_out(spare, "rev-parse", "--absolute-git-dir"))
    os.replace(spare / ".git", worktree / ".git")
    spare.rmdir()
    (made / "gitdir").write_text(f"{worktree / '.git'}\n")
    _git(worktree, "reset", "--quiet")


def _capture_one(worktree: Path, *, transcript: Path | None = None,
                 max_bytes: int = MAX_ARCHIVE_BYTES, clone: bool = False) -> tuple[bytes, dict]:
    """Pack ONE checkout's (or plain folder's) work. `clone`: a clone the session made, whose
    other unpushed branches travel too, and which waits for no fetch.

    The manifest is what canopy-web shows and tells the target agent: what was
    carried, and what was deliberately left behind (`skipped`). Raises
    SnapshotError when there is no git worktree or the work is over the cap even
    without the transcript."""
    worktree = Path(worktree)
    if not worktree.is_dir():
        raise SnapshotError(f"no worktree at {worktree}")
    if not (worktree / ".git").exists():
        # Not a checkout (a folder inside some other repo is not one either: packing
        # that repo would carry someone else's tree): its files are the work.
        return capture_folder(worktree, transcript=transcript, max_bytes=max_bytes)
    try:
        _find_record(worktree)
        top = _out(worktree, "rev-parse", "--show-toplevel")
    except (SnapshotError, OSError) as exc:
        if not clone and _record(worktree) and not _record(worktree).exists():
            try:
                return capture_folder(worktree, transcript=transcript, max_bytes=max_bytes)   # its clone is gone too
            except SnapshotError as more:
                raise SnapshotError(f"{more}; git's record of it is gone and could not be made again ({exc})") from more
        raise SnapshotError(f"{worktree} is not a git worktree ({exc})") from exc
    worktree = Path(top)
    head = _out(worktree, "rev-parse", "HEAD")
    branch = _out(worktree, "symbolic-ref", "-q", "--short", "HEAD", check=False)
    # A clone whose origin is only on this machine (a test repo beside its bare "origin") has no `remote`:
    # the target can fetch nothing, so its whole history travels and it is restored as a repo with no origin.
    remote, pushed, base = _pushed(worktree) if clone else (
        _out(worktree, "remote", "get-url", "origin", check=False), ["--remotes"], _default_branch_ref(worktree))
    upstream = _out(worktree, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}",
                    check=False) if branch else ""
    local = int(_out(worktree, "rev-list", "--count", "HEAD", "--not", *pushed) or 0)
    # What the bundle carries: every commit not on origin's DEFAULT branch, not just
    # the ones on no remote-tracking ref. A branch pushed, merged by squash and then
    # deleted on origin leaves a stale `origin/<branch>` here: its commits look
    # pushed, are on origin no more, and the target could not get them.
    carried = int(_out(worktree, "rev-list", "--count", "HEAD", "--not", base) or 0) if base else local
    if carried and not clone and _is_shallow(worktree) and _whole_history(worktree, None, tries=1, timeout=60):
        # In a shallow clone main's history is cut, so commits that ARE on it count as
        # local work, all the way back to the first one: a clean checkout packed the
        # repo's whole history and went over the cap.
        local = int(_out(worktree, "rev-list", "--count", "HEAD", "--not", "--remotes") or 0)
        carried = int(_out(worktree, "rev-list", "--count", "HEAD", "--not", base) or 0) if base else local

    if carried and clone and not remote and _is_shallow(worktree):
        raise SnapshotError("its history is cut short, and it has no remote to get the rest from")

    staged = _git(worktree, "diff", "--cached", "--binary", text=False).stdout
    unstaged = _git(worktree, "diff", "--binary", text=False).stdout
    staged_files = [p for p in _out(worktree, "diff", "--cached", "--name-only", "-z").split("\0") if p]
    unstaged_files = [p for p in _out(worktree, "diff", "--name-only", "-z").split("\0") if p]

    untracked, skipped = [], []
    for rel in _out(worktree, "ls-files", "--others", "--exclude-standard", "-z").split("\0"):
        if not rel:
            continue
        path = worktree / rel
        if is_secret_name(rel):
            skipped.append({"path": rel, "why": "its name says it holds a secret"})
        elif rel.endswith("/") and clones.is_checkout(path):
            skipped.append({"path": rel, "why": "a git clone of its own: it travels as one of the session's clones"})
        elif path.is_symlink() or not path.is_file():
            skipped.append({"path": rel, "why": "not a regular file"})
        elif path.stat().st_size > MAX_FILE_BYTES:
            skipped.append({"path": rel, "why": f"over {MAX_FILE_BYTES // (1024 * 1024)} MB"})
        else:
            untracked.append(rel)

    manifest = {
        "format": FORMAT,
        # Normalized, never the raw URL: a cloud clone's remote can carry a token.
        "repo": normalize_remote(remote),
        "branch": branch,
        "head": head,
        "upstream": upstream,
        # Counted as this session's work only while it is not in main yet (`_landed`).
        "local_commits": 0 if local and _landed(worktree, "HEAD") else local,
        "carried_commits": carried,
        "staged_files": staged_files,
        "unstaged_files": unstaged_files,
        "untracked_files": untracked,
        "skipped": skipped,
        "status": [e for e in status_entries(worktree)
                   if not (e.startswith("?? ") and e[3:] in {s["path"] for s in skipped})],
        "diff_sha256": _diff_sha(worktree),     # what older code compares
        "diff_full_sha256": _diff_sha(worktree, "--full-index"),
        "transcript": None,
        "cwd": str(worktree),
    }
    if clone:
        manifest["branches"] = _unpushed_branches(worktree, branch, pushed)

    with tempfile.TemporaryDirectory(prefix="canopy-handoff-") as tmp:
        bundle = Path(tmp) / "local.bundle"
        without = [base] if base else pushed
        if carried:
            _git(worktree, "bundle", "create", str(bundle), "HEAD", *(["--not", *without] if without else []))

        others = Path(tmp) / "branches.bundle"

        def pack_branches(*without: str) -> None:
            _git(worktree, "bundle", "create", str(others),
                 *(f"refs/heads/{b}" for b in manifest["branches"]), *(["--not", *without] if without else []))

        if manifest.get("branches"):
            # Against the default branch, as HEAD's bundle is and for the same reason: a
            # branch made on one origin has since deleted would need commits the target cannot get.
            pack_branches(*without)

        def pack(with_transcript: bool) -> bytes:
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as tar:
                def add(name: str, data: bytes) -> None:
                    info = tarfile.TarInfo(name)
                    info.size, info.mode = len(data), 0o644
                    tar.addfile(info, io.BytesIO(data))

                m = dict(manifest)
                if with_transcript and transcript is not None:
                    data = Path(transcript).read_bytes()
                    m["transcript"] = {"session_id": Path(transcript).stem,
                                       "records": sum(1 for line in data.splitlines() if line.strip())}
                    add("transcript.jsonl", data)
                add("manifest.json", json.dumps(m, indent=1).encode())
                if bundle.exists():
                    add("local.bundle", bundle.read_bytes())
                if others.exists():
                    add("branches.bundle", others.read_bytes())
                add("staged.patch", staged)
                add("unstaged.patch", unstaged)
                for rel in untracked:
                    info = tarfile.TarInfo(f"untracked/{rel}")
                    st = (worktree / rel).stat()
                    info.size, info.mode = st.st_size, st.st_mode & 0o777
                    with open(worktree / rel, "rb") as fh:
                        tar.addfile(info, fh)
            return buf.getvalue()

        has_transcript = transcript is not None and Path(transcript).is_file()
        archive = pack(has_transcript)
        if len(archive) > max_bytes and base and (carried > local or manifest.get("branches")):
            # Too big carrying the whole branch: carry only what is on no remote ref.
            bundle.unlink(missing_ok=True)
            if local:
                _git(worktree, "bundle", "create", str(bundle), "HEAD", "--not", *pushed)
            manifest["carried_commits"] = local
            if manifest.get("branches"):
                pack_branches(*pushed)
            archive = pack(has_transcript)
        if len(archive) > max_bytes and has_transcript:
            manifest["transcript_dropped"] = "the transcript did not fit under the size cap"
            archive, has_transcript = pack(False), False
        if len(archive) > max_bytes:
            raise SnapshotError(f"the work is {len(archive) / 1048576:.1f} MB packed, "
                                f"over the {max_bytes / 1048576:.1f} MB cap")
    final = read_manifest(archive)
    final["bytes"] = len(archive)
    final["sha256"] = hashlib.sha256(archive).hexdigest()
    return archive, final


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def _folder_files(folder: Path) -> tuple[list[str], list[dict]]:
    """Every file a folder snapshot carries (sorted, POSIX paths relative to
    `folder`) and what it leaves behind, with why — the untracked-file rules."""
    files, skipped = [], []
    for root, dirs, names in os.walk(folder, followlinks=False):
        here = Path(root)
        rel_dir = here.relative_to(folder)
        keep = []
        for d in sorted(dirs):
            rel = (rel_dir / d).as_posix()
            if (here / d).is_symlink():
                skipped.append({"path": rel, "why": "not a regular file"})
            elif d in (CLONES_DIR, SCRATCH_DIR) and here == folder:
                continue   # what an earlier move brought: packed as clones and as scratch files
            elif d in FOLDER_SKIP_DIRS:
                if d != ".git":
                    skipped.append({"path": rel + "/", "why": "dependencies, caches or build "
                                                              "output: recreate it"})
            else:
                keep.append(d)
        dirs[:] = keep
        for name in sorted(names):
            rel = (rel_dir / name).as_posix()
            path = here / name
            if rel in (FOLDER_MARKER, ".git"):
                continue
            if is_secret_name(rel):
                skipped.append({"path": rel, "why": "its name says it holds a secret"})
            elif path.is_symlink() or not path.is_file():
                skipped.append({"path": rel, "why": "not a regular file"})
            elif path.stat().st_size > MAX_FILE_BYTES:
                skipped.append({"path": rel, "why": f"over {MAX_FILE_BYTES // (1024 * 1024)} MB"})
            else:
                files.append(rel)
    return sorted(files), skipped


def capture_folder(folder: Path, *, transcript: Path | None = None,
                   max_bytes: int = MAX_ARCHIVE_BYTES) -> tuple[bytes, dict]:
    """Pack a session folder that is not a git checkout: its files, hidden ones
    too, each with its permission bits and checksum. Raises SnapshotError when
    there are too many files or they are over the cap even without the transcript."""
    folder = Path(folder)
    files, skipped = _folder_files(folder)
    if len(files) > MAX_FOLDER_FILES:
        raise SnapshotError(f"{folder} holds {len(files)} files, over the "
                            f"{MAX_FOLDER_FILES}-file cap for a folder that is not a git checkout")
    entries = {}
    for rel in files:
        st = (folder / rel).stat()
        entries[rel] = {"sha256": _sha256_file(folder / rel), "mode": st.st_mode & 0o777,
                        "size": st.st_size}
    manifest = {
        "format": FORMAT,
        "kind": "folder",
        "repo": "", "branch": "", "head": "", "upstream": "",
        "local_commits": 0, "carried_commits": 0,
        "staged_files": [], "unstaged_files": [],
        "files": entries,
        "skipped": skipped,
        "transcript": None,
        "cwd": str(folder),
    }

    def pack(with_transcript: bool) -> bytes:
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            m = dict(manifest)
            if with_transcript:
                data = Path(transcript).read_bytes()
                m["transcript"] = {"session_id": Path(transcript).stem,
                                   "records": sum(1 for line in data.splitlines() if line.strip())}
                info = tarfile.TarInfo("transcript.jsonl")
                info.size, info.mode = len(data), 0o644
                tar.addfile(info, io.BytesIO(data))
            body = json.dumps(m, indent=1).encode()
            info = tarfile.TarInfo("manifest.json")
            info.size, info.mode = len(body), 0o644
            tar.addfile(info, io.BytesIO(body))
            for rel in files:
                info = tarfile.TarInfo(f"files/{rel}")
                info.size, info.mode = entries[rel]["size"], entries[rel]["mode"]
                with open(folder / rel, "rb") as fh:
                    tar.addfile(info, fh)
        return buf.getvalue()

    has_transcript = transcript is not None and Path(transcript).is_file()
    archive = pack(has_transcript)
    if len(archive) > max_bytes and has_transcript:
        manifest["transcript_dropped"] = "the transcript did not fit under the size cap"
        archive = pack(False)
    if len(archive) > max_bytes:
        raise SnapshotError(f"the folder is {len(archive) / 1048576:.1f} MB packed, "
                            f"over the {max_bytes / 1048576:.1f} MB cap")
    final = read_manifest(archive)
    final["bytes"] = len(archive)
    final["sha256"] = hashlib.sha256(archive).hexdigest()
    return archive, final


def _members(archive: bytes) -> dict[str, bytes]:
    out = {}
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        for m in tar.getmembers():
            if not m.isfile():
                continue
            fh = tar.extractfile(m)
            out[m.name] = fh.read() if fh is not None else b""
    return out


def read_manifest(archive: bytes) -> dict:
    members = _members(archive)
    if "manifest.json" not in members:
        raise SnapshotError("not a handoff archive (no manifest)")
    return json.loads(members["manifest.json"])


def read_transcript(archive: bytes) -> bytes | None:
    return _members(archive).get("transcript.jsonl")


def _safe_rel(rel: str) -> bool:
    p = PurePosixPath(rel)
    return bool(rel) and not p.is_absolute() and ".." not in p.parts and p.parts[0] != ".git"


def restore(worktree: Path, archive: bytes, *, env: dict | None = None,
            origin_url: str = "", clone_url=None) -> dict:
    """Unpack `archive` into the session folder at `worktree` and check the result.

    Never raises for a refusal or a failed step: returns a report a person (and
    the agent) can read. For a git snapshot `ok` is True only when `git status`,
    HEAD and the diff all equal the source's; for a folder snapshot, when every
    file's checksum does. `env` is the git environment for `fetch` (a cloud turn's
    GitHub identity). `origin_url` is where to fetch from when `worktree` is not a
    checkout yet; by default it is derived from the snapshot's repo (`clone_url(repo)`
    does the same for each of the session's clones). `ok` also needs every clone that
    was carried restored exactly, and none left behind."""
    report = _restore_one(worktree, archive, env=env, origin_url=origin_url)
    if report["restored"]:
        _restore_clones(Path(worktree), archive, report, env, clone_url or origin_url_for)
        _restore_scratch(Path(worktree), archive, report)
    return _sayable(report)


#: The report when the target could not get the snapshot at all.
NOT_DOWNLOADED = {"ok": False, "restored": False, "notes": [], "mismatch": [],
                  "error": "could not download the snapshot"}


def restore_into(out: str, folder: str, packed: str) -> None:
    """`restore` and its marker, for a caller that is another user: the snapshot from the file
    `packed` ("" when it could not be downloaded), with this process's environment for git, and
    the report as a file in `out`."""
    report = restore(Path(folder), Path(packed).read_bytes(), env=dict(os.environ)) if packed else dict(NOT_DOWNLOADED)
    write_marker(Path(folder), report)
    (Path(out) / "restored.json").write_text(json.dumps(report))


#: Seconds before another try in the same turn, where canopy-web allows one (`tries` on the claim).
LATE_CLONES_PAUSE = 5
#: `until`: when every git command of this thread must have ended (`restore_late_clones`).
_LIMIT = threading.local()


def late_tries(tries: int, until: float, stopped):
    """For each try a turn makes at its late clones, what to give `restore_late_clones` with it: the first
    has its own time, another only what is left before `until`, for the chat waits meanwhile. One that
    could not have the time the last took is left for a later turn, and none starts once `stopped()`."""
    limit: dict = {}
    for more in reversed(range(int(tries))):
        began = time.monotonic()
        yield limit
        took = time.monotonic() - began
        if not more or stopped() or until - time.monotonic() - LATE_CLONES_PAUSE < took:
            return
        time.sleep(LATE_CLONES_PAUSE)
        if stopped():
            return
        limit = {"seconds": until - time.monotonic()}


def restore_late_clones(worktree: Path, archive: bytes, paths: list[str], *, env: dict | None = None,
                        clone_url=None, seconds: float | None = None) -> dict:
    """Put in only the clones `paths` (where they were on the old machine) that an earlier restore
    could not, while the session carries on in `worktree`: its own folder, scratch files and restore
    report are never touched, and nothing already under CLONES_DIR is written over. A clone that
    fails again is taken out, so the next try starts clean. `seconds`: how long its git commands may
    take together. -> {late_clones, clones, mismatch}."""
    report: dict = {"late_clones": True, "ok": True, "clones": [], "notes": [], "mismatch": []}
    _LIMIT.until = None if seconds is None else time.monotonic() + seconds
    try:
        _restore_clones(Path(worktree), archive, report, env, clone_url or origin_url_for, only=set(paths))
    finally:
        _LIMIT.until = None
    found = {c.get("path") for c in report["clones"]}
    report["mismatch"] += [{"what": f"the clone {p}", "why": "the snapshot does not hold it"}
                           for p in paths if p not in found]
    report["ok"] = not report["mismatch"]
    return _sayable(report)


def restore_late_clones_into(out: str, folder: str, packed: str, paths: list[str]) -> None:
    """`restore_late_clones` for a caller that is another user, as `restore_into` is for `restore`."""
    report = restore_late_clones(Path(folder), Path(packed).read_bytes(), paths, env=dict(os.environ))
    (Path(out) / "restored.json").write_text(json.dumps(report))


def _restore_clones(worktree: Path, archive: bytes, report: dict, env, clone_url,
                    only: set[str] | None = None) -> None:
    """The session's clones, each into its own folder under CLONES_DIR. `only`: just those paths,
    put in late (`restore_late_clones`)."""
    members = _members(archive)
    manifest = json.loads(members["manifest.json"])
    rows, left = manifest.get("clones") or [], manifest.get("clones_left") or []
    if rows:
        report["clones"] = []
        try:
            _exclude(worktree, CLONES_DIR)
        except (SnapshotError, OSError) as exc:
            report["notes"].append(f"could not hide {CLONES_DIR} from git status: {redact(str(exc))[:200]}")
    for row in rows:
        if only is not None and row.get("path") not in only:
            continue
        name = str(row.get("name") or "")
        to = worktree / CLONES_DIR / name
        got = {"path": row.get("path"), "to": str(to), "repo": row.get("repo") or "", "ok": False}
        if not re.fullmatch(r"[A-Za-z0-9_-][A-Za-z0-9._-]*", name):
            got["error"] = "the snapshot gives it an unsafe name"
        elif here := next((p for p in ([to] if only is None else _numbered(to))
                           if p.exists() and _holds(p, members.get(str(row.get("member"))) or b"")), None):
            got.update(ok=True, to=str(here), branch=row.get("branch") or "", head=row.get("head") or "",
                       notes=["it was already here from an earlier move, unchanged"])
        else:
            beside = ""
            if to.exists() or to.is_symlink():
                # The session was on this machine before and its clone is still here. It may
                # hold work of its own, so it is left alone and this one goes beside it.
                beside, to = str(to), _free(to, {str(r.get("name")) for r in rows})
                got["to"] = str(to)
            one = _restore_one(to, members.get(str(row.get("member"))) or b"", env=env,
                               origin_url=clone_url(row.get("repo") or ""))
            got.update({k: one[k] for k in ("ok", "branch", "head", "notes", "mismatch", "error", "counts")
                        if k in one})
            if beside:
                got["notes"] = [*(got.get("notes") or []),
                                f"{beside} was already here, from an earlier move, and was left alone; "
                                "this one is newer"]
            if only is not None and not got["ok"]:
                # Made just above, at a path where nothing was: a half clone helps nobody.
                shutil.rmtree(to, ignore_errors=True)
        if not got["ok"]:
            report["mismatch"].append({"what": f"the clone {row.get('path')}",
                                       "why": got.get("error") or got.get("mismatch")})
        report["clones"].append(got)
    if left and only is None:
        report["clones_left"] = left
        report["mismatch"].append({"what": "clones whose work was left behind",
                                   "paths": [f"{x.get('path')} ({x.get('why')})" for x in left]})
    report["ok"] = report["ok"] and not report["mismatch"]


def _numbered(path: Path) -> list[Path]:
    """`path` and what `_free` put beside it: a late try whose report was lost left its clone there."""
    return [path, *sorted(p for p in path.parent.glob("*") if re.fullmatch(re.escape(path.name) + r"-\d+", p.name))]


def _free(path: Path, taken: set[str]) -> Path:
    """`path` with the first number after its name that is neither on disk nor in `taken`."""
    n = 2
    while True:
        p = path.with_name(f"{path.name}-{n}")
        if p.name not in taken and not p.exists() and not p.is_symlink():
            return p
        n += 1


def _holds(checkout: Path, archive: bytes) -> bool:
    """Whether `checkout` already holds exactly the clone packed in `archive`: the same commit,
    branches, changes and untracked files (one the snapshot names as left behind may be there).
    Only reads; anything it cannot tell is False."""
    try:
        members = _members(archive)
        m = json.loads(members["manifest.json"])
        left = {f"?? {s['path']}" for s in m.get("skipped") or []}
        if m.get("kind") == "folder" or not (checkout / ".git").exists():
            return False
        if (normalize_remote(_out(checkout, "remote", "get-url", "origin", check=False)) != (m.get("repo") or "")
                or _out(checkout, "rev-parse", "HEAD") != m["head"]
                or _out(checkout, "branch", "--show-current") != (m.get("branch") or "")
                or [e for e in status_entries(checkout) if e not in left] != sorted(m.get("status") or [])
                or not _same_diff(checkout, m)):
            return False
        for name, data in members.items():
            if name.startswith("untracked/"):
                p = checkout / name[len("untracked/"):]
                if p.is_symlink() or not p.is_file() or p.read_bytes() != data:
                    return False
        if members.get("branches.bundle"):
            with tempfile.TemporaryDirectory() as tmp:
                bundle = Path(tmp) / "branches.bundle"
                bundle.write_bytes(members["branches.bundle"])
                heads = _out(checkout, "bundle", "list-heads", str(bundle)).splitlines()
            for line in heads:
                sha, ref = line.split(" ", 1)
                if _out(checkout, "rev-parse", "-q", "--verify", ref, check=False) != sha:
                    return False
        return True
    except (SnapshotError, OSError, KeyError, ValueError, tarfile.TarError, subprocess.SubprocessError):
        return False


def _restore_scratch(worktree: Path, archive: bytes, report: dict) -> None:
    """The session's scratch files, under SCRATCH_DIR, each checked. Nothing already there is
    written over: a file that differs from the one here goes beside it, under a numbered name. What
    did not travel is said, and does not make the restore less than `ok`."""
    members = _members(archive)
    scratch = json.loads(members["manifest.json"]).get("scratch")
    if not scratch:
        return
    files = scratch.get("files") or {}
    said = report["scratch"] = {"to": str(worktree / SCRATCH_DIR), "files": 0,
                                "left": scratch.get("left") or [], "left_count": scratch.get("left_count") or 0}
    if not files:
        return
    bad, beside, at = [], [], {}
    try:
        _exclude(worktree, SCRATCH_DIR)
        with tarfile.open(fileobj=io.BytesIO(members["scratch.tar.gz"]), mode="r:gz") as tar:
            for info in tar.getmembers():
                want = files.get(info.name)
                dest = worktree / SCRATCH_DIR / info.name
                if want is None or not info.isfile() or not _safe_rel(info.name):
                    continue
                dest.parent.mkdir(parents=True, exist_ok=True)
                if dest.exists() or dest.is_symlink():
                    # Here from an earlier move: the same file, or an older one that is left alone.
                    here = next((p for p in _numbered(dest) if _is_file(p, want)), None)
                    if here is None:
                        here = _free(dest, {Path(rel).name for rel in files})
                    if here != dest:
                        beside.append(here.relative_to(worktree / SCRATCH_DIR).as_posix())
                    dest = here
                at[info.name] = dest
                if not dest.exists():
                    dest.write_bytes(tar.extractfile(info).read())
                    os.chmod(dest, info.mode & 0o777 | 0o600)
                    os.utime(dest, (info.mtime, info.mtime))
        for rel, want in files.items():
            if rel in at and _is_file(at[rel], want):
                said["files"] += 1
            else:
                bad.append(rel)
    except (SnapshotError, OSError, KeyError, tarfile.TarError) as exc:
        bad = bad or [redact(str(exc))[:200]]
    if beside:
        said["beside"] = beside[:20]
        report["notes"].append(f"{len(beside)} scratch file(s) differ from the ones an earlier move left here; the "
                               f"newer ones are beside them: {', '.join(beside[:5])}")
    if bad:
        report["mismatch"].append({"what": "scratch files", "files": bad[:20]})
        report["ok"] = False


def _is_file(p: Path, want: dict) -> bool:
    """Is the plain file `want` (its manifest entry) at `p`?"""
    return p.is_file() and not p.is_symlink() and _sha256_file(p) == want.get("sha256")


def _exclude(worktree: Path, folder: str) -> None:
    """Keep `folder`, which a move made in `worktree`, out of `git status`."""
    if not (worktree / ".git").exists():
        return
    path = Path(os.path.join(worktree, _out(worktree, "rev-parse", "--git-path", "info/exclude")))
    have = path.read_text() if path.exists() else ""
    line = f"/{folder}/"
    if line not in have.splitlines():
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a") as fh:
            fh.write(("" if not have or have.endswith("\n") else "\n") + line + "\n")


def _restore_one(worktree: Path, archive: bytes, *, env: dict | None = None,
                 origin_url: str = "") -> dict:
    """`restore` for one checkout or plain folder."""
    worktree = Path(worktree)
    report: dict = {"ok": False, "restored": False, "notes": [], "mismatch": []}
    try:
        members = _members(archive)
        manifest = json.loads(members["manifest.json"])
    except Exception as exc:  # noqa: BLE001
        report["error"] = f"the snapshot could not be read: {exc}"
        return report
    report.update(branch=manifest.get("branch") or "", head=manifest.get("head") or "")
    if manifest.get("kind") == "folder":
        report["kind"] = "folder"
        try:
            _restore_folder(worktree, manifest, members, report)
        except (SnapshotError, OSError) as exc:
            report["error"] = str(exc)[:500]
        return report
    adopted = False
    try:
        if not (worktree / ".git").exists():
            _adopt(worktree, manifest, report, env, origin_url)
            adopted = True
        elif status_entries(worktree) and _holds(worktree, archive):
            # The session came back to the machine it was packed on, and its work never left.
            report.update(restored=True, ok=True, counts={
                "local_commits": manifest.get("local_commits", 0),
                **{k: len(manifest.get(f"{k}_files") or []) for k in ("staged", "unstaged", "untracked")}})
            report["notes"].append("this work was already here, unchanged")
            return report
        _restore(worktree, manifest, members, report, env)
    except (SnapshotError, OSError, subprocess.SubprocessError) as exc:
        report["error"] = redact(str(exc))[:500]
        if adopted and not report["restored"]:
            # Leave the folder as it was found: a half-made checkout is worse than none.
            shutil.rmtree(worktree / ".git", ignore_errors=True)
            report["notes"].append("undid making this folder a git checkout")
    return report


def origin_url_for(repo: str) -> str:
    """A fetchable URL for a manifest's normalized repo (`github.com/org/name`), ""
    when there is none to guess."""
    repo = (repo or "").strip().strip("/")
    if repo.startswith("github.com/") and repo.count("/") == 2:
        return f"https://{repo}.git"
    return ""


def _adopt(folder: Path, manifest: dict, report: dict, env, origin_url: str) -> None:
    """Make `folder` — missing, or a plain folder with no checkout — a git checkout
    of the snapshot's repo, so a git snapshot can be restored into it. Files already
    there stay, as untracked files the restore leaves alone."""
    url = origin_url or origin_url_for(manifest.get("repo") or "")
    if not url and "branches" in manifest and not manifest.get("repo"):
        # A clone with no origin another machine can reach: its bundle holds its whole history.
        folder.mkdir(parents=True, exist_ok=True)
        _git(folder, "init", "-q")
        return
    if not url:
        raise SnapshotError(f"{folder} is not a git worktree, and the snapshot names no repo "
                            "this runner could fetch to make it one")
    folder.mkdir(parents=True, exist_ok=True)
    _git(folder, "init", "-q")
    _git(folder, "remote", "add", "origin", url)
    report["notes"].append(f"this folder was not a git checkout; made it one of "
                           f"{manifest.get('repo') or 'the snapshot repo'}")


def _mode_kept(have: int, want: int) -> bool:
    """Whether a restored file has the mode it was packed with, as far as this machine can
    hold one: Windows keeps only whether the owner may write."""
    held = 0o200 if platform_jobs.is_windows() else 0o777
    return have & held == want & held


def _restore_folder(folder: Path, manifest: dict, members: dict, report: dict) -> None:
    """Lay a folder snapshot's files down in `folder` (made if missing), then check
    every file's checksum. A file already there with other content is never
    overwritten: nothing is written and the report says which."""
    entries = manifest.get("files") or {}
    unsafe = sorted(rel for rel in entries if not _safe_rel(rel))
    for rel in unsafe:
        report["notes"].append(f"skipped an unsafe path in the snapshot: {rel!r}")
    wanted = {rel: e for rel, e in entries.items() if rel not in unsafe}
    missing_data = sorted(rel for rel in wanted if f"files/{rel}" not in members)
    if missing_data:
        raise SnapshotError(f"the snapshot lists files it does not hold: {', '.join(missing_data[:5])}")
    if folder.exists() and not folder.is_dir():
        raise SnapshotError(f"{folder} exists and is not a folder")
    clash, present = [], 0
    for rel, e in wanted.items():
        dest = folder / rel
        if dest.is_symlink() or (dest.exists() and not dest.is_file()):
            clash.append(rel)
        elif dest.exists():
            if _sha256_file(dest) == e.get("sha256"):
                present += 1
            else:
                clash.append(rel)
    if clash:
        raise SnapshotError(f"files here would be overwritten: {', '.join(sorted(clash)[:5])}")
    folder.mkdir(parents=True, exist_ok=True)
    written = 0
    for rel, e in sorted(wanted.items()):
        dest = folder / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        if not dest.exists():
            dest.write_bytes(members[f"files/{rel}"])
            written += 1
        os.chmod(dest, int(e.get("mode") or 0o644) & 0o777)
    if present:
        report["notes"].append(f"{present} file(s) were already here, unchanged")
    report["restored"] = True
    report["counts"] = {"local_commits": 0, "staged": 0, "unstaged": 0,
                        "untracked": 0, "files": len(wanted)}

    missing, changed, modes = [], [], []
    for rel, e in sorted(wanted.items()):
        dest = folder / rel
        if not dest.is_file():
            missing.append(rel)
        elif _sha256_file(dest) != e.get("sha256"):
            changed.append(rel)
        elif e.get("mode") is not None and not _mode_kept(dest.stat().st_mode, int(e["mode"])):
            modes.append(rel)
    if missing or changed:
        report["mismatch"].append({"what": "files", "missing": missing, "changed": changed})
    if modes:
        report["mismatch"].append({"what": "permissions", "files": modes})
    report["ok"] = not report["mismatch"]


def _restore(worktree: Path, manifest: dict, members: dict, report: dict, env) -> None:
    if not (worktree / ".git").exists():
        raise SnapshotError(f"{worktree} is not a git worktree")
    here = normalize_remote(_out(worktree, "remote", "get-url", "origin", check=False))
    if manifest.get("repo") and here and here != manifest["repo"]:
        raise SnapshotError(f"this worktree is {here}, the snapshot is of {manifest['repo']}")
    before = status_entries(worktree)
    # Untracked files already here (a runtime's own settings, written as it made
    # the worktree) are not anyone's work: left alone and left out of the check —
    # unless the snapshot would write over one. Any change to a TRACKED file is
    # someone's work, and nothing is restored over it.
    preexisting = {e[3:] for e in before if e.startswith("?? ")}
    if any(not e.startswith("?? ") for e in before):
        raise SnapshotError("this worktree already has uncommitted changes, so nothing was "
                            "restored over them")
    clash = sorted(preexisting & {n[len("untracked/"):] for n in members
                                  if n.startswith("untracked/")})
    if clash:
        raise SnapshotError(f"untracked files here would be overwritten: {', '.join(clash[:5])}")
    if preexisting:
        report["notes"].append(f"left {len(preexisting)} untracked file(s) that were already "
                               "here alone")
    head, branch = manifest["head"], manifest.get("branch") or ""
    if _git(worktree, "fetch", "--quiet", "origin", env=env, check=False).returncode != 0:
        report["notes"].append("could not fetch origin; used what this clone already had")
    bundle = members.get("local.bundle")
    if bundle:
        with tempfile.NamedTemporaryFile(suffix=".bundle", delete=False) as fh:
            fh.write(bundle)
        try:
            if _git(worktree, "fetch", "--quiet", fh.name, "HEAD", check=False).returncode != 0:
                # The bundle's base (a commit on origin) is not in a shallow clone:
                # deepen it, then the bundle applies.
                _deepen(worktree, head, env, report)
                _fetch_bases(worktree, bundle, env, report)
                _git(worktree, "fetch", "--quiet", fh.name, "HEAD")
        finally:
            os.unlink(fh.name)
    if not _has_commit(worktree, head):
        _deepen(worktree, head, env, report)
    if not _has_commit(worktree, head):
        raise SnapshotError(f"commit {head[:12]} is neither on origin nor in the snapshot")

    if branch:
        if _in_use_elsewhere(worktree, branch) or \
                _git(worktree, "checkout", "-q", "-B", branch, head, check=False).returncode != 0:
            _git(worktree, "checkout", "-q", "--detach", head)
            report["notes"].append(f"branch {branch} is checked out elsewhere on this box; "
                                   f"restored detached at {head[:12]}")
            report["branch"] = ""
        elif _git(worktree, "rev-parse", "-q", "--verify", f"refs/remotes/origin/{branch}",
                  check=False).returncode == 0:
            _git(worktree, "branch", "-q", f"--set-upstream-to=origin/{branch}", branch, check=False)
    else:
        _git(worktree, "checkout", "-q", "--detach", head)

    if members.get("branches.bundle"):
        with tempfile.NamedTemporaryFile(suffix=".bundle", delete=False) as fh:
            fh.write(members["branches.bundle"])
        try:
            _fetch_bases(worktree, members["branches.bundle"], env, report)
            _git(worktree, "fetch", "--quiet", fh.name,
                 *(f"refs/heads/{b}:refs/heads/{b}" for b in manifest.get("branches") or []))
        finally:
            os.unlink(fh.name)

    for name, flags in (("staged.patch", ("--index",)), ("unstaged.patch", ())):
        patch = members.get(name) or b""
        if patch.strip():
            proc = _git(worktree, "apply", "--binary", *flags, "-", text=False, check=False,
                        input=patch)
            if proc.returncode != 0:
                raise SnapshotError(f"{name} did not apply: "
                                    f"{' '.join(proc.stderr.decode('utf-8', 'replace').split())[:300]}")
    written = 0
    for name, data in members.items():
        if not name.startswith("untracked/"):
            continue
        rel = name[len("untracked/"):]
        if not _safe_rel(rel):
            report["notes"].append(f"skipped an unsafe path in the snapshot: {rel!r}")
            continue
        dest = worktree / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(data)
        written += 1
    report["restored"] = True
    report["counts"] = {"local_commits": manifest.get("local_commits", 0),
                        "staged": len(manifest.get("staged_files") or []),
                        "unstaged": len(manifest.get("unstaged_files") or []),
                        "untracked": written}

    got = [e for e in status_entries(worktree) if not (e.startswith("?? ") and e[3:] in preexisting)]
    want = sorted(manifest.get("status") or [])
    if got != want:
        report["mismatch"].append({"what": "git status", "missing": sorted(set(want) - set(got)),
                                   "extra": sorted(set(got) - set(want))})
    if _out(worktree, "rev-parse", "HEAD") != head:
        report["mismatch"].append({"what": "HEAD"})
    if not _same_diff(worktree, manifest):
        report["mismatch"].append({"what": "diff"})
    report["ok"] = not report["mismatch"]


def _has_commit(worktree: Path, sha: str) -> bool:
    return _git(worktree, "cat-file", "-e", f"{sha}^{{commit}}", check=False).returncode == 0


def _fetch_bases(worktree: Path, bundle: bytes, env, report: dict) -> None:
    """Get the commits `bundle` builds on that this clone lacks, each by its sha: origin
    keeps a deleted branch's commits for a while, but a plain `fetch` never brings them.
    Best effort: the bundle's own fetch says what is still missing."""
    for sha in _bases(bundle):
        if _has_commit(worktree, sha):
            continue
        if _git(worktree, "fetch", "--quiet", "origin", sha, env=env, check=False).returncode == 0:
            report["notes"].append(f"fetched {sha[:12]} from origin by its sha (no branch there has it now)")


def _is_shallow(worktree: Path) -> bool:
    return _out(worktree, "rev-parse", "--is-shallow-repository", check=False) == "true"


def _whole_history(worktree: Path, env, *, tries: int = 4, timeout: float = 180) -> bool:
    """Fetch the history a shallow clone was cut from. Whether the clone is whole now.
    Worktrees of one clone share its lock, so a restore beside this one may hold it, or
    may have done the work already: hence the retries."""
    env = {**(os.environ if env is None else env), "GIT_TERMINAL_PROMPT": "0"}  # fail, never wait for a login
    for n in range(tries):
        if n:
            time.sleep(2 * n)
        if not _is_shallow(worktree):
            return True
        try:
            _git(worktree, "fetch", "--quiet", "--unshallow", "origin", env=env, timeout=timeout, check=False)
        except (subprocess.TimeoutExpired, OSError):
            return False
    return not _is_shallow(worktree)


def _deepen(worktree: Path, head: str, env, report: dict) -> None:
    """Get `head` from origin into a clone that does not have it yet. A plain `fetch`
    does not: a SHALLOW clone (a cloud box clones with little history) never reaches
    a commit older than its cut, even one that is on origin's main. So ask origin for
    the commit itself, and failing that, for the whole history."""
    if _has_commit(worktree, head):
        return
    if _git(worktree, "fetch", "--quiet", "origin", head, env=env, check=False).returncode == 0 \
            and _has_commit(worktree, head):
        report["notes"].append(f"fetched {head[:12]} from origin by its sha (this clone is shallow)")
        # That brought the commit's own history but left main's cut, so the next transfer
        # could not tell the two meet (`capture`). Best effort: the work is here either way.
        if _is_shallow(worktree) and not _whole_history(worktree, env):
            report["notes"].append("could not fetch main's full history; the next transfer may "
                                   "carry more than its own work")
        return
    if _is_shallow(worktree):
        if _git(worktree, "fetch", "--quiet", "--unshallow", "origin", env=env, timeout=600,
                check=False).returncode == 0:
            report["notes"].append("fetched this clone's full history from origin to reach "
                                   f"{head[:12]}")


def marker_path(worktree: Path) -> Path | None:
    """Inside the git dir for a checkout (never part of `git status`); beside the
    files, as FOLDER_MARKER, for a folder that is not one. None when neither."""
    worktree = Path(worktree)
    if not (worktree / ".git").exists():
        return worktree / FOLDER_MARKER if worktree.is_dir() else None
    try:
        gitdir = _out(worktree, "rev-parse", "--absolute-git-dir")
    except (SnapshotError, OSError):
        return None
    return Path(gitdir) / MARKER


def write_marker(worktree: Path, report: dict) -> Path | None:
    """Leave the restore report where the agent's first command reads it."""
    worktree = Path(worktree)
    if not worktree.exists():
        # A restore that failed before the folder was made: the agent still starts
        # here, and must find the report rather than wait out WAIT_SECONDS.
        try:
            worktree.mkdir(parents=True, exist_ok=True)
        except OSError:
            return None
    path = marker_path(worktree)
    if path is None:
        return None
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(report, indent=1))
    os.replace(tmp, path)
    return path


def summary(report: dict) -> str:
    """One line for a log or a result note."""
    said = _summary_one(report)
    rows, left = report.get("clones") or [], report.get("clones_left") or []
    if rows:
        good = sum(1 for r in rows if r.get("ok"))
        said += f"; {good} of {len(rows)} clone{'s' if len(rows) > 1 else ''} restored"
    if left:
        said += f"; {len(left)} left behind"
    if scratch := report.get("scratch"):
        said += f"; {scratch['files']} scratch file(s)" + (
            f", {scratch['left_count']} left behind" if scratch["left_count"] else "")
    return said


def _summary_one(report: dict) -> str:
    if report.get("error"):
        return f"restore failed: {report['error']}"
    c = report.get("counts") or {}
    if report.get("kind") == "folder":
        if report.get("ok"):
            return f"restored {c.get('files', 0)} file(s) into a plain folder; every checksum matches"
        return (f"restored {c.get('files', 0)} file(s) into a plain folder, but they do not "
                f"match the source: {report.get('mismatch')}")
    what = (f"{c.get('local_commits', 0)} local commit(s), {c.get('staged', 0)} staged, "
            f"{c.get('unstaged', 0)} unstaged, {c.get('untracked', 0)} untracked file(s)")
    where = report.get("branch") or "detached HEAD"
    if report.get("ok"):
        return f"restored {where} at {str(report.get('head'))[:12]} with {what}; git status matches"
    return f"restored {where} with {what}, but it does not match the source: {report.get('mismatch')}"


def chunks(archive: bytes, size: int = CHUNK_BYTES) -> list[bytes]:
    return [archive[i:i + size] for i in range(0, len(archive), size)] or [b""]

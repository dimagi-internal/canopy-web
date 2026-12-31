"""The git clones a session made outside its own checkout, for a move to carry (`handoff.capture`).

A session clones the repos it changes wherever it likes: a scratch folder, beside its
worktree, inside it. Those hold work that is nowhere else until it is pushed. A clone is
the session's when either

* it sits inside the session's own folder, or in the Claude CLI's scratch folder for it; or
* `canopy-repo-worktree` handed it out (`_handed_out`): no command in the transcript makes it, and
  its folder is named after the session; or
* a command in the session's transcript (or a subagent's) made it, `git clone` /
  `gh repo clone` / `git worktree add` naming its path, AND it was made after the session
  began. Only named, or older, it is someone else's: a box runs many sessions, and
  packing another's work would hand it to the wrong conversation.

Stdlib only, like `handoff.py`."""
from __future__ import annotations

import datetime as dt
import json
import os
import re
import tempfile
from pathlib import Path

#: Folders a search never walks into.
SKIP_DIRS = frozenset({".git", "node_modules", ".venv", "venv", "__pycache__", ".cache", "dist", "build", ".next"})
#: How deep a clone is looked for inside the session's folder and its scratch folder, and how
#: many folders are opened in all: a move waits for this.
DEPTH = 4
MAX_DIRS = 4000
#: A file system's clock and the transcript's may differ a little.
SLACK_SECONDS = 2.0

_MAKES = re.compile(r"\bclone\b|\bworktree\s+add\b")
_ASSIGN = re.compile(r"(?:^|[\s;&|(])([A-Za-z_]\w*)=(\"[^\"]*\"|'[^']*'|[^\s;&|()]*)")
_TOKEN = re.compile(r"[^\s;|&()<>'\"`]+")


def find(folder: Path, transcript: Path | None = None, session_id: str = "") -> list[Path]:
    """Every clone (or added worktree) the session of `folder` made, sorted; never `folder` itself.
    `session_id`: its conversation's, in canopy."""
    found = _handed_out(Path(folder), session_id)
    folder = Path(os.path.realpath(folder))
    for root in (folder, *_scratch(folder)):
        found |= _inside(root)
    if transcript is not None:
        found |= _made(Path(transcript))
    found.discard(folder)
    return sorted(found)


def _handed_out(folder: Path, session_id: str) -> set[Path]:
    """The checkouts `canopy-repo-worktree` gave the session: `<work>/repos/<owner>.<name>/<key>` beside
    its own `<work>/sessions/<key>` or `<work>/agents/<agent>/<key>` (`cloud_runner.repo_worktree`). The
    key is its conversation's id, or the turn's its folder is named after, so none is another's."""
    out = set()
    for repos in {p / "repos" for f in (folder, Path(os.path.realpath(folder))) for p in list(f.parents)[1:3]}:
        if (repos / ".clones").is_dir():
            out |= {Path(os.path.realpath(p)) for key in {folder.name, session_id} - {""}
                    for p in repos.glob(f"*/{key}") if is_checkout(p)}
    return out


def name_of(clone: str) -> str:
    """What to call it where it lands: its folder's name, or its repo's for one named after a session."""
    p = Path(clone)
    return p.parent.name if p.parent.parent.name == "repos" else p.name


def held(transcript: Path | None, home: Path | None = None) -> tuple[list[Path], list[Path]]:
    """What agents put aside in their held folders (`~/.<agent>/held/<name>`): (what this session put
    there, the rest). It is this session's when a command of its transcript names it and something
    in it was written after the session began: one that only read another's held work is not its owner."""
    home = home or Path.home()
    every = sorted(p for p in home.glob(".*/held/*") if not p.is_symlink())
    if not every or transcript is None:
        return [], every
    began, said = None, []
    for n, log in enumerate(_logs(transcript)):
        try:
            fh = open(log, encoding="utf-8", errors="replace")
        except OSError:
            continue
        with fh:
            for line in fh:
                if (began is not None or n) and "held" not in line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                if began is None and not n:
                    began = _stamp(row.get("timestamp"))
                if "held" in line:
                    said += [_slashes(c) for c in _commands(row, ("command", "cmd", "file_path"))]
    mine = [] if began is None else [
        p for p in every if any(_says(c, p) for c in said) and _written(p) >= began - SLACK_SECONDS]
    return mine, [p for p in every if p not in mine]


def _says(command: str, item: Path) -> bool:
    """Does `command` name `item`: whole (`.ada/held/x`), or its folder and its name apart (`cd ~/.ada/held; tar x`)?"""
    folder = f"{item.parent.parent.name}/held"
    name = re.escape(item.name)
    return folder in command and re.search(rf"(?<![\w.-]){name}(?![\w-])", command) is not None


def _written(path: Path) -> float:
    """When anything in it was last written."""
    times = []
    for p in (path, *(path.rglob("*") if path.is_dir() else ())):
        try:
            times.append(p.lstat().st_mtime)
        except OSError:
            pass
    return max(times, default=0.0)


def is_checkout(path: Path) -> bool:
    """A clone or an added worktree; not a submodule, whose parent repo records it."""
    git = path / ".git"
    try:
        if git.is_dir():
            return (git / "HEAD").is_file()
        return git.is_file() and "/worktrees/" in git.read_text(errors="replace").replace("\\", "/")
    except OSError:
        return False


def _scratch(folder: Path) -> list[Path]:
    """The Claude CLI's scratch folders for a session of `folder`: named after its path."""
    roots = {Path(tempfile.gettempdir()), Path("/tmp")}
    return [p for r in roots if (p := r / scratch_name(folder)).is_dir()]


def scratch_name(folder: Path) -> Path:
    """Where they are, under the temporary folder."""
    user = f"claude-{os.getuid()}" if hasattr(os, "getuid") else "claude"
    return Path(user) / re.sub(r"[^A-Za-z0-9]", "-", os.path.realpath(folder))


def scratchpads(folder: Path) -> list[tuple[str, Path]]:
    """(Claude session id, its `scratchpad`) of each session of `folder` that has one."""
    out = []
    for root in _scratch(Path(os.path.realpath(folder))):
        for p in sorted(root.glob("*/scratchpad")):
            if p.is_dir() and not p.is_symlink() and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*", p.parent.name):
                out.append((p.parent.name, p))
    return out


def _inside(root: Path) -> set[Path]:
    out, seen, level = set(), 0, [root]
    for _ in range(DEPTH):
        below = []
        for d in level:
            try:
                children = [Path(e.path) for e in os.scandir(d)
                            if e.is_dir(follow_symlinks=False) and e.name not in SKIP_DIRS]
            except OSError:
                continue
            seen += 1
            if seen > MAX_DIRS:
                return out
            for c in children:
                if is_checkout(c):
                    out.add(Path(os.path.realpath(c)))
                else:
                    below.append(c)
        level = below
    return out


def _made(transcript: Path) -> set[Path]:
    began, commands = None, []
    for n, log in enumerate(_logs(transcript)):
        try:
            fh = open(log, encoding="utf-8", errors="replace")
        except OSError:
            continue
        with fh:
            for line in fh:
                if (began is not None or n) and not _MAKES.search(line):
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                if began is None and not n:
                    began = _stamp(row.get("timestamp"))
                commands += [(c, str(row.get("cwd") or "")) for c in _commands(row) if _MAKES.search(c)]
    if began is None:
        return set()
    out = set()
    for command, cwd in commands:
        for path in _named(command, cwd):
            real = Path(os.path.realpath(path))
            if real not in out and is_checkout(real) and _born(real) >= began - SLACK_SECONDS:
                out.add(real)
    return out


def _logs(transcript: Path) -> list[Path]:
    """The session's transcript, and its subagents'."""
    return [transcript, *sorted((transcript.parent / transcript.stem / "subagents").glob("*.jsonl"))]


def _stamp(value) -> float | None:
    try:
        return dt.datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def _commands(node, keys: tuple[str, ...] = ("command", "cmd")) -> list[str]:
    """Every shell command in a transcript row, whichever CLI wrote it (`command` / `cmd`)."""
    out, todo = [], [node]
    while todo:
        x = todo.pop()
        if isinstance(x, dict):
            for k, v in x.items():
                if k in keys:
                    if isinstance(v, str):
                        out.append(v)
                    elif isinstance(v, list):
                        out.append(" ".join(str(p) for p in v))
                if isinstance(v, (dict, list)):
                    todo.append(v)
                elif k == "arguments" and isinstance(v, str) and v[:1] == "{":  # Codex: arguments as JSON text
                    try:
                        todo.append(json.loads(v))
                    except ValueError:
                        pass
        elif isinstance(x, list):
            todo.extend(x)
    return out


def _named(command: str, cwd: str) -> set[Path]:
    """The places `command` could have put a clone: each path it names, and each name it
    gives (or a URL ends in) under each of those. A guess that is not a checkout is dropped."""
    names_of = {"HOME": str(Path.home()), "PWD": cwd}
    for name, value in _ASSIGN.findall(command):
        names_of[name] = _expand(value.strip("\"'"), names_of)
    names_of = {k: _slashes(v) for k, v in names_of.items()}
    bases, names = {cwd} if cwd else set(), set()
    for raw in _TOKEN.findall(_expand(_slashes(command), names_of)):
        token = _drive(raw.split("=", 1)[1] if re.match(r"^[A-Za-z_]\w*=", raw) else raw)
        if not token or token.startswith("-"):
            continue
        last = token.rstrip("/").rsplit("/", 1)[-1]
        names.add(last[:-4] if last.endswith(".git") else last)
        if "://" in token or "$" in token:
            # A loop's variable: `$TMP/$r` is still a place under `$TMP`.
            head = token.split("$", 1)[0].rstrip("/")
            if "://" not in token and _rooted(head):
                bases.add(head)
            continue
        if token.startswith("~"):
            token = os.path.expanduser(token)
        if _rooted(token):
            bases.add(token)
        elif cwd and ("/" in token or token in (".", "..")):
            bases.add(os.path.join(cwd, token))
    names -= {"", ".", ".."}
    return {Path(b) for b in bases} | {Path(b) / n for b in bases for n in names}


def _slashes(text: str, windows: bool = os.name == "nt") -> str:
    """On Windows a path may be spelled with either slash; read as one."""
    return text.replace("\\", "/") if windows else text


def _drive(token: str, windows: bool = os.name == "nt") -> str:
    """Git Bash's `/c/Users/x` as Windows knows it, `c:/Users/x`."""
    return re.sub(r"^/([A-Za-z])(?=/|$)", r"\1:", token) if windows else token


def _rooted(token: str, windows: bool = os.name == "nt") -> bool:
    return token.startswith("/") or (windows and re.match(r"[A-Za-z]:/", token) is not None)


def _expand(text: str, values: dict) -> str:
    return re.sub(r"\$(?:\{(\w+)\}|(\w+))", lambda m: values.get(m[1] or m[2]) or m[0], text)


def _born(checkout: Path) -> float:
    """When it was made: the oldest of the files git writes once, as it makes it."""
    git = checkout / ".git"
    times = []
    for p in ((git / "description", git / "info" / "exclude", git / "config", git / "HEAD") if git.is_dir() else (git,)):
        try:
            times.append(p.stat().st_mtime)
        except OSError:
            pass
    return min(times, default=0.0)

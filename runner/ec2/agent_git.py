#!/usr/bin/env python3
"""The git an agent's own user runs in that agent's own folders, before and after its turns.

An agent has two clones of its repo on a machine. The RUNNER's (AGENT_ROOT/<slug>) is what the
agent is installed from: the runner pulls it, installs its plugins and runs its setup there, and
no turn can write to it. The AGENT's own is where its turns' worktrees hang: every turn writes to
it. Git runs what a repo's config, hooks and attributes name, so whoever runs git in the second
runs what a turn left there. That is this file, run by the turn broker (`turn_broker.agent_git`)
as the agent's user, in a sandbox like its turns', with no network and no credential.

`agent_git.py prepare <source> <clone> <folder> [--link-state]` and `agent_git.py release <folder>`
print one JSON line. The same rules as `cloud_runner._ensure_session_worktree` and
`_release_agent_worktree`, which the runner follows for the checkouts that are its own.
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

#: Where a turn sees its runner's clone of its agent, read-only.
SOURCE = "/run/canopy-agent-clone"
#: The commit the runner's clone stands on, for a repo whose origin has no `main`.
RUNNERS_HEAD = "refs/canopy/head"
#: Most ignored entries linked into one worktree: a guard against ignore rules that match thousands.
LINK_LIMIT = 200


class GitError(Exception):
    """Something git would not do, in its own words."""


def _git(*args: str, env: dict | None = None, timeout: float = 120) -> str:
    try:
        r = subprocess.run(["git", "-c", "safe.directory=*", *args], capture_output=True, text=True,
                           timeout=timeout, env={**os.environ, "GIT_OPTIONAL_LOCKS": "0", **(env or {})})
    except (OSError, subprocess.SubprocessError) as exc:
        raise GitError(f"git {args[2] if args[:1] == ('-C',) else args[0]}: {exc}") from None
    if r.returncode != 0:
        raise GitError(" ".join((r.stderr or r.stdout or f"exit {r.returncode}").split())[-300:])
    return r.stdout


def _try(*args: str, **kw) -> str | None:
    try:
        return _git(*args, **kw)
    except GitError:
        return None


def bring_up_to_date(source: pathlib.Path, clone: pathlib.Path) -> None:
    """The agent's clone takes what the runner's has: its remote branches, by a fetch from the
    folder. Made first if this agent has none here yet."""
    fresh = not (clone / ".git").exists()
    if fresh:
        _git("init", "--quiet", str(clone))
    url = (_try("-C", str(source), "config", "--get", "remote.origin.url") or "").strip()
    if url:
        # Where the agent pushes. Set, not added again: the branches it follows stay.
        _git("-C", str(clone), "config", "remote.origin.url", url)
        _git("-C", str(clone), "config", "remote.origin.fetch", "+refs/heads/*:refs/remotes/origin/*")
    with tempfile.NamedTemporaryFile("w", suffix=".gitconfig") as cfg:
        # The far end of a local fetch takes no `-c`: only a config file says the folder is safe.
        cfg.write("[safe]\n\tdirectory = *\n")
        cfg.flush()
        def fetch(how: str, run=_git):
            return run("-C", str(clone), "fetch", "--quiet", "--no-tags", "--no-write-fetch-head", how,
                       f"file://{source}", "+refs/remotes/origin/*:refs/remotes/origin/*", "^refs/remotes/origin/HEAD",
                       f"+HEAD:{RUNNERS_HEAD}", env={"GIT_CONFIG_GLOBAL": cfg.name}, timeout=300)
        # Made while the runner's clone had a cut-off history: `--update-shallow` never lifts that cut.
        cut_off = (clone / ".git" / "shallow").exists() and not (source / ".git" / "shallow").exists()
        if not cut_off or fetch("--unshallow", _try) is None:
            fetch("--update-shallow")
    # Its own checkout follows, as long as nobody is at work in it: skills name files by its path.
    if fresh:
        _git("-C", str(clone), "checkout", "--quiet", "-B", "main", _tip(clone))
    elif _try("-C", str(clone), "status", "--porcelain") == "":
        _try("-C", str(clone), "merge", "--quiet", "--ff-only", _tip(clone))


def _tip(clone: pathlib.Path) -> str:
    main = "refs/remotes/origin/main"
    return main if _try("-C", str(clone), "rev-parse", "--quiet", "--verify", main) else RUNNERS_HEAD


def _reattach(source: pathlib.Path, clone: pathlib.Path, folder: pathlib.Path) -> None:
    """Make `folder` a worktree of the agent's clone when git's record of it is not there: the
    runner made it from its own clone (a turn it ran itself), or the record was tidied away. Its
    files stay as they are, on the commit they were made at when the runner's record names it."""
    named = pathlib.Path((folder / ".git").read_text().partition("gitdir:")[2].strip() or "/nonexistent")
    if named.exists() or named.parent.name != "worktrees":
        return
    commit = _tip(clone)
    try:
        was = (source / ".git" / "worktrees" / named.name / "HEAD").read_text().strip()
        if re.fullmatch(r"[0-9a-f]{40}", was) and _try("-C", str(clone), "cat-file", "-e", f"{was}^{{commit}}") == "":
            commit = was
    except OSError:
        pass
    spare = folder / f".canopy-{os.getpid()}"
    _git("-C", str(clone), "worktree", "add", "--quiet", "--no-checkout", "--detach", str(spare), commit)
    record = pathlib.Path(_git("-C", str(spare), "rev-parse", "--absolute-git-dir").strip())
    os.replace(spare / ".git", folder / ".git")
    spare.rmdir()
    (record / "gitdir").write_text(f"{folder / '.git'}\n")
    _git("-C", str(folder), "reset", "--quiet")


def _keep_record(folder: pathlib.Path) -> None:
    """Lock git's record of `folder`. A turn sees its own conversation's folder and no other
    (`turn_folders.mirror_binds`), so a `git worktree prune` in one turn took every other
    conversation's folder for deleted, and its record with the commit it was on went."""
    record = pathlib.Path(_git("-C", str(folder), "rev-parse", "--absolute-git-dir").strip())
    if record.parent.name == "worktrees" and not (record / "locked").exists():
        (record / "locked").write_text("a conversation's folder: other conversations cannot see it\n")


def ready(source: pathlib.Path, clone: pathlib.Path, folder: pathlib.Path) -> str:
    """What `folder` is now: "made" (a new worktree), "moved" (to the newest commit), "kept" (its
    changes, or its branch, are left alone) or "plain" (a folder with files and no repo)."""
    if not (folder / ".git").exists():
        if folder.is_dir() and any(folder.iterdir()):
            return "plain"
        # -f: the folder may have been a worktree of this clone before, tidied away since; twice
        # for one that was locked (`_keep_record`).
        _git("-C", str(clone), "worktree", "add", "--quiet", "-f", "-f", "--detach", str(folder), _tip(clone))
        _keep_record(folder)
        return "made"
    if (folder / ".git").is_file():
        _reattach(source, clone, folder)
        _keep_record(folder)
    status = _git("-C", str(folder), "status", "--porcelain")
    if status.strip() or _try("-C", str(folder), "symbolic-ref", "-q", "HEAD") is not None:
        return "kept"
    _git("-C", str(folder), "checkout", "--quiet", "--detach", _tip(clone))
    return "moved"


def link_state(source: pathlib.Path, clone: pathlib.Path, folder: pathlib.Path) -> int:
    """Link into a new worktree what its clone holds and git ignores (installed packages, local
    settings): the runner's clone first, where setup made them, then the agent's own. Each is also
    added to info/exclude: a `dir/` ignore rule matches no link, so one would show as untracked."""
    linked: list[str] = []
    for root in (source, clone):
        out = _try("-C", str(root), "ls-files", "--others", "--ignored", "--exclude-standard", "--directory", "-z")
        for entry in (out or "").split("\0"):
            rel = entry.rstrip("/")
            if not rel or "\n" in rel or rel.startswith("/") or ".." in rel.split("/") or rel.split("/")[0] == ".git":
                continue
            dst = folder / rel
            if os.path.lexists(dst) or not dst.parent.is_dir() or not os.access(root / rel, os.R_OK):
                continue
            if len(linked) >= LINK_LIMIT:
                break
            dst.symlink_to(root / rel)
            linked.append(f"/{rel}")
    if linked:
        exclude = clone / ".git" / "info" / "exclude"
        have = exclude.read_text().splitlines() if exclude.exists() else []
        exclude.parent.mkdir(parents=True, exist_ok=True)
        with open(exclude, "a") as fh:
            fh.write("".join(f"{line}\n" for line in linked if line not in have))
    return len(linked)


def prepare(source: pathlib.Path, clone: pathlib.Path, folder: pathlib.Path, *, state: bool = False) -> dict:
    bring_up_to_date(source, clone)
    how = ready(source, clone, folder)
    if state and how == "made":
        link_state(source, clone, folder)
    head = "" if how == "plain" else (_try("-C", str(folder), "rev-parse", "HEAD") or "").strip()
    return {"folder": how, "commit": head}


def release(folder: pathlib.Path) -> dict:
    """Let a finished turn's worktree go when nothing in it could be lost: no uncommitted change,
    and HEAD detached or already on a remote branch. Only git's record of it goes here; the folder
    is the broker's to remove. -> {"kept": why it stays, or ""}."""
    if not (folder / ".git").exists():
        return {"kept": "it is not a git worktree"}
    if _git("-C", str(folder), "status", "--porcelain").strip():
        return {"kept": "it has uncommitted changes"}
    if (_try("-C", str(folder), "symbolic-ref", "-q", "HEAD") is not None
            and not (_try("-C", str(folder), "branch", "-r", "--contains", "HEAD") or "").strip()):
        return {"kept": "its branch has commits on no remote"}
    record = pathlib.Path(_git("-C", str(folder), "rev-parse", "--absolute-git-dir").strip())
    if record.parent.name == "worktrees":
        shutil.rmtree(record, ignore_errors=True)
    return {"kept": ""}


def main(argv: list[str]) -> int:
    try:
        if argv[:1] == ["prepare"] and len(argv) in (4, 5):
            out = prepare(*(pathlib.Path(p) for p in argv[1:4]), state=argv[4:] == ["--link-state"])
        elif argv[:1] == ["release"] and len(argv) == 2:
            out = release(pathlib.Path(argv[1]))
        else:
            print("usage: agent_git.py prepare <source> <clone> <folder> [--link-state] | release <folder>",
                  file=sys.stderr)
            return 2
    except (GitError, OSError) as exc:
        out = {"error": str(exc)[:300]}
    print(json.dumps(out))
    return 1 if "error" in out else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

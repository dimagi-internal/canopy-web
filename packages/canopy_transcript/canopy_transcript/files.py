"""Open a transcript in a folder its own session can write to.

On a cloud box a session runs as a user of its own, and the runner reads what it wrote: so what is in
a project's folder (`~/.claude/projects/<cwd, encoded>`) is that session's word. The path TO the
project's folder is the reader's and may hold links. Below it every step is opened from the one above
without following a link, and only a plain file is read, so a path that changes meanwhile still names
nothing outside the folder.
"""
from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import BinaryIO

#: Windows has neither; no session there runs as another user.
_BY_STEPS = hasattr(os, "O_NOFOLLOW") and os.open in os.supports_dir_fd


def _project_dir(path: Path) -> Path:
    """The project folder a transcript is in: `<project>/<session>.jsonl`, or a subagent's
    `<project>/<session>/subagents/<file>`."""
    return path.parents[2] if path.parent.name == "subagents" and len(path.parents) > 2 else path.parent


def open_plain(path: str | os.PathLike) -> BinaryIO:
    """The plain file at `path`, open for reading bytes. Raises OSError for anything else."""
    path = Path(path)
    if not _BY_STEPS:
        return open(path, "rb")
    top = _project_dir(path)
    *folders, leaf = path.relative_to(top).parts
    fd = os.open(top, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
    try:
        for flags, name in [*((os.O_DIRECTORY, f) for f in folders), (os.O_NONBLOCK, leaf)]:
            if name == "..":
                raise OSError(f"{path.name} is not in its project's folder")
            step = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC | flags, dir_fd=fd)
            os.close(fd)
            fd = step
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError(f"{path.name} is not a plain file")
        return open(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def is_plain(path: str | os.PathLike) -> bool:
    """Is there a plain file at `path` itself, not a link to one?"""
    try:
        return stat.S_ISREG(os.lstat(path).st_mode)
    except (OSError, ValueError):
        return False

"""Date every Python file by its content, so saved bytecode stays good across checkouts.

    python scripts/stable_mtimes.py . .venv

Python and pytest accept a `.pyc` only when it records its source's modification time and
size. A checkout dates every file "now", so CI compiled the whole suite again in every xdist
worker (about 25 s a job). With the time taken from the content, a file whose content is
unchanged has the time its bytecode recorded, and a changed one does not. CI only: on your
own machine the real times are more useful.
"""
from __future__ import annotations

import os
import sys
import zlib
from pathlib import Path


def date_by_content(root: str) -> int:
    count = 0
    for folder, dirs, names in os.walk(root):
        dirs[:] = [d for d in dirs if d not in {"node_modules", ".git", "__pycache__"} and not (
            d == ".venv" and folder == root)]
        for name in names:
            if name.endswith(".py"):
                path = os.path.join(folder, name)
                # Under 2**31: a .pyc keeps 32 bits of the time.
                stamp = zlib.crc32(Path(path).read_bytes()) >> 1
                os.utime(path, (stamp, stamp))
                count += 1
    return count


if __name__ == "__main__":
    print(sum(date_by_content(root) for root in sys.argv[1:]), "files dated by content")

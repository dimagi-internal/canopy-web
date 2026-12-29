"""Read JSONL transcript records, best-effort."""
from __future__ import annotations

import json
import os

from .files import open_plain


def read_records(path) -> list[dict]:
    """Every JSONL record in the transcript, best-effort (never raises).

    A record ends at a newline and nowhere else, as `TailReader` counts them.
    `str.splitlines` also breaks at U+2028, U+2029 and U+0085, which JSON leaves
    bare inside a string: the record holding one would be lost, every later record
    counted one too low, and its rows stored a second time beside the tailer's."""
    try:
        with open_plain(path) as f:
            text = f.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    out: list[dict] = []
    for line in text.split("\n"):
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except ValueError:
            continue
    return out


# How much of a transcript's tail is enough to see how the last turn ended.
# The records that answer that question are the final few, and a live ACE run's
# file is megabytes — reading the whole thing on every `Notification` would put
# a multi-megabyte read on the hot path of a hook that fires every idle minute.
TAIL_BYTES = 65_536


def read_tail_records(path, *, max_bytes: int = TAIL_BYTES) -> list[dict]:
    """The LAST records in a transcript, best-effort (never raises).

    The first line of the window is dropped whenever the file is bigger than the
    window, because a byte offset lands mid-line and a half-record parses as
    nothing at best and as something else at worst.
    """
    try:
        with open_plain(path) as f:
            size = os.fstat(f.fileno()).st_size
            if size > max_bytes:
                f.seek(size - max_bytes)
            blob = f.read()
    except OSError:
        return []
    text = blob.decode("utf-8", errors="replace")
    lines = text.split("\n")
    if size > max_bytes and lines:
        lines = lines[1:]
    out: list[dict] = []
    for line in lines:
        line = line.strip()
        if not line:
            continue
        try:
            record = json.loads(line)
        except ValueError:
            continue
        if isinstance(record, dict):
            out.append(record)
    return out

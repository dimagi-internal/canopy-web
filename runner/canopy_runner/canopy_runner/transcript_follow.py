"""A delivery verifier's reader that follows the session to a new transcript file.

The verifier watches the transcript a live session is writing, from just before our
message is typed. A session can move to a new file under it: emdash re-creates a task,
or the user runs /clear or resumes, and Claude Code then writes a new .jsonl with a
new session id. A reader pinned to the old file sees nothing more, and a message that
landed in the new one reads as lost.

`FollowingReader` re-resolves the session's transcript (throttled) and, when it names
a different file, reads that file too. From a file it follows it keeps only records
stamped at or after the send. Every chat prompt a session gets can carry the same text
(`/ace:turn --thread <id>`), so an older identical prompt in the new file must never
confirm this one.
"""

from __future__ import annotations

import datetime as dt
import logging
import os
import time
from typing import Callable

from .tail import TailReader

logger = logging.getLogger(__name__)

#: How often, at most, the reader asks where the session's transcript is now. The
#: lookup reads emdash's sqlite; the confirm loop polls far more often than this.
RERESOLVE_EVERY_S = 5.0


def _real(path) -> str:
    return os.path.realpath(os.fspath(path))


def _stamp(rec: dict) -> float | None:
    """A transcript record's own time (epoch seconds), or None without one."""
    raw = rec.get("timestamp")
    if not isinstance(raw, str) or not raw:
        return None
    try:
        return dt.datetime.fromisoformat(raw.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


class FollowingReader:
    """`read_new()` like a TailReader on the transcript the session had at the send,
    plus the records of any transcript it moves to after the send.

    `path` and `sent_at_size` stay those of the file watched at the send (the
    `undelivered` evidence compares against them); `followed` lists the files it moved
    to."""

    def __init__(self, path, reresolve: Callable[[], object], *,
                 clock: Callable[[], float] = time.time,
                 monotonic: Callable[[], float] = time.monotonic):
        self._first = TailReader(os.fspath(path))
        self._first.seek_end()
        self.path = self._first.path
        self.sent_at_size = self._first.offset
        self.reresolve = reresolve
        self.sent_at = clock()
        self._monotonic = monotonic
        self._next_look = monotonic() + RERESOLVE_EVERY_S
        self._others: dict[str, TailReader] = {}
        self.followed: list[str] = []

    @property
    def offset(self) -> int:
        return self._first.offset

    def _look_for_a_move(self) -> None:
        now = self._monotonic()
        if now < self._next_look:
            return
        self._next_look = now + RERESOLVE_EVERY_S
        try:
            current = self.reresolve()
        except Exception as exc:  # noqa: BLE001 — a failed lookup leaves the readers as they are
            logger.debug("could not re-resolve the transcript: %s", exc)
            return
        if current is None:
            return
        real = _real(current)
        if real == _real(self.path) or real in self._others:
            return
        logger.info("delivery verifier: the session moved to transcript %s; following it",
                    os.path.basename(real))
        self._others[real] = TailReader(real)   # offset 0: read it whole, filter by time
        self.followed.append(real)

    def read_new(self) -> list[dict]:
        records = self._first.read_new()
        self._look_for_a_move()
        for reader in self._others.values():
            for rec in reader.read_new():
                stamp = _stamp(rec)
                # `sent_at` is taken before typing. Unstamped records cannot be placed
                # after the send: left out.
                if stamp is not None and stamp >= self.sent_at:
                    records.append(rec)
        return records

"""The turns' finishes canopy-web has not taken yet, kept on disk until it does.

A finish that does not land leaves its turn running on canopy-web until the lease lapses, and the
sweep then marks finished work LOST. So one that failed for a reason that can pass (no connection,
a 5xx, a refused sign-in) is written beside the runner's state and sent again on later ticks, by
this process or the next one. Its turn stays in the heartbeat meanwhile, which renews its lease.
Each names the claim it ends (`claimed_at`), so a turn claimed again since is left alone. The cloud
runner does the same (`runner/ec2/cloud_runner.py`, `_retry_pending_finishes`).
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path

RETRY_BASE_SECONDS = 15.0
RETRY_MAX_SECONDS = 300.0
#: Given up on after this long, or when more than KEPT are waiting (the oldest goes first).
GIVE_UP_SECONDS = 24 * 3600.0
KEPT = 200

logger = logging.getLogger("canopy_runner")


def can_pass(exc) -> bool:
    """Whether the same finish may be taken later (`client.ClientError`)."""
    return exc.transient or exc.status in (401, 408, 429)


class FinishOutbox:
    def __init__(self, path: Path):
        self.path = Path(path)
        self._lock = threading.Lock()   # turns finish on threads of their own

    def _read(self) -> dict:
        try:
            doc = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        return {k: v for k, v in doc.items() if isinstance(v, dict)} if isinstance(doc, dict) else {}

    def _write(self, kept: dict) -> None:
        if not kept:
            self.path.unlink(missing_ok=True)
            return
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w", encoding="utf-8") as fh:
            json.dump(kept, fh)
        os.replace(tmp, self.path)

    def ids(self) -> list[str]:
        with self._lock:
            return sorted(self._read())

    def keep(self, turn_id: str, body: dict) -> bool:
        """Whether it is on disk now."""
        now = time.time()
        with self._lock:
            kept = self._read()
            kept[turn_id] = {"body": body, "first_at": now, "attempts": 1, "next_at": now + RETRY_BASE_SECONDS}
            for old in sorted(kept, key=lambda t: float(kept[t].get("first_at") or 0))[:-KEPT]:
                logger.warning("gave up on the finish of turn=%s: more than %d are waiting", old, KEPT)
                del kept[old]
            try:
                self._write(kept)
            except OSError as exc:
                logger.warning("could not keep the finish of turn=%s: %s", turn_id, exc)
                return False
        return True

    def retry(self, send, *, now: float | None = None) -> None:
        """Send what is due: `send(turn_id, body)`, raising `ClientError`. Stops at the first that
        fails again, since the rest would wait out the same timeout; its next try comes later."""
        from .client import ClientError

        now = time.time() if now is None else now
        with self._lock:
            due = {t: r for t, r in self._read().items() if float(r.get("next_at") or 0) <= now}
        for turn_id, rec in due.items():
            attempts, after, failed = int(rec.get("attempts") or 1) + 1, None, False
            try:
                send(turn_id, rec.get("body") or {})
                logger.info("finish of turn=%s delivered on attempt %d", turn_id, attempts)
            except ClientError as exc:
                failed = can_pass(exc)
                if not failed:
                    logger.warning("finish of turn=%s refused on attempt %d, not sent again: %s",
                                   turn_id, attempts, exc)
                elif now - float(rec.get("first_at") or now) >= GIVE_UP_SECONDS:
                    logger.warning("gave up on the finish of turn=%s after %d attempts: %s", turn_id, attempts, exc)
                else:
                    wait = min(RETRY_MAX_SECONDS, RETRY_BASE_SECONDS * 2 ** min(attempts - 1, 10))
                    after = {**rec, "attempts": attempts, "next_at": now + wait}
            with self._lock:
                kept = self._read()
                if kept.get(turn_id) == rec:     # else a later claim's finish was kept meanwhile
                    if after:
                        kept[turn_id] = after
                    else:
                        del kept[turn_id]
                    self._write(kept)
            if failed:
                return

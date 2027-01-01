"""How well transfers carried the work, across many sessions (`handoff.py` is one).

A transfer's outcome lives on its `SessionHandoff` row, and the per-session route
(`GET /{id}/handoffs`) shows one session's. Moving sessions off a box at scale
(draining it, rotating machines) needs the same answer for a box or the fleet: how
many moved, how many carried their work and restored it exactly, how long that took,
and which ones went wrong and why.

This module only counts. Who may see which transfer is the caller's question,
answered before rows reach here: the route hands in handoffs of sessions the caller
may read (`access.readable_sessions`), so a report never says more about a session
than its own `/handoffs` would.

Each transfer is read on its three steps, each on its own (`SessionHandoff`):

* **capture** — did the source pack? `packed`; still `packing`; or NO SNAPSHOT,
  bucketed by why (`no_snapshot_reason`). A transfer that `superseded` (the session
  moved again before it settled) carried nothing and is counted apart.
* **restore** — on the target: `verified` (`git status` matched), `mismatch`,
  `failed`, or still `pending`.
* **close** — on the source: `closed`, `pending` (waiting for a verified restore),
  `failed` (the runner tried and could not; it keeps retrying), `kept` (left open on
  purpose: it holds the only copy).

A transfer is a PROBLEM when any step lost or risked the work (`problems_of`): NO
SNAPSHOT for a reason other than design (a sensitive conversation, nothing open to
pack), a restore that did not verify or is stuck, a close that failed or was kept.
"""
from __future__ import annotations

import datetime as dt
import math

from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.utils import timezone

from apps.harness import sensitivity

from .models import SessionHandoff

#: A restore still pending this long after its transfer settled is stuck, not slow.
RESTORE_STUCK_AFTER = dt.timedelta(hours=1)
#: How many stopped runs in a row must have moved with nothing lost before stopping one only to
#: free a machine is worth its risk (docs/architecture/runner-fleets.md).
TRUSTED_AFTER = 50

#: Why a transfer went with NO SNAPSHOT. `sensitive`, `no_open_session`, `not_on_runner`
#: and `no_worktree` are by design; the rest lost a chance to carry the work.
NO_SNAPSHOT_REASONS = ("unreachable", "timed_out", "pack_failed", "sensitive",
                       "no_open_session", "not_on_runner", "no_worktree", "other")
#: The NO SNAPSHOT reasons that are not a problem: nothing was there, or canopy
#: must never hold it.
BY_DESIGN = frozenset({"sensitive", "no_open_session", "not_on_runner", "no_worktree"})

PROBLEM_KINDS = ("no_snapshot", "restore_mismatch", "restore_failed", "restore_stuck",
                 "close_failed", "kept_open")

#: What the report reads of a row: never the manifest or the brief.
FIELDS = ("id", "session", "session__workspace", "session__title", "session__metadata", "session__content_deleted_at",
          "source_runner", "source_runner__name", "target_runner", "target_runner__name",
          "source_session_key", "capture_status", "capture_note", "created_at", "settled_at", "turn", "parked_at",
          "restore_status", "restore_report", "restored_at",
          "close_status", "close_error", "closed_at", "carry_on")


def is_superseded(h: SessionHandoff) -> bool:
    """Settled without a turn: the session moved again first (`handoff.settle`)."""
    return h.settled_at is not None and h.turn_id is None and h.parked_at is None


def no_snapshot_reason(h: SessionHandoff) -> str:
    """Why `h` carried no snapshot, one of `NO_SNAPSHOT_REASONS`; "" when it did (or
    is still packing).

    `not_asked` has three causes (`handoff.why_not_capture`) and keeps only its
    sentence, so they are told apart by what the row says: a sensitive conversation
    is named in it; a source with no task to pack has no `source_session_key`."""
    status = h.capture_status
    if status in (SessionHandoff.CAPTURED, SessionHandoff.PENDING):
        return ""
    if status == SessionHandoff.UNREACHABLE:
        return "unreachable"
    if status == SessionHandoff.TIMED_OUT:
        return "timed_out"
    if status == SessionHandoff.FAILED:
        return "pack_failed"
    if status == SessionHandoff.NOTHING:
        return "no_worktree"
    if status == SessionHandoff.NOT_ASKED:
        note = h.capture_note or ""
        if "sensitive conversation" in note:
            return "sensitive"
        if not h.source_session_key:
            return "not_on_runner" if note.startswith("the session was not on any runner") \
                else "no_open_session"
    return "other"


def problems_of(h: SessionHandoff, now) -> list[str]:
    """The `PROBLEM_KINDS` this transfer has, in step order; [] when it went well
    (or is still under way and not yet late)."""
    out = []
    reason = no_snapshot_reason(h)
    if reason and reason not in BY_DESIGN and not is_superseded(h):
        out.append("no_snapshot")
    if h.restore_status == SessionHandoff.MISMATCH:
        out.append("restore_mismatch")
    elif h.restore_status == SessionHandoff.FAILED:
        out.append("restore_failed")
    elif (h.restore_status == SessionHandoff.PENDING and h.settled_at is not None
          and now - h.settled_at > RESTORE_STUCK_AFTER):
        out.append("restore_stuck")
    if h.close_status == SessionHandoff.PENDING and h.close_error:
        out.append("close_failed")
    elif h.close_status == SessionHandoff.KEPT:
        out.append("kept_open")
    return out


def stopped_moves(rows) -> dict:
    """How the moves of runs stopped part way went (`rows`, newest first, as (what `problems_of`
    said, the handoff)): how many, how many lost nothing, and how many of those in a row up to
    now. One lost nothing when its work was restored exactly, or there was none, and no
    scratch file stayed behind. One still under way is not counted."""
    out = {"total": 0, "whole": 0, "whole_in_a_row": 0, "trusted_after": TRUSTED_AFTER}
    unbroken = True
    for kinds, h in rows:
        if not h.carry_on or is_superseded(h):
            continue
        if not kinds and h.restore_status != SessionHandoff.RESTORED and h.capture_status != SessionHandoff.NOTHING:
            continue
        # No count at all: a runner that did not look at the scratch files, so nobody knows.
        whole = not kinds and (h.capture_status == SessionHandoff.NOTHING or str(h.scratch_left) == "0")
        out["total"] += 1
        out["whole"] += whole
        unbroken = unbroken and whole
        out["whole_in_a_row"] += unbroken
    return out


def reason_text(h: SessionHandoff, problems: list[str]) -> str:
    """What the rows say about each problem, in the runners' and canopy's own words."""
    parts = []
    if "no_snapshot" in problems and h.capture_note:
        parts.append(h.capture_note)
    if {"restore_mismatch", "restore_failed"} & set(problems):
        report = h.restore_report or {}
        said = report.get("error") or report.get("mismatch") or "no reason given"
        parts.append(f"restore: {said}")
    if "restore_stuck" in problems:
        parts.append("restore: no report from the target "
                     f"{int(RESTORE_STUCK_AFTER.total_seconds() // 3600)}h+ after the transfer settled")
    if {"close_failed", "kept_open"} & set(problems) and h.close_error:
        parts.append(h.close_error)
    return " | ".join(str(p) for p in parts)[:1000]


def _percentiles(seconds: list[float]) -> dict:
    """`count`, `median` and `p90` in seconds (nearest rank); None when empty."""
    if not seconds:
        return {"count": 0, "median_seconds": None, "p90_seconds": None}
    xs = sorted(seconds)

    def rank(q: float) -> float:
        return round(xs[max(0, math.ceil(q * len(xs)) - 1)], 1)

    return {"count": len(xs), "median_seconds": rank(0.5), "p90_seconds": rank(0.9)}


def _title(h: SessionHandoff) -> str:
    """The session's title, unless the session list itself would not show it: a
    sensitive conversation is listed by what it is, never what it says, and a
    person's deleted words stay deleted (`session_row.session_out`)."""
    s = h.session
    if s.content_deleted_at or sensitivity.is_sensitive(s):
        return ""
    return s.title or ""


def build(handoffs, *, now=None, problem_limit: int = 100) -> dict:
    """The report over `handoffs` (a `SessionHandoff` queryset the caller may read).

    Counts each step on its own, so the capture, restore and close totals each add
    up to `total`; times run from the ask (`created_at`) and leave out a transfer
    that never got there."""
    now = now or timezone.now()
    capture = {"packed": 0, "packing": 0, "no_snapshot": 0, "superseded": 0}
    no_snapshot = dict.fromkeys(NO_SNAPSHOT_REASONS, 0)
    restore = {"verified": 0, "mismatch": 0, "failed": 0, "pending": 0, "none": 0}
    close = {"closed": 0, "pending": 0, "failed": 0, "kept": 0, "none": 0}
    problem_counts = dict.fromkeys(PROBLEM_KINDS, 0)
    to_settled, to_restored, problems = [], [], []
    total = problem_total = 0
    stopped = []

    rows = (handoffs.select_related("session", "source_runner", "target_runner")
            .annotate(scratch_left=KeyTextTransform("left_count", KeyTransform("scratch", "manifest")))
            .only(*FIELDS).order_by("-created_at"))
    for h in rows.iterator(chunk_size=500):
        total += 1
        reason = no_snapshot_reason(h)
        if is_superseded(h):
            capture["superseded"] += 1
        elif h.capture_status == SessionHandoff.CAPTURED:
            capture["packed"] += 1
        elif h.capture_status == SessionHandoff.PENDING:
            capture["packing"] += 1
        else:
            capture["no_snapshot"] += 1
            no_snapshot[reason] += 1

        rs = h.restore_status
        restore[{SessionHandoff.RESTORED: "verified", SessionHandoff.MISMATCH: "mismatch",
                 SessionHandoff.FAILED: "failed", SessionHandoff.PENDING: "pending"}.get(rs, "none")] += 1
        cs = h.close_status
        if cs == SessionHandoff.PENDING:
            close["failed" if h.close_error else "pending"] += 1
        else:
            close[{SessionHandoff.CLOSED: "closed", SessionHandoff.KEPT: "kept"}.get(cs, "none")] += 1

        # An idle session is parked once packed, and settles a second time when somebody writes: how long
        # nobody wrote is no part of a transfer.
        if h.settled_at is not None and not is_superseded(h):
            to_settled.append(((h.parked_at or h.settled_at) - h.created_at).total_seconds())
        if rs == SessionHandoff.RESTORED and h.restored_at is not None:
            began = h.settled_at if h.parked_at and h.settled_at else h.created_at
            to_restored.append((h.restored_at - began).total_seconds())

        kinds = problems_of(h, now)
        stopped.append((kinds, h))
        if kinds:
            problem_total += 1
            for k in kinds:
                problem_counts[k] += 1
            if len(problems) < problem_limit:
                problems.append({
                    "handoff_id": str(h.id), "session_id": str(h.session_id),
                    "workspace": h.session.workspace_id,
                    "session_title": _title(h),
                    "source_runner": h.source_runner.name if h.source_runner_id else "",
                    "target_runner": h.target_runner.name if h.target_runner_id else "",
                    "created_at": h.created_at, "problems": kinds,
                    "capture_status": h.capture_status, "restore_status": rs,
                    "close_status": cs, "reason": reason_text(h, kinds),
                })

    return {
        "total": total, "capture": capture, "no_snapshot_reasons": no_snapshot,
        "restore": restore, "close": close,
        "time_to_settle": _percentiles(to_settled), "time_to_restore": _percentiles(to_restored),
        "stopped": stopped_moves(stopped),
        "problem_total": problem_total, "problem_counts": problem_counts,
        "problems": problems, "problems_truncated": problem_total > len(problems),
    }

"""Reporting the open emdash sessions this box can see.

The runner re-reports its WHOLE open-task set on a guaranteed cadence, because
the server treats that report as the liveness signal for a session: absence is a
direct observation rather than an inference. See SESSION_LIVE_WINDOW server-side."""
from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from pathlib import Path

from canopy_transcript import turn_ended_in_api_error, turn_ended_in_interrupt

from . import activity, claude_trust, emdash, hooks, startup_watch, transcript
from .client import Client
from .config import Config
from .tail import TailReader

logger = logging.getLogger("canopy_runner")


_last_session_report = 0.0

# Per-session incremental tail readers, keyed by emdash_task — the byte-offset change
# signal that makes the phone reflect live emdash activity (see _session_changed).
_tail_readers: dict[str, TailReader | None] = {}

# Task names deleted by a `close_session` control frame, waiting to ride the next
# report's `archived:` list.
#
# Queued rather than POSTed on its own because the report is WHOLESALE: the server
# reconciles `archived` against the open set in ONE call, and `now_keys` must win
# (emdash task names are not unique, so an open task must never be retired by a
# closed namesake — apps/harness/services.py). Sending the closing signal separately
# would throw that ordering away.
_PENDING_CLOSED: set[str] = set()


# Set when something happened that the server must learn about NOW even though no
# transcript grew — today, the outcome of a human's tap on a blocked agent's
# dialog. A blocked session is silent by definition, so the change-driven tick
# never fires for it and the answer would wait out the whole heartbeat window.
_REPORT_NOW = False


def request_report_now() -> None:
    """Make the next tick report, whatever the change-check says."""
    global _REPORT_NOW
    _REPORT_NOW = True


def request_close_report(task_name: str) -> None:
    """Queue a deleted task's name for the next report's closing signal, and make
    that report happen on the very next tick rather than at the next heartbeat.

    Without this the row would wait out SESSION_LIVE_WINDOW (3 min) on absence
    alone — the latency the relay design exists to avoid.
    """
    _PENDING_CLOSED.add(task_name)


def close_report_pending(task_name: str) -> bool:
    """Whether `task_name` was closed here and its report has not gone out yet."""
    return task_name in _PENDING_CLOSED


def session_changed(cfg: Config, sessions: list[dict]) -> bool:
    """True if any SHOWN session's transcript grew, or a new session appeared, since
    the last check. This is the LIVE signal — cheap (a byte-offset read of only the
    newly-appended bytes) and it catches assistant streaming too (transcript growth),
    not just user interaction (which is all last_interacted_at would catch)."""
    home = Path.home()
    claude_home = home / ".claude" / "projects"
    active: set[str] = set()
    changed = False
    for s in sessions[: cfg.session_tail_count]:  # only the sessions the phone shows
        task = s.get("emdash_task")
        if not task:
            continue
        active.add(task)
        first_sight = task not in _tail_readers
        tr = _tail_readers.get(task)
        if tr is None:  # unresolved (new session, or transcript not found yet) — (re)try
            path = transcript.resolve_transcript(
                s.get("project") or "", task, home=home, claude_home=claude_home,
                emdash_db=cfg.emdash_db,
            )
            tr = TailReader(str(path)) if path else None
            if tr is not None:
                tr.seek_end()  # stream only NEW activity from here, never the history
            _tail_readers[task] = tr
        if first_sight:
            changed = True  # a session newly appeared
        elif tr is not None and tr.read_new():
            changed = True  # its transcript grew
    for task in list(_tail_readers):  # drop readers for sessions that are gone
        if task not in active:
            _tail_readers.pop(task, None)
    return changed


@dataclass
class _Watch:
    """One task's engine-flag watch — see `annotate_engine_staleness`."""

    flag: str
    path: str
    baseline: int | None = None   # transcript bytes once settled; None = settling
    last_bytes: int = 0
    grew_at: float | None = None  # when THIS runner last saw the bytes grow


_ENGINE_FLAG: dict[str, _Watch] = {}

#: `agent_status` for a session emdash says is working and whose turn Escape ended.
#: Not emdash's word: this runner's correction of its flag.
INTERRUPTED = "interrupted"
#: A turn an API error ended (a usage limit, a 500): no `Stop` fires, so emdash's flag
#: stays "working" over an idle session. Not working, to the server.
ERRORED = "errored"

# How long after it last grew a session that has ALREADY proved its engine flag
# wrong keeps claiming to be running.
#
# This is a de-latch, not a liveness heuristic: without it, a session that woke up
# from a background hand-off, worked, and then genuinely finished would stay marked
# running forever, because the second `Stop` writes the SAME flag value ("completed")
# that is already there and so never re-settles the baseline.
#
# Deliberately longer than the server's own 120s fallback window: the only sessions
# that reach this line have been observed writing after their flag said they were
# done, so the expensive mistake here is calling a working session finished — the very
# bug this exists to fix — not leaving a badge up three minutes too long on one that
# has stopped. A subagent appends to its transcript on every tool call, so real
# delegated work clears this bar continuously.
STILL_WRITING_SECONDS = 180


def annotate_engine_staleness(
    cfg: Config, sessions: list[dict], *, now_fn=time.time
) -> None:
    """Mark, in place, the sessions whose emdash flag says "not working" while the
    session is demonstrably STILL WRITING.

    emdash derives `agent_status` from three Claude Code hooks: UserPromptSubmit ->
    working, Stop -> completed, Notification -> awaiting-input. Claude Code fires
    `Stop` whenever the MAIN LOOP's turn ends — and a turn that ends only to hand off
    to a background subagent ends exactly the same way. What wakes the loop back up is
    a task-notification, not a UserPromptSubmit, so no `start` hook ever fires again:
    from the first background dispatch onward the flag is pinned at "completed" for
    the rest of the session. The server trusts a non-blank flag outright (it is
    normally the BETTER signal — see is_session_running), so a churning session reads
    as finished.

    Example: a background Agent is dispatched, wakes up twice and the transcript keeps
    growing — emdash says "completed" and the API says running=False the whole time. The control case is fine and must
    stay fine: through a 200-second SILENT foreground tool call the flag correctly held
    "working", so this only ever looks at flags that already claim the session stopped.

    The discriminator is not recency — a real turn end is recent too — but writes that
    land AFTER the flag went non-working, measured as transcript BYTES (a touch that
    moves the mtime is not a write; see `transcript.activity_bytes`). The baseline is snapshotted one tick LATER
    than the flag change, so the turn's own closing write is inside the baseline rather
    than mistaken for new work.

    The writes can only ever say "still running". A blank flag is left alone (the
    server has its own fallback for those).

    A `working` flag is wrong one way, and the transcript says so outright: Escape
    fires no `Stop`, so the flag stays "working" over a stopped agent until the next
    prompt ends. A session whose conversation ends in the interrupt marker is reported
    INTERRUPTED instead, which the server reads as not running. A background agent
    that outlives the stop reads as stopped until it wakes the main loop; its new
    record ends the marker's hold. An API error (a usage limit, a 500) is the other
    ending with no `Stop`; it is reported ERRORED, likewise not running.
    """
    home = Path.home()
    claude_home = home / ".claude" / "projects"
    live: set[str] = set()
    for s in sessions[: cfg.session_tail_count]:
        task = s.get("emdash_task")
        if not task:
            continue
        live.add(task)
        status = str(s.get("agent_status") or "").strip()
        if not status:
            _ENGINE_FLAG.pop(task, None)  # nothing to second-guess
            continue
        try:
            path = transcript.resolve_transcript(
                s.get("project") or "", task, home=home, claude_home=claude_home,
                emdash_db=cfg.emdash_db,
            )
        except Exception:  # noqa: BLE001 — a fragile half must not cost us the report
            path = None
        if status == emdash.WORKING:
            _ENGINE_FLAG.pop(task, None)
            if path is not None and turn_ended_in_interrupt(path):
                s["agent_status"] = INTERRUPTED
            elif path is not None and turn_ended_in_api_error({"transcript_path": str(path)}):
                s["agent_status"] = ERRORED
            continue
        size = transcript.activity_bytes(path)
        now = now_fn()
        w = _ENGINE_FLAG.get(task)
        if w is None or w.flag != status or w.path != str(path):
            # New flag value (or a different transcript): settle one tick.
            _ENGINE_FLAG[task] = _Watch(flag=status, path=str(path), last_bytes=size)
            continue
        if w.baseline is None:
            w.baseline = w.last_bytes = size  # settled — this is the mark
            continue
        # Growth is timed by THIS runner's clock when it sees it, never by the
        # file's mtime: the mtime moves without a single new record (see
        # transcript.activity_bytes), and that is what kept idle sessions badged.
        if size > w.last_bytes:
            w.grew_at = now
        w.last_bytes = size
        if size > w.baseline and w.grew_at is not None and now - w.grew_at <= STILL_WRITING_SECONDS:
            s["agent_status_stale"] = True
    for task in list(_ENGINE_FLAG):  # forget sessions that are gone
        if task not in live:
            _ENGINE_FLAG.pop(task, None)


def reported_projects(cfg: Config) -> list[str] | None:
    """The repos this box can drive, for the heartbeat to report — or None if we
    could not tell this tick.

    `capabilities["projects"]` is the allowlist `claim_next_turn` matches repo
    turns against. The box answers for itself, every tick, so the list cannot
    drift (a list typed by a human at pairing would go stale, and a turn at `canopy`
    would sit QUEUED forever while the repo sat in emdash's own projects table).

    None is NOT []. None means "unreadable — leave the server's list alone"; []
    means "I genuinely have none" and empties it. Collapsing the two would let one
    unreadable emdash DB blank the list and make every repo turn on this runner
    unclaimable — the same shape as the drift that once blanked the supervisor by
    reporting zero sessions, with more of the fleet behind it.

    Only what the session runtime can open: emdash opens any project it holds, while the
    runtimes that make their own worktrees need its checkout on disk (`desktop.project_repo`).
    A project reported without one is claimed, fails, and is claimed here again until its
    retries run out, while another runner could have served it.
    """
    from . import desktop

    held = emdash.list_projects if desktop.current() == desktop.EMDASH else emdash.list_checkouts
    try:
        return sorted(set(held(cfg.emdash_db)) | set(desktop.local_projects(cfg)))
    except emdash.EmdashReadError:
        # WARNING, not debug: the silent-degradation class verify-emdash exists
        # for. Omitting the field is safe; omitting it *quietly* is how a routing
        # outage ends up with no breadcrumb.
        logger.warning(
            "emdash project read FAILED — omitting the project report so the server keeps "
            "the list it already has. Run `canopy-runner verify-emdash` to check for "
            "schema drift.",
            exc_info=True,
        )
        return None
    except Exception:  # noqa: BLE001
        logger.debug("project list failed (non-fatal, omitting)", exc_info=True)
        return None


def _has_transcript(cfg: Config, project: str, task: str) -> bool:
    """Whether Claude Code has started writing this session's transcript."""
    home = Path.home()
    return transcript.resolve_transcript(
        project, task, home=home, claude_home=home / ".claude" / "projects",
        emdash_db=cfg.emdash_db,
    ) is not None


def _untrusted_root(cfg: Config, project: str, task: str) -> str | None:
    """The repository a stalled session's worktree belongs to, when Claude Code has
    not been told to trust it; None when it has, or when that cannot be told.

    emdash names the worktree (`conversations.cwd`, written before Claude Code
    starts); git names its main checkout, which is where Claude Code keys repository
    trust (see claude_trust). No answer is no button, never a guess."""
    cwd = emdash.task_worktree(cfg.emdash_db, project, task) if cfg.emdash_db else None
    root = claude_trust.main_checkout(cwd) if cwd else None
    if root is None or claude_trust.is_trusted(root):
        return None
    return root


def maybe_report_sessions(cfg: Config, client: Client, now_fn=time.monotonic) -> None:
    """Report the open emdash sessions the phone can continue. CHANGE-DRIVEN: reports
    the instant a shown session's transcript grows (so the phone reflects live emdash
    activity within a poll tick), plus a heartbeat every session_report_seconds so a
    freshly-connected phone gets state. The cheap change-check runs every tick; the
    expensive recent-tail read + POST only on a real change or the heartbeat. A sqlite
    read of emdash's DB (runs even while CDP is down); best-effort — never stops a tick."""
    global _last_session_report
    try:
        sessions = emdash.list_open_sessions(cfg.emdash_db, cfg.session_report_limit)
    except emdash.EmdashReadError:
        # WARNING, not debug: this is the silent-degradation class verify-emdash
        # exists for. Skip the report entirely — an empty one would clear every
        # RunnerBinding server-side, which is the opposite of what we observed.
        logger.warning(
            "emdash session read FAILED — skipping this report so the server keeps the "
            "sessions it already knows. Run `canopy-runner verify-emdash` to check for "
            "schema drift.",
            exc_info=True,
        )
        return
    except Exception:  # noqa: BLE001
        logger.debug("session list failed (non-fatal)", exc_info=True)
        return
    # Every tick, not just reporting ones: the baseline this keeps is a
    # tick-over-tick comparison, so skipping ticks would coarsen it.
    try:
        annotate_engine_staleness(cfg, sessions)
    except Exception:  # noqa: BLE001
        logger.debug("engine-staleness annotation failed (non-fatal)", exc_info=True)
    # Claude desktop sessions (desktop.py) are this box's sessions too. Left out,
    # canopy-web reads them as stale and lists them archived. Added after the
    # emdash-only staleness annotation, and read fail-soft: a bad desktop index
    # must never cost the emdash report.
    # `complete` speaks for the EMDASH read (its limit, its truncation); the desktop
    # index is always read whole, so it must not tip that verdict.
    emdash_complete = len(sessions) < cfg.session_report_limit
    try:
        from . import desktop

        sessions = sessions + desktop.open_sessions(cfg)
    except Exception:  # noqa: BLE001
        logger.warning("desktop session read failed; reporting emdash sessions only", exc_info=True)
    # Only the repos canopy works in for this box's owner (`report_projects` on the
    # heartbeat reply; canopy-web `ProjectOptIn`). Filtered BEFORE any tail or
    # dialog is read, so nothing from a plain-Claude-Code repo leaves the box.
    from . import server_status

    wanted = server_status.report_projects()
    if wanted is not None:
        sessions = [s for s in sessions if (s.get("project") or "") in wanted]
    global _REPORT_NOW
    grew = session_changed(cfg, sessions)
    if grew:
        activity.note()  # live work in a session: keep the normal cadence
    changed = grew or bool(_PENDING_CLOSED) or _REPORT_NOW
    _REPORT_NOW = False
    heartbeat = now_fn() - _last_session_report >= cfg.session_report_seconds
    if not changed and not heartbeat:
        return
    _last_session_report = now_fn()
    # Read the closing signal only on a tick we're actually going to report on.
    # Fail-soft in the opposite direction to the open-session read: losing the
    # archived list must not cost us the report, so omit the field and carry on.
    try:
        archived = emdash.list_recently_archived_tasks(
            cfg.emdash_db, cfg.session_report_limit
        )
    except emdash.EmdashReadError:
        logger.debug("archived-task read failed (non-fatal, omitting)", exc_info=True)
        archived = []
    # Snapshot rather than read-then-clear: `_PENDING_CLOSED` is written from the
    # wake-listener thread (close.close_session) and this runs on the report-tick
    # thread. A name added while the POST below is in flight must survive — a
    # wholesale `.clear()` after the call would drop it on the floor with no
    # fallback (emdash has already deleted the task, so nothing rediscovers it).
    # Same discard-only-the-snapshot shape as cancel.py::CANCELLED_TURNS.
    closing = set(_PENDING_CLOSED)
    try:
        transcript.attach_recent_tail(
            sessions, count=cfg.session_tail_count, limit=cfg.session_tail_limit,
            emdash_db=cfg.emdash_db,
        )
        # The blocked-agent dialog, for EVERY reported session — the signal that
        # makes "the session stopped" answerable from a phone. Uncapped on
        # purpose (a waiting session sinks in an activity-ordered list, so a
        # top-K bound would hide the ones that have waited longest); see
        # `transcript.attach_pending_questions`.
        # Before attaching: a menu is persisted now, so it can outlive the emdash
        # task it describes. This report is the only thing that sees the whole
        # open set, which is what makes absence an observation rather than a
        # guess — the same property the server's liveness rule rests on.
        hooks.prune_menus(s.get("emdash_task") for s in sessions)
        transcript.attach_pending_questions(
            sessions, hook_menu_for=hooks.pending_hook_menu, emdash_db=cfg.emdash_db,
        )
        # Last, and only where nothing above found a question: a session canopy
        # created that has not started is stuck at a startup dialog, which neither
        # a hook nor a transcript can describe (see startup_watch).
        startup_watch.attach_stall_markers(
            sessions, has_transcript=lambda project, task: _has_transcript(cfg, project, task),
            trust_root=lambda project, task: _untrusted_root(cfg, project, task),
        )
        # Complete = not cut off by the limit. Only a complete report lets the
        # server read a task's absence as "closed" (emdash deletes closed tasks).
        client.report_sessions(cfg.runner_id, sessions, sorted(set(archived) | closing),
                               complete=emdash_complete)
        # Discard only the names this report actually carried (mutate in place —
        # `_PENDING_CLOSED -= closing` would rebind the name, making it local
        # under Python's scoping rules and shadowing the module-level set). A
        # dropped POST must not lose the closing signal — the next tick retries
        # it (this snapshot stays queued), and re-reporting an already-retired
        # name is a no-op server-side.
        _PENDING_CLOSED.difference_update(closing)
    except Exception:  # noqa: BLE001
        logger.debug("session report failed (non-fatal)", exc_info=True)


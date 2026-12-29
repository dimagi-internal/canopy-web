"""CDP execution — the sanctioned path (supersedes DB injection + app patching).

The runner owns the harness Turn *routing* lifecycle (start → done) and drives
emdash over CDP to either REUSE an existing session (continuity) or CREATE a fresh
one (rehydrating context from the durable SessionLink). The WORK then happens in
the visible, intervenable emdash session.

Session reuse is verify-before-reuse, in two steps with two different authorities:

1. The control plane proposes reuse only when THIS runner's macOS host owns the live
   session (emdash is per-macOS-account; see SessionLink).
2. emdash's OWN sqlite decides whether that session still exists — `emdash.task_state`,
   a pure read. The DOM cannot answer this: the sidebar is virtualized, so an off-screen
   task looks identical to a deleted one, and believing that duplicated live sessions.

Genuinely gone (archived/absent) → create + rehydrate. Present but undriveable → FAIL
the turn; a duplicate is worse than a retry, because it orphans the live context.
"""
from __future__ import annotations

import logging
import os
import pathlib
import re
import time
import types
from pathlib import Path

from . import (caller, cdp_control, chat_bridge, chat_key, delivery, dialog, emdash, hooks,
               native_permissions, page_site, readiness, scoped_token, session_naming, startup_watch, transcript)
from . import claude_trust, latency_marks, stored_agents, transfer, whois
from canopy_transcript.usage_limit import limit_at_transcript_end

from .client import ClientError
from .tail import TailReader
from .transcript_follow import FollowingReader

logger = logging.getLogger("canopy_runner.execute")


def _post_events_best_effort(client, turn_id: str, events: list[dict]) -> None:
    """Post informational status events WITHOUT letting them fail the turn.

    Only for the success tails, where the emdash session is already live and doing
    the work. There, a status event is pure narration: if the control plane is
    unreachable for it, the correct outcome is a quieter turn, not a turn reported
    as `failed` while its session runs on. `Client._call` already retries transient
    faults; this is what covers a fault that outlasts them.

    Deliberately NOT applied to the pre-launch call sites — before `create_task`
    nothing is running yet, so a control-plane failure there SHOULD fail the turn.
    """
    try:
        client.post_events(turn_id, events)
    except ClientError as exc:
        logger.warning("post_events failed for turn=%s after retries; the session is "
                       "live and the turn stands — %s", turn_id, exc)


def _target(turn: dict) -> str:
    """The emdash project to drive — an agent's slug or a repo's name. The CDP
    layer underneath takes a project name either way; this is the one place the
    two turn kinds converge."""
    return turn.get("agent_slug") or turn.get("project") or ""


def _thread_key(turn: dict) -> str:
    """The session-continuity key: which emdash session this turn continues.

    An explicit `thread_key`/`thread_id` in the origin_ref means CONTINUE the same
    session across turns — the phone's persistent per-target thread, a "continue this
    session" dispatch. With neither, the turn is a self-contained unit of work (a cron
    fire, a board turn) and must open its OWN fresh session, so we key it on the turn's
    unique id. The old `{agent}:main` fallback was a shared sink: every keyless turn —
    all of an agent's cron fires, every board dispatch — resolved to it and reused one
    ever-growing session (the `{agent}-cron-main-…` task). Continuity is opt-in; keyless
    is fresh-per-turn."""
    ref = turn.get("origin_ref") or {}
    explicit = ref.get("thread_key") or ref.get("thread_id")
    # A caller's turn never shares a session with an admin's (see caller.py).
    return session_naming.restricted_key(turn, explicit or f"{_target(turn)}:{turn.get('id') or ''}")


def _preview(line: str, n: int = 120) -> str:
    """Truncate a composer line for the log/event trail. It is the human's own
    half-typed words, so it is bounded rather than dropped — enough to recognise
    what blocked a send, not the whole thought."""
    s = (line or "").strip()
    return s if len(s) <= n else s[: n - 1] + "…"


def _task_name(agent: str, turn: dict) -> str:
    """The emdash task name for this turn — see `session_naming` for the format.

    Kept as a named seam rather than inlining the call: the two create sites below
    must never name the same turn differently, and this is where `_thread_key`'s
    definition and the naming module's copy of it are held together.
    """
    return session_naming.build_task_name(agent, turn)


def _confine(client, turn: dict, task: str) -> bool:
    """For a caller's turn, write `task`'s profile BEFORE anything is sent to it.

    Returns False — and fails the turn, saying why — when it cannot be confined:
    a caller's turn must never run in the full profile because a file or a name
    was not what it should be. A full-profile turn is untouched (True).
    """
    if caller.confined_profile(turn) is None:
        # Not confined — but a colleague's full-profile turn still reads canopy as
        # THEM (scoped_token), and a reused task must not keep the last one's.
        try:
            scoped_token.write(turn, task=task)
            return True
        except scoped_token.ScopedTokenError as exc:
            logger.error("turn=%s NOT run — %s", turn.get("id"), exc)
            client.fail_turn(turn["id"], f"turn not run: {exc}")
            return False
    try:
        caller.write_profile(task, turn)
        return True
    except caller.ProfileError as exc:
        logger.error("caller turn=%s NOT run — cannot confine session %r: %s",
                     turn.get("id"), task, exc)
        client.fail_turn(turn["id"], f"a caller's turn was not run: {exc}")
        return False


def _trust_stored_checkout(turn: dict) -> None:
    """Before a caller's session is created in a STORED agent's checkout, record Claude
    Code's trust for that checkout, so the confined profile's own allow rules apply
    instead of stopping the session on the "This folder pre-approves N tool
    permissions" dialog (claude_trust). Best-effort: without it the native layer is
    written deny-only, and profile_guard confines the session either way."""
    if caller.confined_profile(turn) is None or not stored_agents.is_stored(turn):
        return
    path = str(stored_agents.agent_dir(turn.get("agent_slug") or ""))
    if not claude_trust.trust_stored_checkout(path):
        logger.warning("caller turn=%s: could not record Claude Code trust for %s",
                       turn.get("id"), path)


#: How long to wait for emdash to record a NEW session's worktree before giving up
#: on the native layer for it (profile_guard still confines it either way).
NATIVE_WAIT_SECONDS = 10.0


def _native_confine(cfg, client, turn: dict, task: str) -> bool:
    """The SECOND layer for a caller's session: Claude Code's own permission rules,
    written into the session worktree's `.claude/settings.json` (native_permissions).

    Best-effort by design, unlike `_confine`: `profile_guard` is the fail-closed layer
    and has already been armed, so a worktree emdash cannot name costs a layer of
    defence, not the turn. Loud when it happens — a missing second layer should be
    visible, not discovered. Returns whether it was written.
    """
    cap = caller.confined_profile(turn)
    if cap is None or not task:
        return False
    target = _target(turn)
    deadline = time.monotonic() + NATIVE_WAIT_SECONDS
    worktree = emdash.task_worktree(cfg.emdash_db, target, task)
    while worktree is None and os.path.exists(cfg.emdash_db) and time.monotonic() < deadline:
        time.sleep(0.5)
        worktree = emdash.task_worktree(cfg.emdash_db, target, task)
    written = False
    detail = ""
    allow = True
    # emdash names the worktree dir after the task (`emdash-<task>-<suffix>` or
    # `<task>-<suffix>`); anything else is not this session's, and settings written
    # into the wrong directory would confine — or fail to confine — the wrong one.
    if worktree is None:
        detail = "emdash did not name the session's worktree"
    elif task not in os.path.basename(os.path.normpath(worktree)):
        detail = f"worktree {worktree!r} is not named for {task!r}"
    else:
        # Allow rules in an untrusted repository are dropped by Claude Code after a
        # startup dialog no one is there to answer; leave them out (claude_trust).
        allow = claude_trust.allow_rules_apply(worktree)
        if not allow:
            logger.warning("caller turn=%s: %r is in a repository Claude Code does not trust; "
                           "native layer written deny-only", turn.get("id"), worktree)
        try:
            native_permissions.confine_worktree(
                cap, worktree, caller_path=str(caller.CALLER_ROOT / f"{turn.get('id')}.json"),
                thread_id=caller.thread_id(turn), allow_rules=allow)
            written = True
        except OSError as exc:
            detail = f"could not write settings: {exc}"
    if not written:
        logger.warning("caller turn=%s: native permission layer NOT written for %r (%s) — "
                       "profile_guard alone confines it", turn.get("id"), task, detail)
    _post_events_best_effort(client, turn["id"], [{"kind": "status", "payload": {
        "status": "native_permissions", "task": task, "written": written,
        **({} if allow else {"allow_rules": "omitted: repository not trusted"}),
        **({"detail": detail[:200]} if detail else {})}}])
    return written


def _deliver_to_existing(cfg, client, runner_id, turn, task, state, work_prompt, envelope=None):
    """Deliver a turn into the linked LIVE emdash session `task`.

    Returns a terminal action string (``reused:`` / ``failed:`` / ``deferred:``) when the
    turn is fully handled, or ``None`` to tell the caller to route to a NEW session
    (reuse fell back, or the human/timeout chose a fresh session on a collision).

    The collision case: `open_and_send` finds unsent text already in the prompt (the
    human's keystrokes leaked in when emdash switched to this task) and returns without
    clobbering it. We ask the human via a native dialog:
      Clear & send → kill the line, send here (``reused:``)
      New session  → leave it, create fresh (return ``None`` → caller creates)
      Cancel       → deliver nothing, requeue the turn (``deferred:``)
      timeout/no-GUI → treated as New session (non-destructive default).
    """
    turn_id = turn["id"]
    agent = _target(turn)
    thread_key = _thread_key(turn)

    # Who is asking, for the plugin's UserPromptSubmit hook — BEFORE the text lands.
    caller.write_pending(task, turn, envelope)
    if _already_typed(client, turn_id, task):
        caller.clear_pending(task)
        return f"failed:{turn_id}"
    verifier = _open_verifier(agent, task, cfg)
    try:
        res = cdp_control.open_and_send(task, work_prompt, port=cfg.cdp_port, project=agent)
    except cdp_control.CDPError as exc:
        caller.clear_pending(task)
        if state == "unknown" and "TASK_NOT_FOUND" in str(exc):
            # Degraded: emdash's DB was unreadable, so CDP's verdict is all we have.
            # Loud, because reuse is running blind until the db path is fixed.
            logger.warning("reuse: emdash DB unreadable — trusting CDP's TASK_NOT_FOUND "
                           "for '%s' (agent=%s); fix the db path to make reuse deterministic",
                           task, agent)
            client.post_events(turn_id, [{"kind": "status",
                "payload": {"status": "reuse_task_gone", "task": task, "task_state": state}}])
            return None                         # create + rehydrate
        # The task EXISTS (sqlite says so) but we couldn't drive it. Creating a fresh
        # session here would DUPLICATE the live one and orphan its context — the bug that
        # spawned two Hal sessions. Fail the turn instead (it retries); never duplicate.
        logger.error("reuse FAILED on '%s' which emdash's DB says is %s (agent=%s): %s "
                     "— NOT creating a duplicate; failing the turn for retry",
                     task, state, agent, str(exc)[:200])
        client.post_events(turn_id, [{"kind": "error",
            "payload": {"status": "reuse_send_failed", "task": task,
                        "task_state": state, "detail": str(exc)[:300]}}])
        _note = (f"reuse failed on existing session '{task}' ({state} per emdash's DB) "
                 f"— not spawning a duplicate; retry")
        readiness.mark_failed(cfg, _note)
        client.fail_turn(turn_id, _note)
        return f"failed:{turn_id}"

    if res.get("action") == "collision":
        line = res.get("line", "")
        choice = dialog.collision_choice(task, line)
        # Log the LINE, not just the choice. Without it a collision is unfalsifiable
        # after the fact — a real half-typed thought and a misread ghost suggestion
        # produce identical log entries, which is how the dim-suggestion misread ran
        # unnoticed (see cdp/emdash_control.mjs, readComposer `typed`).
        logger.info("collision on '%s' (turn=%s): unsent text in prompt %r — human chose %r",
                    task, turn_id, _preview(line), choice)
        client.post_events(turn_id, [{"kind": "status",
            "payload": {"status": "collision", "task": task, "choice": choice,
                        "line": _preview(line), **_late_collision_fields(res)}}])
        if choice == dialog.NEW:
            caller.clear_pending(task)
            return None                         # leave the prompt untouched; create fresh
        if choice == dialog.CANCEL:
            caller.clear_pending(task)
            _note = f"collision on session '{task}': cancelled by human; will retry"
            readiness.mark_ok(cfg)              # not a runner fault — a human deferral
            client.fail_turn(turn_id, _note)
            return f"deferred:{turn_id}"
        # CLEAR & send: kill the leaked text, then send into the same session.
        try:
            cdp_control.open_and_send(task, work_prompt, clear_first=True, port=cfg.cdp_port,
                                      project=agent)
        except cdp_control.CDPError as exc:
            caller.clear_pending(task)
            logger.error("collision clear-and-send failed on '%s': %s", task, str(exc)[:200])
            _note = f"collision clear-and-send failed on '{task}'; retry"
            readiness.mark_failed(cfg, _note)
            client.fail_turn(turn_id, _note)
            return f"failed:{turn_id}"
        # fall through to the shared success tail below

    # `sent` means the keystrokes went out, not that the session took them. Never
    # retype blind: a message that lands late would then arrive twice. The only
    # retype is `_recover_delivery`'s, into a composer it has just seen empty.
    _TYPED_TURNS[turn_id] = time.monotonic()
    _snapshot_after_send(client, turn_id, task, port=cfg.cdp_port, project=agent,
                         sent=res)
    reason = _undelivered(client, turn_id, task, verifier, work_prompt,
                          port=cfg.cdp_port, project=agent)
    if reason:
        caller.clear_pending(task)
        _fail_typed(client, turn_id, task, reason)
        return f"failed:{turn_id}"

    # Delivered — either the empty-line fast path, or a cleared-then-sent collision.
    logger.info("REUSE  turn=%s agent=%s thread=%s -> existing session '%s' (no new claude session) %s",
                turn_id, agent, thread_key, task, whois.brief(turn))
    _post_events_best_effort(client, turn_id, [{"kind": "status",
        "payload": {"status": "reused_session", "task": task, "thread_key": thread_key}}])
    client.record_session(runner_id, turn.get("agent_slug") or "", thread_key,
                          project=turn.get("project") or "",
                          workspace=turn.get("workspace_slug") or "", emdash_task_id=task)
    readiness.mark_ok(cfg)
    client.finish(turn_id, note=f"delivered to existing session '{task}'",
                  emdash_task_id=task)
    return f"reused:{turn_id}"


def _open_verifier(target: str, task: str, cfg):
    """A reader on the live session's transcript, positioned at its CURRENT end —
    taken BEFORE typing, so whatever the send produces is what it reads next. None
    when the transcript can't be resolved: delivery is then unverifiable, and the
    send proceeds as it always has rather than failing turns on a lookup miss."""
    path = _resolve_transcript_path(target, task, emdash_db=getattr(cfg, "emdash_db", None))
    if path is None:
        return None
    # Follows the session to a new transcript file (a re-created task, /clear, a
    # resume), so a message that lands there is not read as lost.
    return FollowingReader(path, lambda: _resolve_transcript_path(
        target, task, emdash_db=getattr(cfg, "emdash_db", None)))


def _transcript_evidence(verifier) -> dict:
    """What the `undelivered` event carries about the transcript the verifier watched,
    so `landed=no` can be told apart from "the runner watched the wrong file":

      transcript_grew_bytes    how much the watched file grew since just before the
                               send. 0 while the session ran for minutes means Claude
                               Code was writing somewhere else.
      transcript_still_current whether resolving the session's transcript now gives
                               the same file. False means the session moved to a new
                               transcript (a re-created task, /clear, a resume).
      followed                 how many new transcript files the verifier followed the
                               session to (and read for our message) after the send.

    Best-effort and content-free: sizes and a yes/no, never a line. Never raises."""
    out: dict = {}
    path = getattr(verifier, "path", None)
    start = getattr(verifier, "sent_at_size", None)
    if path and isinstance(start, int):
        try:
            out["transcript_grew_bytes"] = max(0, os.path.getsize(path) - start)
        except OSError:
            out["transcript_grew_bytes"] = -1
    followed = getattr(verifier, "followed", None)
    if isinstance(followed, list):
        out["followed"] = len(followed)
    reresolve = getattr(verifier, "reresolve", None)
    if path and callable(reresolve):
        try:
            now = reresolve()
            out["transcript_still_current"] = (
                None if now is None else os.path.realpath(str(now)) == os.path.realpath(path))
        except Exception as exc:  # noqa: BLE001 — evidence only
            logger.debug("could not re-resolve the transcript: %s", exc)
    return out


#: One plain sentence per way recovery can give up, appended to the note. Plain
#: (unquoted, no ids) on purpose: auto_debug fingerprints the normalized note, and
#: quoted text and ids are normalized away. One shared note would hide
#: different causes in ONE failure investigation (a lost Enter, a notification
#: racing the send, a lone "?", a covered composer), so each fix "did not hold"
#: for a cause it was never about. Distinct sentences make
#: distinct investigations.
_NOT_RECEIVED_CAUSES = {
    "composer_not_visible": "When the runner looked again, the session was showing something "
                            "other than its input box (a menu, a dialog or a scrolled view), "
                            "so it left it alone.",
    "session_busy_timeout": "The session stayed busy for minutes afterwards, so the runner could "
                            "not tell whether your message was queued or lost.",
    "composer_holds_other_text": "The session's input box held other text, so the runner did "
                                 "not press Enter on it.",
    "pasted_text_on_screen": "A pasted block on screen might be your message, so the runner did "
                             "not type it again.",
    "unreadable": "The runner could not read the session's screen to check.",
    "collision_on_retype": "Someone started typing in the session while the runner was retrying.",
    "failed": "The runner's retry could not be sent.",
    "retries_exhausted": "The runner sent it again and it still did not show up.",
}


def _not_received_note(task: str, reason: str = "") -> str:
    """What the HUMAN reads (relayed into Slack / the chat UI as the failure) when
    the keystrokes went out but the transcript never showed them arriving.

    It must NOT say "not delivered" or "send it again". The keystrokes DID go out;
    all the runner knows is that it could not see them land. Asserting a
    loss and asking for a resend is wrong when the message did arrive (for
    instance in a same-named session of another project). A false
    "lost" costs a duplicate; so say what is known and send the human to look."""
    return (
        f"Couldn't confirm your message was delivered. It was typed into the emdash "
        f"session \"{task}\", but it hasn't shown up in that session's transcript, so it "
        f"may or may not have arrived. Check the session before sending it again, so it "
        f"doesn't land twice."
        + (f" {_NOT_RECEIVED_CAUSES[reason]}" if reason in _NOT_RECEIVED_CAUSES else "")
    )


# turn id -> when its message was typed into a live session. A turn whose keystrokes
# went out is NEVER typed again, whatever the server does with it: a requeue, a
# lease-expiry reclaim, or an older server that requeues a failure with no session
# key. Otherwise a turn is typed repeatedly: each unconfirmed send
# fails sessionless, the server requeued it as a "non-attempt", and this runner
# claimed and retyped it. In memory is enough — those re-claims come within seconds.
_TYPED_TURNS: dict[str, float] = {}
TYPED_TURN_TTL = 6 * 3600.0

# turn id -> (emdash task, when) for every session this runner CREATED for a turn.
# Creating a session delivers the turn's prompt, so a turn that has one is never
# created again: a crash after the create would fail the turn with no session key,
# the server would requeue it as a non-attempt, and the re-claim would make a
# SECOND session with the same prompt in it. `main._claim_and_execute` reads this to fail a crash terminally.
_CREATED_TURNS: dict[str, tuple[str, float]] = {}


def created_task(turn_id: str) -> str:
    """The emdash task this runner created for `turn_id`, or ""."""
    now = time.monotonic()
    for key, (_, when) in list(_CREATED_TURNS.items()):
        if now - when > TYPED_TURN_TTL:
            del _CREATED_TURNS[key]
    entry = _CREATED_TURNS.get(turn_id)
    return entry[0] if entry else ""


def forget_delivery(turn_ids) -> None:
    """These turns' messages reached a session that did nothing with them (the usage
    limit answered), so if canopy-web queues one again it is delivered again."""
    for turn_id in turn_ids:
        _TYPED_TURNS.pop(turn_id, None)
        _CREATED_TURNS.pop(turn_id, None)


def _note_created(turn_id: str, task: str) -> None:
    _CREATED_TURNS[turn_id] = (task, time.monotonic())


def _already_created(client, turn_id: str) -> bool:
    """True — and the turn is finished FAILED, naming its session — when this runner
    already created a session for this turn. The prompt is in that session; a second
    one would be a duplicate conversation doing the same work."""
    task = created_task(turn_id)
    if not task:
        return False
    logger.warning("turn=%s already has session '%s' — NOT creating another", turn_id, task)
    _post_events_best_effort(client, turn_id, [{"kind": "status",
        "payload": {"status": "not_recreated", "task": task}}])
    client.finish(turn_id, note=f"already started in session '{task}'; not started twice",
                  status="failed", emdash_task_id=task)
    return True


# record-session calls that failed AFTER their session was created, keyed by task:
# (args, kwargs, when). The session exists and the prompt is in it, so the turn goes
# on; the link is re-sent each tick (`retry_unrecorded`, ahead of the session report)
# until canopy takes it. Reporting first would file the task as a session of its own
# — the duplicate row this exists to prevent.
_UNRECORDED: dict[str, tuple[tuple, dict, float]] = {}
UNRECORDED_TTL = 3600.0


def _record_created(client, turn_id: str, task: str, *args, **kwargs) -> None:
    """`client.record_session(*args, **kwargs)` for a session that now exists; a
    failure is deferred to `retry_unrecorded`, never raised into the turn."""
    try:
        client.record_session(*args, **kwargs)
    except ClientError as exc:
        logger.warning("record-session failed for task=%s turn=%s (%s) — retrying next tick",
                       task, turn_id, str(exc)[:200])
        _UNRECORDED[task] = (args, kwargs, time.monotonic())
        _post_events_best_effort(client, turn_id, [{"kind": "status",
            "payload": {"status": "record_deferred", "task": task}}])


def retry_unrecorded(cfg, client) -> None:
    """Re-send each deferred record-session. Stops at the first transient failure
    (canopy is still having its moment); a 4xx or an hour of trying gives up."""
    now = time.monotonic()
    for task, (args, kwargs, when) in list(_UNRECORDED.items()):
        if now - when > UNRECORDED_TTL:
            del _UNRECORDED[task]
            logger.error("record-session for task=%s never succeeded; giving up", task)
            continue
        try:
            client.record_session(*args, **kwargs)
        except ClientError as exc:
            if exc.transient:
                logger.info("deferred record-session for task=%s still failing: %s",
                            task, str(exc)[:200])
                return
            del _UNRECORDED[task]
            logger.error("deferred record-session for task=%s refused: %s", task, str(exc)[:200])
            continue
        del _UNRECORDED[task]
        logger.info("deferred record-session for task=%s recorded", task)


def _already_typed(client, turn_id: str, task: str) -> bool:
    """True — and the turn is finished FAILED without typing — when this runner has
    already typed this turn's message once."""
    now = time.monotonic()
    for key, when in list(_TYPED_TURNS.items()):
        if now - when > TYPED_TURN_TTL:
            del _TYPED_TURNS[key]
    if turn_id not in _TYPED_TURNS:
        return False
    logger.warning("turn=%s was already typed into '%s' once — NOT retyping it", turn_id, task)
    _post_events_best_effort(client, turn_id, [{"kind": "status",
        "payload": {"status": "not_retyped", "task": task}}])
    _fail_typed(client, turn_id, task)
    return True


def _fail_typed(client, turn_id: str, task: str, reason: str = "") -> None:
    """Fail a turn whose message WAS typed into `task`, naming the session.

    The session key is the load-bearing part. The server treats a failed turn with
    no session key as proof nothing reached an agent and requeues it
    (services.finish_turn, MAX_SESSIONLESS_RETRIES) — true for a send that never
    happened, false here: the keystrokes went out. Reporting the session makes the
    failure terminal, so the message is typed at most once. `reason` is why
    recovery gave up, and picks the note's cause sentence."""
    client.finish(turn_id, note=_not_received_note(task, reason), status="failed",
                  emdash_task_id=task)


def _undelivered(client, turn_id: str, task: str, verifier, prompt: str, *,
                 port: int = 9222, project: str = "") -> str:
    """Why the send verifiably did NOT reach Claude Code (see delivery.py), after a
    bounded, duplicate-safe attempt to recover it (`_recover_delivery`) — or "" when
    it did (or cannot be checked).

    Posts the evidence either way it is not a clean confirmation, so a lost message
    is visible on the turn instead of looking exactly like a delivered one."""
    if verifier is None:
        _post_events_best_effort(client, turn_id, [{"kind": "status",
            "payload": {"status": "delivery_unverified", "task": task, "landed": "unknown"}}])
        return ""
    verdict = delivery.confirm(verifier, prompt)
    if verdict == delivery.CONFIRMED:
        return ""
    if verdict == delivery.UNMATCHED:
        logger.warning("delivery on '%s' (turn=%s): a prompt landed but did not match the "
                       "message text — treating as delivered", task, turn_id)
        _post_events_best_effort(client, turn_id, [{"kind": "status",
            "payload": {"status": "delivery_unmatched", "task": task, "landed": "yes"}}])
        return ""
    delivered, reason = _recover_delivery(client, turn_id, task, verifier, prompt,
                                          port=port, project=project)
    if delivered:
        return ""
    logger.warning("UNDELIVERED turn=%s task=%s: sent, but nothing reached the transcript "
                   "within %.0fs, and recovery could not deliver it", turn_id, task,
                   delivery.CONFIRM_TIMEOUT)
    # `landed` is this runner's verdict for the debugger, so it never has to read
    # the transcript (a debug turn that tries opens by trying, and a
    # chat turn's 404s by design). "no": the transcript was read throughout and the
    # message never reached it. "unknown": the session could not be read at all.
    _post_events_best_effort(client, turn_id, [{"kind": "status",
        "payload": {"status": "undelivered", "task": task, "reason": reason,
                    "landed": "unknown" if reason == "unreadable" else "no",
                    "waited_seconds": delivery.CONFIRM_TIMEOUT,
                    **_transcript_evidence(verifier)}}])
    return reason


#: Extra delivery attempts after a MISSING confirm, each one look + one action
#: (Enter, or a retype) + one re-confirm. Bounded twice over: by this, and by the
#: rule that nothing here ever types into a session that might hold the message.
RECOVERY_ATTEMPTS = 2
#: The re-confirm window after a recovery action. Shorter than the first one: a
#: prompt submitted into an idle session lands in a second or two, and the claim
#: loop is blocked while we wait.
RECOVERY_CONFIRM_TIMEOUT = 10.0
#: How long recovery waits for a BUSY session to go idle before looking again.
#: A chat message can be typed ~20s before a background-agent notification
#: starts a turn; at the look the composer is empty and Claude is running, so
#: recovery would leave it and the message would be lost. Busy is not a verdict, only "not yet": once
#: the session is idle its queue has drained into the transcript, so a message
#: still missing then was lost, and a retype cannot double it. Bounded because the
#: claim loop waits with us; past it we fail as before.
BUSY_WAIT_TIMEOUT = 180.0
BUSY_WAIT_POLL = 3.0
#: Look at the composer once right after the first send, as evidence of what it
#: held when Enter went out. Nothing decides on it; it is posted on the turn so the
#: next lost message shows whether the text was ever in the box.
SNAPSHOT_AFTER_SEND = True


def _snapshot_after_send(client, turn_id: str, task: str, *, port: int, project: str,
                         sent: dict | None = None) -> None:
    """Best-effort: post what the composer holds just after our Enter. Never raises.

    `sent` is the sidecar's open-send result; its `pre` is what the composer read
    BEFORE typing. It can read empty there while a human's draft sits in the
    composer, so it rides along here."""
    if not SNAPSHOT_AFTER_SEND:
        return
    try:
        state = cdp_control.read_composer(task, port=port, project=project)
    except Exception as exc:  # noqa: BLE001 — evidence only; never blocks delivery
        state = {"found": False, "error": str(exc)[:200]}
    _post_events_best_effort(client, turn_id, [{"kind": "status", "payload": {
        "status": "delivery_snapshot", "task": task, "found": bool(state.get("found")),
        "running": bool(state.get("running")), "line": _preview(state.get("typed") or ""),
        **_pre_send_fields(sent),
        **({"detail": state["error"]} if state.get("error") else {})}}])


def _late_collision_fields(res: dict) -> dict:
    """A collision the sidecar caught only at or after typing (composer_check.mjs):
    which look caught it, and whether our text was taken back off the human's draft."""
    if not res.get("when"):
        return {}
    return {"when": res["when"], "restored": bool(res.get("restored")),
            **_pre_send_fields(res)}


def _pre_send_fields(sent: dict | None) -> dict:
    """The sidecar's pre-type composer read, for an event payload ({} if absent)."""
    pre = (sent or {}).get("pre")
    if not isinstance(pre, dict):
        return {}
    return {"pre_found": bool(pre.get("found")), "pre_line": _preview(pre.get("typed") or "")}


def _await_idle(verifier, prompt: str, task: str, *, port: int, project: str,
                clock=time.monotonic, sleep=time.sleep):
    """Wait for a busy session to go idle, watching the transcript the whole time.

    Returns "landed" if a prompt reached the transcript meanwhile (the original was
    just queued behind the busy turn), the idle look's state dict once Claude stops
    running, or None if it is still busy (or unreadable) at the deadline."""
    deadline = clock() + BUSY_WAIT_TIMEOUT
    while clock() < deadline:
        sleep(BUSY_WAIT_POLL)
        if _landed(verifier, prompt):
            return "landed"
        try:
            state = cdp_control.read_composer(task, port=port, project=project)
        except cdp_control.CDPError:
            return None
        if state.get("found") and not state.get("running"):
            # One last transcript read: the drain that made it idle may have been ours.
            return "landed" if _landed(verifier, prompt) else state
    return None


def _landed(verifier, prompt: str) -> bool:
    """Has ANY prompt reached the transcript since the reader last looked? Same
    two-tier rule as `delivery.confirm` (an unmatched prompt counts — see there):
    a late-arriving original must stop a retype, whatever the TUI did to its text."""
    return delivery.classify(verifier.read_new(), prompt) is not None


#: LEAVE reasons whose look says nothing about what WAS on screen: with
#: composer_not_visible, the frame is what shows what covered the input box (the
#: claim-bounce path, `_blocking_dialog_note`, posts it too).
_SCREEN_TAIL_REASONS = frozenset({"composer_not_visible", "session_busy_timeout"})


def _post_screen_tail(client, turn_id: str, task: str, attempt: int, reason: str, *,
                      port: int, project: str) -> None:
    """Best-effort: post the bottom of the session's screen as evidence. Never raises."""
    try:
        screen = cdp_control.read_terminal(task, port=port, project=project)
    except Exception as exc:  # noqa: BLE001 — evidence only; never blocks the failure
        logger.debug("could not read the screen of %s: %s", task, exc)
        return
    _post_events_best_effort(client, turn_id, [{"kind": "status", "payload": {
        "status": "delivery_screen", "task": task, "attempt": attempt, "reason": reason,
        "screen_tail": _screen_tail(screen)}}])


def _recover_delivery(client, turn_id: str, task: str, verifier, prompt: str, *,
                      port: int, project: str) -> tuple[bool, str]:
    """After a MISSING confirm, try (boundedly) to get the message delivered without
    ever putting it into the session twice. (delivered, reason): delivered when it is
    now believed delivered; otherwise reason says why recovery gave up.

    The case: a Slack message typed into a live session while a person is using
    emdash. The keystrokes go out and nothing reaches the
    transcript in 20s, so the turn fails and the person was told to go and look.
    The two plausible causes are both recoverable, and both visible in the session:
    the text went somewhere else (a click stole focus between the sidecar's focus
    and its insert — the composer is empty), or the Enter was swallowed (our text is
    still sitting in the composer). So look at the session, and act only on what a
    look can prove — `delivery.recovery_action` holds the rules:

      composer holds our text  → press Enter (cannot send it twice)
      our text is on screen    → it was submitted; believe it, never retype
      composer empty, idle, no trace anywhere → retype (after one last transcript
                                 check, so a late original is never doubled)
      session busy             → wait (bounded) for idle, watching the transcript;
                                 then look again and apply these same rules
      anything else            → leave it; fail as before

    This runs inside the one claim of this turn. `_TYPED_TURNS` was set before the
    first send and is not touched, so a requeued or re-claimed turn is still never
    typed again (turn 22662f53) — a retype here is this claim's own, bounded, and
    only into a composer we have just seen empty.
    """
    for attempt in range(1, RECOVERY_ATTEMPTS + 1):
        if _landed(verifier, prompt):
            # The original arrived late — the 20s window was simply too short.
            _post_events_best_effort(client, turn_id, [{"kind": "status", "payload": {
                "status": "delivery_late", "task": task, "attempt": attempt, "landed": "yes"}}])
            return True, ""
        try:
            state = cdp_control.read_composer(task, port=port, project=project)
        except cdp_control.CDPError as exc:
            logger.warning("delivery recovery on '%s' (turn=%s): cannot read the session — "
                           "leaving it: %s", task, turn_id, str(exc)[:200])
            _post_events_best_effort(client, turn_id, [{"kind": "status", "payload": {
                "status": "delivery_retry", "task": task, "attempt": attempt,
                "action": delivery.LEAVE, "reason": "unreadable",
                "detail": str(exc)[:200]}}])
            return False, "unreadable"
        action, reason = delivery.recovery_action(state, prompt)
        if (action, reason) == (delivery.LEAVE, "session_busy"):
            _post_events_best_effort(client, turn_id, [{"kind": "status", "payload": {
                "status": "delivery_wait_idle", "task": task, "attempt": attempt,
                "max_seconds": BUSY_WAIT_TIMEOUT}}])
            idle = _await_idle(verifier, prompt, task, port=port, project=project)
            if idle == "landed":
                _post_events_best_effort(client, turn_id, [{"kind": "status", "payload": {
                    "status": "delivery_late", "task": task, "attempt": attempt, "landed": "yes"}}])
                return True, ""
            if idle is None:
                reason = "session_busy_timeout"
            else:
                state = idle
                action, reason = delivery.recovery_action(state, prompt)
        logger.info("delivery recovery on '%s' (turn=%s) attempt %d: %s (%s)",
                    task, turn_id, attempt, action, reason)
        _post_events_best_effort(client, turn_id, [{"kind": "status", "payload": {
            "status": "delivery_retry", "task": task, "attempt": attempt,
            "action": action, "reason": reason,
            **({"line": _preview(state.get("typed") or "")}
               if action in (delivery.SUBMIT, delivery.LEAVE) and state.get("typed") else {})}}])
        if action == delivery.LEAVE:
            if reason in _SCREEN_TAIL_REASONS:
                _post_screen_tail(client, turn_id, task, attempt, reason,
                                  port=port, project=project)
            return False, reason
        if action == delivery.SEEN:
            _post_events_best_effort(client, turn_id, [{"kind": "status", "payload": {
                "status": "delivery_seen_on_screen", "task": task, "attempt": attempt,
                "landed": "yes"}}])
            return True, ""
        try:
            if action == delivery.SUBMIT:
                cdp_control.send_keys(task, ["Enter"], port=port, project=project)
            else:  # RETYPE
                # The last look at the transcript before typing a second copy: a
                # record that arrived while we read the screen is the original.
                if _landed(verifier, prompt):
                    _post_events_best_effort(client, turn_id, [{"kind": "status", "payload": {
                        "status": "delivery_late", "task": task, "attempt": attempt, "landed": "yes"}}])
                    return True, ""
                res = cdp_control.open_and_send(task, prompt, port=port, project=project)
                if res.get("action") != "sent":
                    # Text appeared in the composer between our look and the send (a
                    # human typing). Never clobber it — the sidecar did not type.
                    _post_events_best_effort(client, turn_id, [{"kind": "status", "payload": {
                        "status": "delivery_retry", "task": task, "attempt": attempt,
                        "action": delivery.LEAVE, "reason": "collision_on_retype",
                        "line": _preview(res.get("line") or "")}}])
                    return False, "collision_on_retype"
        except cdp_control.CDPError as exc:
            logger.warning("delivery recovery on '%s' (turn=%s): %s failed: %s",
                           task, turn_id, action, str(exc)[:200])
            _post_events_best_effort(client, turn_id, [{"kind": "status", "payload": {
                "status": "delivery_retry", "task": task, "attempt": attempt,
                "action": action, "reason": "failed", "detail": str(exc)[:200]}}])
            return False, "failed"
        verdict = delivery.confirm(verifier, prompt, timeout=RECOVERY_CONFIRM_TIMEOUT)
        if verdict != delivery.MISSING:
            logger.info("delivery recovered on '%s' (turn=%s) by %s on attempt %d (%s)",
                        task, turn_id, action, attempt, verdict)
            _post_events_best_effort(client, turn_id, [{"kind": "status", "payload": {
                "status": "delivery_recovered", "task": task, "attempt": attempt,
                "action": action, "verdict": verdict, "landed": "yes"}}])
            return True, ""
    return False, "retries_exhausted"


def _repoint(asked: str, got: str, turn: dict, envelope) -> None:
    """emdash named the task differently from what was asked: the hook derives the
    REAL name, so move the pointer there. This races the session's first prompt — a
    lost race costs that one prompt its summary, never the turn."""
    caller.write_pending(got, turn, envelope)
    caller.clear_pending(asked)


def _stored_project(cfg, turn: dict) -> str:
    """A STORED agent has no repo: before emdash creates its session, its materialized
    checkout becomes its emdash project (`stored_agents.ensure_emdash_project`), so emdash
    drives it, confined turns included, as it drives a repo agent. "" when that holds (or
    the turn is not a stored agent's), else why the turn cannot be created here."""
    if not stored_agents.is_stored(turn):
        return ""
    slug = turn.get("agent_slug") or ""
    if not stored_agents.emdash_present(cfg):
        if caller.confined_profile(turn) is not None:
            return (f"'{slug}' is a stored agent, and a caller's confined turn runs only through "
                    "emdash, which is not on this runner")
        return (f"'{slug}' is a stored agent and emdash is not on this runner, so it runs headless, "
                "which needs the Claude Code CLI and the ACP adapter; one is missing here "
                "(the runner's page shows its readiness)")
    return stored_agents.ensure_emdash_project(cfg, slug)


def _project_missing(cfg, target: str) -> str:
    """Is `target` (an agent slug or repo) an emdash project on this box? "" if yes,
    or if emdash's DB cannot say; else a note for the caller to fail the turn with.

    A turn for an agent whose project this emdash lacks would reach the sidecar,
    which searches the sidebar and fails with `project "fizzy" not found in the
    emdash sidebar`; the generic create-failure path would then mark the WHOLE
    runner not-ready for 15 minutes (readiness.mark_failed) — a per-agent setup gap
    read as box health, taking every other agent on that box out of routing with
    it. emdash's DB
    is the truth (the same `projects` table the heartbeat reports), so ask it first
    and say what to fix. A missing or unreadable DB proceeds as before: a read failure
    must never read as "not here".
    """
    db = cfg.emdash_db or ""
    if not target or not db or not Path(db).exists():
        return ""
    try:
        projects = emdash.list_projects(db)
    except emdash.EmdashReadError:
        return ""
    if target in projects:
        return ""
    return (f"'{target}' is not an emdash project on this runner — add the {target} "
            f"repo to emdash here, or take this runner off {target}'s runner order")


def _not_created(cfg, task: str, *, timeout: float = 10.0, poll: float = 0.5) -> str:
    """Did emdash actually create `task`? "" if yes (or if its DB cannot say), else a
    note for the caller to fail the turn with.

    The sidecar's create is UI automation: it reports the task it ASKED for, and a
    click that lands on the wrong control still returns. For example, a create can click a
    "Create new worktree" dropdown instead of the submit, leaving the dialog
    filled-in on the owner's screen while CREATE … new session is logged for a
    task that never existed — so the turn "succeeds" and nothing runs. emdash's DB
    is the source of truth; "unknown" (no/unreadable DB) proceeds as before, because
    a read failure must never read as "not created".
    """
    deadline = time.monotonic() + timeout
    while True:
        state = emdash.task_state(cfg.emdash_db or "", task)
        if state != "absent":
            return ""
        if time.monotonic() >= deadline:
            return (f"emdash did not create task '{task}' — the create reported success "
                    f"but no such task is in emdash's DB after {timeout:.0f}s")
        time.sleep(poll)


# emdash.task_state values that mean "the linked session cannot take a message":
# create a fresh one and rehydrate it, never type into it.
_GONE_STATES = ("absent", "archived", "orphaned")


def _resolve_transcript_path(target: str, task: str, *, emdash_db: str | None = None):
    home = Path.home()
    return transcript.resolve_transcript(
        target, task, home=home, claude_home=home / ".claude" / "projects",
        emdash_db=emdash_db,
    )


#: How long a chat turn waits for its session's transcript before failing the turn.
TRANSCRIPT_WAIT_S = 45.0


def _wait_for_transcript(target: str, task: str, *, timeout: float = TRANSCRIPT_WAIT_S,
                         poll: float = 0.5,
                         emdash_db: str | None = None):
    """A freshly-created emdash session's transcript .jsonl doesn't exist until Claude
    Code starts writing. Wait (bounded) for it to appear; reused sessions resolve at once.

    This is the one caller where asking emdash pays twice: it re-resolves on every poll,
    and emdash names the session's `provider_session_id` as soon as Claude Code reports
    it — which is earlier than the directory-scan can find a file, and exact when it
    does."""
    deadline = time.monotonic() + timeout
    path = _resolve_transcript_path(target, task, emdash_db=emdash_db)
    while path is None and time.monotonic() < deadline:
        time.sleep(poll)
        path = _resolve_transcript_path(target, task, emdash_db=emdash_db)
    return path



# Where downloaded chat attachments land. Outside any repo checkout on purpose:
# the runner drives many projects and a screenshot is not source, so it must not
# appear as an untracked file in whichever repo the agent happens to be in.
ATTACHMENT_ROOT = pathlib.Path.home() / ".canopy" / "attachments"


def _safe_name(name: str) -> str:
    """A filename safe to join onto a local path. The server sanitises on upload
    too; this repeats it because a runner must never trust a path it was handed
    over the wire — `../../.ssh/authorized_keys` is a filename as far as JSON is
    concerned."""
    name = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = "".join(c if (c.isalnum() or c in "._-") else "-" for c in name).strip(".-")
    return cleaned[:120] or "attachment"


def fetch_attachments(client, runner_id: str, turn: dict) -> tuple[list[pathlib.Path], list[str]]:
    """Download this turn's attachments: (the local paths, newest last; the
    filenames that could not be fetched).

    Best-effort per file: one unreachable attachment must not sink the whole
    turn, because the human's TEXT is usually the substance. But a dropped file
    is never dropped from the agent's view either — the prompt cites only files
    that actually made it to disk, and names the ones that did not, so the agent
    can tell the person instead of answering as if nothing was sent.
    """
    refs = (turn.get("origin_ref") or {}).get("attachments") or []
    paths: list[pathlib.Path] = []
    missing: list[str] = []
    for n, ref in enumerate(refs, start=1):
        aid = ref.get("id")
        if not aid:
            continue
        # Numbered by position: every pasted screenshot is "image.png", and two
        # in one message overwrote each other (the agent read the second twice).
        # The number is also the N of the composer's "[Image #N]".
        name = f"{n}-{_safe_name(ref.get('filename', ''))}"
        dest = ATTACHMENT_ROOT / str(turn.get("id", "unknown")) / name
        try:
            client.download_attachment(runner_id, str(turn.get("id", "")), aid, dest)
        except Exception:  # noqa: BLE001 — see docstring
            logger.warning("attachment %s could not be fetched; continuing without it", aid, exc_info=True)
            missing.append(name)
            continue
        paths.append(dest)
    return paths, missing


# The placeholder the composer types where a file was pasted ("[Image #1]"),
# numbered by the file's position in the message's attachments.
_PLACEHOLDER = re.compile(r"\[(?:Image|File) #(\d+)\]")


def attachment_lines(prompt: str, paths: list[pathlib.Path]) -> tuple[str, bool]:
    """One "- path" line per file, led by its placeholder when the message has
    one ("- [Image #1] /…/1-image.png"), so the agent knows which file sits
    where the person put it. The message itself is left exactly as typed: it
    is what the transcript records and what attribution matches on. Returns
    the lines and whether any placeholder was matched."""
    placed = {m.group(1): m.group(0) for m in _PLACEHOLDER.finditer(prompt or "")}
    lines, any_placed = [], False
    for p in paths:
        token = placed.get(p.name.split("-", 1)[0])
        any_placed = any_placed or bool(token)
        lines.append(f"- {token} {p}" if token else f"- {p}")
    return "\n".join(lines), any_placed


def files_not_sent(prompt: str, came: int) -> str:
    """What the agent is told of files a message names ("[Image #2]") that are not among
    the `came` files sent with it, or "": an upload that failed or never finished leaves
    only its name, and an agent told nothing went looking for the picture. canopy-web takes
    this off a line again (`apps/canopy_sessions/authorship._NO_FILE_NOTE`): change the two
    together (and ec2/cloud_runner._files_not_sent)."""
    named = list(dict.fromkeys(m.group(0) for m in _PLACEHOLDER.finditer(prompt or "")
                               if not 1 <= int(m.group(1)) <= came))
    if not named:
        return ""
    return (f"\n\n[canopy] No file came with this message for {', '.join(named[:10])}. Unless a file "
            "sent earlier in this conversation is meant, say that it did not arrive and ask for it "
            "again, rather than answering as if you had seen it.")


def prompt_with_attachments(prompt: str, paths: list[pathlib.Path],
                            missing: list[str] | tuple[str, ...] = ()) -> str:
    """Put the files in front of the agent — and say which ones never arrived.

    Absolute paths, and an explicit instruction to read them: an agent that is
    merely TOLD a file exists usually keeps talking, whereas one told to read it
    reaches for the tool. The whole point of the feature is the agent actually
    looking at the screenshot.
    """
    out = prompt
    if paths:
        lines, placed = attachment_lines(prompt, paths)
        noun = "file" if len(paths) == 1 else "files"
        out = (
            f"{out}\n\n"
            f"The user attached the following {noun}. Read {'it' if len(paths) == 1 else 'them'} "
            f"with the Read tool before replying:\n{lines}"
        )
        if placed:
            out += "\n([Image #N] in the message marks where the user placed that file.)"
    if missing:
        names = ", ".join(missing[:10]) + (f" and {len(missing) - 10} more" if len(missing) > 10 else "")
        out = (
            f"{out}\n\n"
            f"{len(missing)} attached file{'' if len(missing) == 1 else 's'} could not be "
            f"downloaded and {'is' if len(missing) == 1 else 'are'} not available to you: {names}. "
            "Tell the user, rather than answering as if you had seen "
            f"{'it' if len(missing) == 1 else 'them'}."
        )
    return out + files_not_sent(prompt, len(paths) + len(missing))


def prompt_with_files(client, runner_id: str, turn: dict, prompt: str) -> str:
    """The message with its files, or, in a confined session, with why it has none: its guard
    opens nothing under `ATTACHMENT_ROOT`, so they are not downloaded and the agent is not told
    to read them. Same words as ec2/cloud_runner's `_with_attachments` for files it withholds."""
    if caller.confined_profile(turn) is None:
        return prompt_with_attachments(prompt, *fetch_attachments(client, runner_id, turn))
    names = [_safe_name(r.get("filename", "")) for r in
             (turn.get("origin_ref") or {}).get("attachments") or [] if r.get("id")]
    if not names:
        return prompt_with_attachments(prompt, [])
    one = len(names) == 1
    listed = ", ".join(names[:10]) + (f" and {len(names) - 10} more" if len(names) > 10 else "")
    return (f"{prompt}\n\n{len(names)} attached file{'' if one else 's'} {'was' if one else 'were'} not given "
            f"to you: {listed}. Nothing failed and sending {'it' if one else 'them'} again will not help: the "
            "machine serving this chat does not open files in a restricted chat. Tell the user that, and ask "
            "them to paste what you need as text, rather than answering as if you had seen "
            f"{'it' if one else 'them'}.{files_not_sent(prompt, len(names))}")


# How much of an unreadable frame a COMPOSER_NOT_VISIBLE failure records: the
# bottom of the pane is where the composer (or whatever replaced it) is drawn.
SCREEN_TAIL_ROWS = 25
SCREEN_TAIL_CHARS = 4000


def _screen_tail(screen: str) -> str:
    """The last non-blank rows of a rendered terminal frame, bounded."""
    rows = [r.rstrip() for r in (screen or "").replace("\u00a0", " ").splitlines()]
    rows = [r for r in rows if r.strip()]
    return "\n".join(rows[-SCREEN_TAIL_ROWS:])[-SCREEN_TAIL_CHARS:]


def _blocking_dialog_note(cfg, client, runner_id: str, turn: dict, task: str, exc) -> str:
    """Why a reuse send failed, in terms the human can act on — and, when the
    answer is "a dialog is up", the dialog itself.

    `COMPOSER_NOT_VISIBLE` means something is drawn where the input line should
    be, and the overwhelmingly common something is a menu the agent is waiting
    on. That is the one send failure a human can actually resolve, and without the
    dialog it is the quietest thing in the system: the phone would get a failed
    turn carrying a runner-internal string, so "the agent asked you something" and
    "the send broke" would look identical, and sends keep bouncing off an
    unanswered AskUserQuestion.

    Reading the screen here is free of the hazard that rules it out on a hook
    signal (see `hooks.start_hook_listener`): `open-send` has ALREADY opened this
    task, so it is the active terminal and no focus is stolen. A human asked for
    this send; the read is part of servicing it.

    Best-effort throughout — this is the failure path, and nothing here may turn
    a reported failure into an unreported one.
    """
    plain = f"chat reuse send failed: {str(exc)[:200]}"
    if "COMPOSER_NOT_VISIBLE" not in str(exc):
        return plain
    try:
        # ONE read of the screen serves both the menu parse and the evidence below,
        # so the frame recorded is the frame that was judged.
        screen = cdp_control.read_terminal(task, port=cfg.cdp_port, project=_target(turn))
        # The hook path's serializer, deliberately: a menu must reach the phone
        # in ONE shape whichever path found it, or the client grows two readers.
        frozen = types.SimpleNamespace(read_terminal=lambda *a, **k: screen)
        menu = hooks.read_hook_menu_from(frozen, task, cdp_port=cfg.cdp_port,
                                         project=_target(turn))
    except Exception:  # noqa: BLE001
        logger.debug("could not read the dialog on %s", task, exc_info=True)
        return plain
    if menu is None:
        # Mid-redraw or a stale frame — the error's other causes. Saying "blocked"
        # here would report an agent as needing a human when it is merely busy.
        #
        # Record WHAT was drawn instead of the input line: claims can bounce
        # COMPOSER_NOT_VISIBLE with no parsable dialog, into a session whose agent is
        # mid-run in a subagent, and without the frame "a menu the parser does not model", "a scrolled-up pane" and
        # "a TUI view with no composer" could not be told apart.
        try:
            client.post_events(turn.get("id") or "", [{"kind": "status", "payload": {
                "status": "composer_not_visible", "task": task,
                "screen_tail": _screen_tail(screen)}}])
        except Exception:  # noqa: BLE001 — observability may never cost a turn
            logger.debug("could not record the frame for %s", task, exc_info=True)
        return plain
    session_id = (turn.get("origin_ref") or {}).get("chat_session_id") or ""
    try:
        client.post_session_stream(runner_id, session_id, [{
            "kind": "activity:blocked", "seq": -1, "index": -1,
            "payload": {"menu": menu},
        }])
    except Exception:  # noqa: BLE001 — observability may never cost a turn
        logger.debug("could not ship the dialog for session %s", session_id, exc_info=True)
    question = menu.get("question") or "a question"
    return f"not delivered — the agent is waiting on {question}"


# (task, unsent line) -> (choice, when asked). A deferred chat turn is failed with no
# session, so the server requeues it (up to MAX_SESSIONLESS_RETRIES) and this runner
# claims it again on the very next tick — into the same unsent text. Asking again on
# every attempt would put up a fresh 30s modal each time, and the claim loop waits
# on it: several popups, minutes during which no other turn on this box could be
# claimed. The human's answer to
# "this text is in the way" does not change while the text is unchanged, so ask once.
_COLLISION_ANSWERS: dict[tuple[str, str], tuple[str, float]] = {}
COLLISION_ANSWER_TTL = 600.0


def _undelivered_note(task: str, *, cancelled: bool = False) -> str:
    """What the HUMAN reads when a chat message could not be delivered.

    This string is not a log line. `apps/slack/relay.py` posts a failed turn's
    `result_note` straight into the thread ("⚠️ This turn failed: <note>"), and the
    chat UI shows the same field — so it is the entire explanation the person gets
    for a message that went nowhere, so it names the session and the action, never
    an internal task id.

    The retries do not wait on a 30s modal each: the attempts are spent in
    seconds, so this note arrives almost at once and IS the recovery path — the person clears the line and sends again."""
    lead = "You stopped the delivery" if cancelled else "Your message was not delivered"
    return (
        f"{lead}: the emdash session \"{task}\" has unsent text sitting in its prompt, "
        f"and sending would have joined your message onto it. Clear that line (or press "
        f"Enter to send it) in emdash, then send your message again."
    )


def _chat_collision_choice(task: str, line: str, now_fn=time.monotonic) -> str:
    """The human's choice for this unsent line, asking only the first time.

    Only a timeout-or-NEW (the defer) and a CANCEL are remembered. CLEAR is never
    reused: it deletes text, so it needs a human yes for each line it deletes, and
    once it has run the line is gone anyway. A DIFFERENT line (the human kept
    typing, or cleared it and started over) is a new question and is asked."""
    now = now_fn()
    for key, (_, asked) in list(_COLLISION_ANSWERS.items()):
        if now - asked > COLLISION_ANSWER_TTL:
            del _COLLISION_ANSWERS[key]
    key = (task, line or "")
    if key in _COLLISION_ANSWERS:
        return _COLLISION_ANSWERS[key][0]
    choice = dialog.collision_choice(task, line)
    if choice != dialog.CLEAR:
        _COLLISION_ANSWERS[key] = (choice, now)
    return choice


def _clear_requested(turn: dict) -> bool:
    """Did the sender ask, with this message, to clear whatever unsent text is in
    the session's prompt? Set by the web's "Clear & send" (`SendIn.clear_prompt`,
    carried on `origin_ref`). It answers the collision dialog in advance, for a
    person who is not at the machine the dialog would appear on."""
    return bool((turn.get("origin_ref") or {}).get("clear_prompt"))


def execute_chat_turn(cfg, client, runner_id: str, turn: dict, cancel_check=None) -> str:
    """A chat SESSION turn: inject the human's message into the session's emdash session,
    and REGISTER a bridge that carries the assistant reply back into the ledger — unlike
    agent/project turns, which fire-and-continue in the visible emdash session. The chat
    SessionConsumer turns the bridged assistant events into chat.stream_* so the website
    streams the reply.

    This function STARTS the turn, it does not wait for it. The reply is pumped tick by
    tick (`chat_pump.pump_chat_bridges`) and the turn is finished there, when the transcript
    says the agent handed the floor back. Cancellation moved with it: the pump watches
    CANCELLED_TURNS, presses Escape in the live emdash session, and finishes CANCELLED.

    `cancel_check` is read ONCE here, immediately before delivery. Checking it
    here makes the cheapest stop possible: a human who hits stop between the claim
    and the send must not have the message typed into their agent, and the only
    other consumer of the signal is a pump that does not exist yet at this point.
    Nothing after delivery is checked
    here — from then on the bridge owns it, and the pump does the interrupting.
    """
    turn_id = turn["id"]
    t0 = time.monotonic()
    agent_slug = turn.get("agent_slug") or ""
    project = turn.get("project") or ""
    workspace = turn.get("workspace_slug") or ""
    target = agent_slug or project  # the emdash project to drive
    thread_key = _thread_key(turn)
    prompt = turn.get("prompt") or ""
    if caller.confined_profile(turn) is not None:
        # A caller's words never reach Claude Code with a live file mention: it
        # would read the file into the prompt with no tool call to confine.
        prompt = caller.neutralise_mentions(prompt)
    prompt = prompt_with_files(client, runner_id, turn, prompt)
    # The envelope lands on disk for `who_is_asking` and the agent's skills; the
    # prompt itself is the person's words and stays as they wrote it (a caller's,
    # with its file mentions made inert).
    envelope = caller.write_caller_file(turn)
    latency_marks.mark(turn_id, "x_envelope")

    plan = client.resolve_session(
        runner_id, agent_slug, thread_key, project=project, workspace=workspace
    )
    latency_marks.mark(turn_id, "x_resolved")
    client.start(turn_id)
    latency_marks.mark(turn_id, "x_started")

    task = plan.get("emdash_task_id") if plan.get("reuse") else None
    # A follow-up claimed to ride this conversation's RUNNING turn:
    # type it into that turn's live session — Claude Code
    # takes it mid-turn or right after, as it does anything a person types — and
    # let that turn's bridge carry the reply. No bridge here (the session went
    # away between the claim and now) means an ordinary send.
    host = chat_bridge.IN_FLIGHT.get(str(turn.get("rides_turn_id") or "")) \
        if turn.get("rides_turn_id") else None
    if host is not None:
        task = host.task
    pre_send = None  # (transcript path, byte offset) taken just before a reuse send
    if task and emdash.task_state(cfg.emdash_db, task) in _GONE_STATES:
        task = None  # the linked emdash session is gone — create a fresh one

    # The stop arrived before we typed anything. Deliver NOTHING — the cheapest and
    # most complete cancel there is, and the only one that leaves no trace in the
    # agent's session. `client.start` has already run, so the turn is RUNNING and
    # finishing it CANCELLED is a legal transition.
    if cancel_check is not None and cancel_check(turn_id):
        logger.info("chat turn=%s cancelled before delivery (agent=%s)", turn_id, target)
        client.finish(turn_id, note="cancelled by user before the message was delivered",
                      status="cancelled", emdash_task_id=task or "")
        return f"cancelled:{turn_id}"

    created_here = not task
    latency_marks.fact(turn_id, warm=bool(task))
    if task and not _confine(client, turn, task):
        return f"failed:{turn_id}"
    if task:
        latency_marks.mark(turn_id, "session_ready")
        _native_confine(cfg, client, turn, task)
        # A snapshot that arrived after its transfer, restored into the live
        # session's worktree before the message that says so is delivered.
        transfer.restore_into_task(cfg, client, turn, target, task)
        latency_marks.mark(turn_id, "x_restored")
        # Who is asking reaches the agent beside the words, never inside them (caller.py).
        caller.write_pending(task, turn, envelope)
        # Before delivery, so the agent's first `canopy secret` cannot race it.
        chat_key.write(turn, task=task)
        page_site.write(turn, task=task)
        if _already_typed(client, turn_id, task):
            caller.clear_pending(task)
            return f"failed:{turn_id}"
        verifier = _open_verifier(target, task, cfg)
        if verifier is not None:
            pre_send = (verifier.path, verifier.offset)
        latency_marks.mark(turn_id, "x_verifier")
        try:
            res = cdp_control.open_and_send(task, prompt, port=cfg.cdp_port, project=target)
            latency_marks.mark(turn_id, "prompt_sent")
        except Exception as exc:  # noqa: BLE001 — any send failure ends the turn
            caller.clear_pending(task)
            logger.error("chat reuse send failed turn=%s task=%s: %s", turn_id, task, exc)
            client.fail_turn(
                turn_id, _blocking_dialog_note(cfg, client, runner_id, turn, task, exc)
            )
            return f"failed:{turn_id}"
        # A collision is `ok: true` with action="collision" and NOTHING delivered —
        # not an exception. Discarding the result would report success for a chat
        # send into a prompt the human was typing in, while the message went
        # nowhere. The agent path asks the human, and chat asks the same way,
        # because it is the SAME hazard and the human is right there.
        if res.get("action") == "collision":
            line = res.get("line", "")
            if _clear_requested(turn):
                # The sender pressed "Clear & send" — that IS the human yes for this
                # line, given from wherever they are. Asking again would put a popup
                # on a box nobody is sitting at, which is the case this exists for.
                choice = dialog.CLEAR
                logger.info("chat collision on '%s' (turn=%s): unsent text in prompt %r — "
                            "sender asked to clear it (clear_prompt)", task, turn_id,
                            _preview(line))
            else:
                choice = _chat_collision_choice(task, line)
                logger.info("chat collision on '%s' (turn=%s): unsent text in prompt %r — "
                            "human chose %r", task, turn_id, _preview(line), choice)
            _post_events_best_effort(client, turn_id, [{"kind": "status", "payload": {
                "status": "collision", "task": task, "choice": choice,
                "line": _preview(line), **_late_collision_fields(res)}}])
            if choice == dialog.CLEAR:
                cdp_control.open_and_send(task, prompt, clear_first=True, port=cfg.cdp_port,
                                          project=target)
            elif choice == dialog.CANCEL:
                # Deliver nothing and let the turn be retried, rather than finishing
                # a turn whose message never arrived.
                caller.clear_pending(task)
                client.fail_turn(turn_id, _undelivered_note(task, cancelled=True))
                return f"cancelled:{turn_id}"
            else:
                # NEW (and the timeout default): never destroy what the human typed.
                # A fresh session is wrong for a CHAT — the conversation lives in this
                # one — so the honest outcome is to leave it and retry.
                caller.clear_pending(task)
                client.fail_turn(turn_id, _undelivered_note(task))
                return f"deferred:{turn_id}"
        # `sent` is "the keystrokes went out". Confirm the session took them, or the
        # turn sits RUNNING with no reply and nobody is told.
        # Never retype blind: a late landing would arrive twice (the one
        # retype is `_recover_delivery`'s, into a composer it has just seen empty).
        _TYPED_TURNS[turn_id] = time.monotonic()
        _snapshot_after_send(client, turn_id, task, port=cfg.cdp_port, project=target,
                             sent=res)
        latency_marks.mark(turn_id, "x_snapshot")
        reason = _undelivered(client, turn_id, task, verifier, prompt,
                              port=cfg.cdp_port, project=target)
        if not reason:
            latency_marks.mark(turn_id, "prompt_delivered")
        if reason:
            caller.clear_pending(task)
            _fail_typed(client, turn_id, task, reason)
            return f"failed:{turn_id}"
        if host is not None:
            host.add_rider(turn_id, prompt)
            logger.info("chat turn=%s delivered mid-turn into turn=%s (task=%s, agent=%s) %s",
                        turn_id, host.turn_id, task, target, whois.brief(turn))
            _post_events_best_effort(client, turn_id, [{"kind": "status", "payload": {
                "status": "delivered_midturn", "task": task, "rides_turn": host.turn_id}}])
            return f"rode:{turn_id}:{task}"
        logger.info("chat turn=%s reused emdash task=%s (agent=%s) %s", turn_id, task, target,
                    whois.brief(turn))
        logger.info("chat turn=%s prepare: %s", turn_id, latency_marks.steps(turn_id, t0))
    else:
        # The same guard as an agent turn's create (execute_turn): a stored agent's checkout
        # becomes its emdash project first, and an agent whose repo this emdash lacks cannot
        # be created here; the sidecar would only say `project "<slug>" not found in the
        # emdash sidebar`, which hides what is actually missing.
        missing_project = _stored_project(cfg, turn) or _project_missing(cfg, target)
        if missing_project:
            logger.error("chat create skipped turn=%s agent=%s: %s", turn_id, target,
                         missing_project)
            client.fail_turn(turn_id, f"chat create failed: {missing_project}"[:300])
            return f"failed:{turn_id}"
        if _already_created(client, turn_id):
            return f"failed:{turn_id}"
        name = _task_name(target, turn)
        if not _confine(client, turn, name):
            return f"failed:{turn_id}"
        _trust_stored_checkout(turn)
        caller.write_pending(name, turn, envelope)
        chat_key.write(turn, task=name)
        page_site.write(turn, task=name)
        try:
            res = cdp_control.create_task(
                target, prompt, task_name=name, port=cfg.cdp_port
            )
        except cdp_control.CDPError as exc:
            caller.clear_pending(name)
            logger.error("chat create failed turn=%s agent=%s: %s", turn_id, target, exc)
            client.fail_turn(turn_id, f"chat create failed: {str(exc)[:200]}")
            return f"failed:{turn_id}"
        task = res.get("task") or ""
        missing = _not_created(cfg, task or name)
        if missing:
            caller.clear_pending(name)
            logger.error("chat create unconfirmed turn=%s agent=%s: %s", turn_id, target, missing)
            client.fail_turn(turn_id, f"chat create failed: {missing}"[:300])
            return f"failed:{turn_id}"
        _note_created(turn_id, task or name)
        if task and task != name:
            _repoint(name, task, turn, envelope)
            if not _confine(client, turn, task):
                return f"failed:{turn_id}"
        _native_confine(cfg, client, turn, task)
        # A transfer's work, into the worktree emdash just made. emdash types the
        # prompt as it creates the task, so this races the agent — which is why
        # the prompt's first command waits for this restore's report.
        transfer.restore_into_task(cfg, client, turn, target, task)
        startup_watch.note_created(target, task)
        _record_created(
            client, turn_id, task,
            runner_id, agent_slug, thread_key, project=project, workspace=workspace,
            emdash_task_id=task, summary=None,
        )
        logger.info("chat turn=%s created emdash task=%s (agent=%s) %s", turn_id, task, target,
                    whois.brief(turn))
        latency_marks.mark(turn_id, "session_ready")
        latency_marks.mark(turn_id, "prompt_sent")

    # The chat's key was left under the task name before delivery (emdash may
    # have renamed the task, so again under the real one); once the transcript
    # names the Claude session, under that id too — `canopy secret` reads
    # CLAUDE_CODE_SESSION_ID.
    chat_key.write(turn, task=task)
    page_site.write(turn, task=task)
    path = _wait_for_transcript(target, task, emdash_db=cfg.emdash_db)
    if path is not None:
        chat_key.write(turn, task=task, transcript_id=pathlib.Path(path).stem)
        if created_here:
            # A new session starts on the prompt it was created with: its transcript
            # existing is the prompt having landed.
            latency_marks.mark(turn_id, "prompt_delivered")
            logger.info("chat turn=%s prepare (cold): %s", turn_id, latency_marks.steps(turn_id, t0))
    if path is None:
        # FAILED, not done: the reply cannot reach the asker, and a caller such as
        # labs' worker-chat bridge hands a failed turn to a person. Ending it "done"
        # with no text left a Connect Worker's message unanswered while the session
        # sat on a startup dialog. A NEW session with no transcript has not started
        # (startup_watch); the session stays open in emdash for whoever answers it.
        logger.warning("chat turn=%s: no transcript for task=%s (agent=%s) — reply not bridged",
                       turn_id, task, target)
        why = ("the session has not started (no transcript after "
               f"{int(TRANSCRIPT_WAIT_S)}s; Claude Code is likely waiting on a startup "
               "dialog in emdash)" if created_here else
               "the session's transcript could not be found")
        client.finish(turn_id, status="failed", emdash_task_id=task,
                      note=f"chat: {why}; reply not bridged")
        return f"failed:{turn_id}"
    # Hand off to the tick pump and RETURN — the turn stays EXECUTING until the agent
    # hands the floor back. Waiting here would block the whole runner loop (heartbeat,
    # claims, session reports) for the length of an agent turn, which is minutes.
    reader = TailReader(str(path))
    if pre_send is not None and pre_send[0] == str(path):
        # Delivery was verified by reading past the send, so the reply may ALREADY
        # have started. Start the bridge where the verifier started — before the
        # send — so none of it is skipped (the prompt record it re-reads is not an
        # assistant message, so nothing is emitted for it).
        reader.offset = pre_send[1]
        from_before_send = True
    else:
        from_before_send = False
        reader.seek_end()  # byte-equivalent of the old start_index snapshot, without re-reading
        if created_here and limit_at_transcript_end(path) is not None:
            # A capped login answers a new session within a second, before this line:
            # the whole transcript is this turn's, so read the notice too.
            reader.offset = 0
    # A caller's confined session answers only through its profile's tools. Seed what
    # the session already had (a reused session's startup deltas are behind the
    # reader), so the bridge can hold and fail an answer written without them.
    required = chat_bridge.required_mcp_tools(caller.confined_profile(turn))
    seen, deltas = (chat_bridge.tools_in_transcript(str(path), reader.offset)
                    if required else (set(), 0))
    chat_bridge.IN_FLIGHT[turn_id] = chat_bridge.LiveBridge(
        turn_id=turn_id, task=task, reader=reader, project=target,
        required_tools=required, tools_seen=seen, tools_reported=bool(deltas),
        awaiting_prompt=from_before_send,
    )
    logger.info("chat turn=%s bridging from task=%s (agent=%s)", turn_id, task, target)
    return f"chat:{turn_id}:{task}"


def execute_turn(cfg, client, runner_id: str, turn: dict, cancel_check=None) -> str:
    """Route one claimed turn to an emdash session (reuse or create). Returns a short
    action string: reused:<id> | created:<id>:<task> | failed:<id>.

    `cancel_check` (`lambda turn_id: bool`) is threaded straight through to
    `execute_chat_turn` — only chat/session turns are cancellable today (see there)."""
    # The session runtime: a new thread on a box switched to
    # claude-desktop, or any thread whose session already lives there, goes to the
    # desktop backend; everything else falls through to emdash, unchanged.
    from . import desktop

    taken = desktop.maybe_execute(cfg, client, runner_id, turn, _thread_key(turn))
    if taken is not None:
        return taken
    # A chat session send is bridged back to the website (its own path); everything
    # else fires into the visible emdash session and continues there.
    if (turn.get("origin_ref") or {}).get("chat_session_id"):
        return execute_chat_turn(cfg, client, runner_id, turn, cancel_check=cancel_check)
    turn_id = turn["id"]
    # `agent` names the emdash project to drive for BOTH turn kinds — an agent's
    # slug or, for a repo turn, the project name. cdp_control takes a project name
    # either way, so the executor below is unchanged; only the session-link calls
    # need to know which kind it is (a project link is tenant-gated on workspace).
    agent_slug = turn.get("agent_slug") or ""
    project = turn.get("project") or ""
    workspace = turn.get("workspace_slug") or ""
    agent = agent_slug or project  # the CDP/emdash target
    ref = turn.get("origin_ref") or {}
    thread_key = _thread_key(turn)
    # The prompt is a clean command — the agent's namespaced /<slug>:turn does all the work.
    # Default (board turns with no prompt): a full turn. drain-turn is retired.
    # A repo turn always carries an explicit prompt (the composer requires it).
    work_prompt = turn.get("prompt") or f"/{agent}:turn"

    # turn_id: never reuse a session that is mid-turn — the server refuses
    # and we create fresh below, exactly as for a session that is gone.
    plan = client.resolve_session(
        runner_id, agent_slug, thread_key, project=project, workspace=workspace,
        turn_id=turn_id,
    )
    client.start(turn_id)
    # A caller's session starts with its profile's entry, not the admin's turn.
    try:
        work_prompt = caller.entry_prompt(turn, work_prompt)
    except caller.ProfileError as exc:
        client.fail_turn(turn_id, f"a caller's turn was not run: {exc}")
        return f"failed:{turn_id}"
    if caller.confined_profile(turn) is not None:
        # Whatever of the caller's reaches the prompt, with no live file mention.
        work_prompt = caller.neutralise_mentions(work_prompt)
    # Who asked, as data beside the turn — never in the prompt body (see caller.py).
    envelope = caller.write_caller_file(turn)
    work_prompt = caller.with_caller_flag(work_prompt, envelope)
    # Log the plan: "why did it create a new session?" must be answerable from the log
    # alone. Without this the reuse decision is invisible and every diagnosis starts
    # by guessing.
    logger.info("resolve turn=%s agent=%s thread=%s -> reuse=%s task=%r link=%s busy=%r",
                turn_id, agent, thread_key, plan.get("reuse"),
                plan.get("emdash_task_id") or "", plan.get("link_id"), plan.get("busy") or "")

    # --- reuse the existing session, if the control plane says this runner owns it ---
    if plan.get("reuse") and plan.get("emdash_task_id"):
        task = plan["emdash_task_id"]
        # sqlite — NOT the DOM — decides whether the session still exists. emdash
        # virtualizes its sidebar, so "not in the page" never meant "not real"; believing
        # it duplicated live sessions. See emdash.task_state. "unknown" = no truth
        # available, so we defer to CDP rather than wedge every turn.
        state = emdash.task_state(cfg.emdash_db, task)
        if state in _GONE_STATES:
            logger.warning("reuse: task '%s' is %s per emdash's DB (agent=%s) — creating "
                           "fresh + rehydrating", task, state, agent)
            client.post_events(turn_id, [{"kind": "status",
                "payload": {"status": "reuse_task_gone", "task": task, "task_state": state}}])
        else:
            # Try to deliver into the live session (handles the reuse-glitch and the
            # human-was-typing collision). A terminal outcome ends the turn here; None
            # means "route to a fresh session" and falls through to create below.
            if not _confine(client, turn, task):
                return f"failed:{turn_id}"
            _native_confine(cfg, client, turn, task)
            outcome = _deliver_to_existing(cfg, client, runner_id, turn, task, state, work_prompt,
                                           envelope)
            if outcome is not None:
                return outcome

    # --- create a fresh session, rehydrating durable context when we have it ---
    prompt = work_prompt
    summary = plan.get("summary") or ""
    if summary:
        prompt = (f"[Continuing prior work on this thread — context from earlier sessions "
                  f"(a fresh session, possibly a different machine):]\n{summary}\n\n{work_prompt}")
    if plan.get("reuse"):
        # We got here from a reuse that fell back — worth flagging: a persistently
        # failing reuse means a NEW session per turn (cost). Investigate the task.
        logger.warning("REUSE FELL BACK to CREATE for thread=%s (agent=%s) — the linked "
                       "emdash session was unreachable; check for a stuck/gone task", thread_key, agent)
    # Before anything is written for the session: a box without the agent's repo
    # cannot create it, and that says nothing about the box's health — so no
    # readiness.mark_failed here (see _project_missing).
    missing_project = _stored_project(cfg, turn) or _project_missing(cfg, agent)
    if missing_project:
        logger.error("CREATE skipped turn=%s agent=%s: %s", turn_id, agent, missing_project)
        client.fail_turn(turn_id, missing_project)
        return f"failed:{turn_id}"
    if _already_created(client, turn_id):
        return f"failed:{turn_id}"
    name = _task_name(agent, turn)
    if not _confine(client, turn, name):
        return f"failed:{turn_id}"
    _trust_stored_checkout(turn)
    caller.write_pending(name, turn, envelope)
    try:
        res = cdp_control.create_task(agent, prompt, task_name=name, port=cfg.cdp_port)
    except cdp_control.CDPError as exc:
        caller.clear_pending(name)
        logger.error("CREATE failed turn=%s agent=%s: %s", turn_id, agent, exc)
        _note = f"emdash create failed: {exc}"
        readiness.mark_failed(cfg, _note)
        client.fail_turn(turn_id, _note)
        return f"failed:{turn_id}"

    task = res.get("task") or ""
    missing = _not_created(cfg, task or name)
    if missing:
        caller.clear_pending(name)
        logger.error("CREATE unconfirmed turn=%s agent=%s: %s", turn_id, agent, missing)
        readiness.mark_failed(cfg, missing)
        client.fail_turn(turn_id, missing)
        return f"failed:{turn_id}"
    _note_created(turn_id, task or name)
    # emdash may name the task differently from what was asked; the guard keys on
    # the REAL name. Until this lands, a renamed caller session's tool calls find
    # no profile and are refused — closed, never open.
    if task and task != name:
        _repoint(name, task, turn, envelope)
        if not _confine(client, turn, task):
            return f"failed:{turn_id}"
    _native_confine(cfg, client, turn, task)
    startup_watch.note_created(agent, task)
    logger.info("CREATE turn=%s agent=%s thread=%s -> new session '%s' rehydrated=%s "
                "(NEW claude session = tokens) %s", turn_id, agent, thread_key, task,
                bool(summary), whois.brief(turn))
    _post_events_best_effort(client, turn_id, [{"kind": "status",
        "payload": {"status": "created_session", "task": task, "thread_key": thread_key,
                    "rehydrated": bool(summary)}}])
    _record_created(
        client, turn_id, task,
        runner_id, agent_slug, thread_key, project=project, workspace=workspace,
        emdash_task_id=task,
        agent_task_ext_id=ref.get("agent_task_ext_id"),
        summary=summary or None,
    )
    readiness.mark_ok(cfg)
    client.finish(turn_id, note=f"created session '{task}'" + (" (rehydrated)" if summary else ""),
                  emdash_task_id=task)
    return f"created:{turn_id}:{task}"

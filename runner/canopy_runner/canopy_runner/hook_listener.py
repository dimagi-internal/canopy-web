"""Loopback listener for Claude Code hook events.

Claude Code fires a hook per tool call; the hook `curl`s its JSON to this
listener, which maps it to a canopy Session and (when forwarding is on) ships it
as a live event. That gives the phone real-time tool activity, which transcript
tailing cannot: the Claude Code docs are explicit that the transcript "may lag
the in-memory conversation".

This is the same shape emdash already uses for its own hooks — a loopback POST
with a per-session nonce — so it is a pattern already proven on these machines
rather than a new one.

Three properties are load-bearing:

**It always answers 200, immediately.** A hook that errors or hangs is a hook
that can degrade the agent's own loop, so every failure path here still returns
success. Nothing observability does may cost an agent a turn.

**Forwarding is a switch, the listener is not.** `Config.forward_sessions` gates
only the POST to canopy-web. Off means events are accepted and dropped, so the
plumbing can be installed and watched before it carries anything.

**Live events are never persisted.** They carry `index = -1`, which the server
treats as view-only, so the durable record stays exactly one thing: the
transcript. That is what makes it safe for this path to drop events freely.
"""
from __future__ import annotations

import errno
import json
import logging
import os
import socket
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from canopy_transcript import (
    TURN_END_EVENTS,
    activity_for_hook,
    events_for_hook,
    hook_retires_menu,
    hook_settles_permission,
    marker_from_hook,
    menu_from_hook,
    menu_from_permission_request,
    turn_ended_without_stop,
)
from canopy_transcript.api_error import api_error_at_transcript_end
from canopy_transcript.signed_out import answered_at_transcript_end, signed_out_at_transcript_end
from canopy_transcript.usage_limit import limit_at_transcript_end


#: The hooks after which a session's transcript tail says how its turn ended: a turn's
#: end (Stop, or StopFailure on an API error), and the idle Notification after it.
TURN_CHECK_EVENTS = (*TURN_END_EVENTS, "Notification")

def _cap_from_stop_failure(payload: dict) -> tuple[str, str] | None:
    """(key, cap message) from a StopFailure whose `error` is `rate_limit`, when the
    transcript tail did not show the cap record (not flushed yet, or a CLI that wrote
    it differently). The hook's own `error` is Claude Code's classification, not
    text an agent wrote, so it is as trustworthy as the record's flag. Keyed by
    session and text, so a re-read of the same failure acts once."""
    if payload.get("hook_event_name") != "StopFailure" or payload.get("error") != "rate_limit":
        return None
    text = str(payload.get("last_assistant_message") or payload.get("error_details")
               or "usage limit reached")
    return f"stopfailure:{payload.get('session_id') or ''}:{text}", text


#: A session in-turn that no hook has spoken for in this long no longer holds the Mac awake.
AWAKE_SILENCE_LIMIT = 3 * 3600


def keep_awake_for(pid: int, spawn=None):
    """`caffeinate -i -w pid`: block idle sleep until `pid` exits (so a killed runner lets
    go too). Idle sleep only — closing the lid still sleeps, which macOS does not let an
    app stop. None off macOS or when it cannot start. Mirrors canopy_listen's recorder."""
    if sys.platform != "darwin" or not shutil.which("caffeinate"):
        return None
    try:
        return (spawn or subprocess.Popen)(
            ["caffeinate", "-i", "-w", str(pid)],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except OSError:
        logger.warning("could not keep the Mac awake; it may sleep mid-turn")
        return None


class _Server(ThreadingHTTPServer):
    """ThreadingHTTPServer, but a held port is REFUSED on Windows too.

    It sets SO_REUSEADDR, which on POSIX only skips TIME_WAIT but on Windows lets a
    second socket bind a port another process is listening on — so a second runner
    silently shared the hook port instead of falling back to a free one, and the two
    ate each other's hooks (found by the Windows CI). Windows' own
    SO_EXCLUSIVEADDRUSE is the POSIX meaning."""
    allow_reuse_address = os.name != "nt"

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET,
                                   getattr(socket, "SO_EXCLUSIVEADDRUSE", -5), 1)
        super().server_bind()

# Mirrors `hooks.ANSWERED` — imported lazily there to keep this module free of
# the runner's CDP/emdash imports, which is what lets it unit-test standalone.
ANSWERED = "answered"
NO_DIALOG = "no_dialog"
UNMODELLED = "unmodelled"

logger = logging.getLogger("canopy_runner.hooks")

# A hook body is one tool call — the largest realistic one is a big tool result,
# and the payloads measured on a live session were ~800 bytes. This is a sanity
# bound against a runaway body, not a working limit.
MAX_BODY_BYTES = 4 * 1024 * 1024


class HookListener:
    """Owns the loopback server and the cwd -> session mapping.

    `resolve_session(cwd)` is injected rather than imported so this module stays
    testable without the runner's client, binding cache, or a live server.
    """

    def __init__(self, *, port: int, nonce: str, resolve_session, forward,
                 read_menu=None, resolve_task=None, menu_store=None,
                 on_usage_limit=None, on_stop=None, on_signed_out=None, on_answered=None,
                 on_api_error=None, on_capped_session=None, keep_awake=None):
        self.port = port
        self.nonce = nonce
        # Injected: called with a `Stop` payload and its (project, task) keys —
        # how a caller's session's `For <Agent>'s owner:` line reaches its turn
        # Never allowed to slow or fail the hook.
        self._on_stop = on_stop
        # Injected: called with Claude Code's cap message when ANY session on this
        # box ends on a usage cap. Every session here shares the box's one Claude
        # login, so one capped session means the whole runner is capped — the
        # caller pauses it until the reset. Fired once per cap record.
        self._on_usage_limit = on_usage_limit
        self._last_cap_record = ""
        # Injected: called with (payload, keys, cap message, cap record id) right after
        # `on_usage_limit` paused the box, so a canopy turn whose session the cap
        # answered can go back in the queue for another runner. Never when the pause
        # failed: canopy-web requeues only while this runner is paused.
        self._on_capped_session = on_capped_session
        # Injected, like `on_usage_limit`: called with the CLI's message when a
        # session here ends on "Not logged in · Please run /login" — the box's one
        # login is gone, so the box stops claiming — and `on_answered` when one
        # ends on a real reply, the proof it works again.
        self._on_signed_out = on_signed_out
        self._on_answered = on_answered
        self._last_signed_out_record = ""
        self._resolve_session = resolve_session
        self._forward = forward
        # Injected: cwd -> the (project, emdash task) keys the session report is
        # built on. Injected for the same reason `resolve_session` is — this
        # module stays testable with no emdash and no worktree on disk.
        #
        # Note it is NOT `resolve_session`: that one answers with a canopy session
        # id and can only do so for a session a viewer is attached to, which is
        # precisely the case a blocked-agent menu does not need.
        self._resolve_task = resolve_task
        # The live dialog per (project, task), captured from `PreToolUse`.
        # Written from listener threads and read from the report thread; dict
        # get/set on a str key is atomic under the GIL, and a menu arriving
        # one tick late is a non-event, so no lock.
        self._pending_menus: dict[tuple[str, str], dict] = {}
        # Where pending menus survive a restart. The hook that raised a dialog
        # fires exactly once, so without this a restart does not merely FORGET a
        # live menu — the next report ships `question: null` and actively RETIRES
        # it server-side, and nothing can ever rediscover it: no hook re-fires,
        # and the transcript will not carry the ask until it is answered. The
        # runner auto-updates itself, so restarts are routine, not rare.
        self._menu_store = menu_store
        # Sessions with a turn in flight: added on `UserPromptSubmit`, dropped on
        # `Stop`. This is what tells a real dialog apart from an idle prompt —
        # see `_track_menu`. Deliberately NOT persisted: after a restart we
        # genuinely do not know, and the safe answer there is silence.
        self._in_turn: set[tuple[str, str]] = set()
        # Injected: called with (payload, keys, text) when a session mid-turn ends on a
        # generic API error (not a cap, not signed out) — "went to sleep mid-response", a
        # 5xx, a dropped connection. Once per error record.
        self._on_api_error = on_api_error
        self._last_api_error_record = ""
        # While any session is in-turn the Mac is held awake: `keep_awake(pid)` returns
        # a handle with `.terminate()` (or None), defaulting to `caffeinate`. When each
        # in-turn key was last heard from, so a session that died with no `Stop` cannot
        # hold the Mac awake forever.
        self._keep_awake = keep_awake or keep_awake_for
        self._awake = None
        self._in_turn_seen: dict[tuple[str, str], float] = {}
        if menu_store is not None:
            try:
                self._pending_menus.update(menu_store.load())
            except Exception:  # noqa: BLE001 — a bad store must not stop the listener
                logger.debug("could not restore pending menus", exc_info=True)
        # Injected: given a cwd, return the dialog on that session's screen (or
        # None). Injected rather than imported so this module stays testable
        # without CDP, emdash, or a live terminal — and so a runner with no CDP
        # simply reports "blocked" with no menu instead of failing.
        self._read_menu = read_menu
        self._server: ThreadingHTTPServer | None = None
        self.received = 0
        self.forwarded = 0
        self.dropped_unknown_cwd = 0

    # -- request handling (pure enough to unit-test directly) ----------------

    def handle_payload(self, payload: dict) -> str:
        """Process one hook payload. Returns a short outcome string, for logs
        and tests. Never raises — the caller must answer 200 regardless."""
        self.received += 1
        try:
            # BEFORE every gate below. A dialog is state this box holds for the
            # session report to read, not an event to ship — so it must survive
            # `forward_sessions` being off, and it must be recorded even for a
            # hook kind that forwards nothing.
            self._check_api_error(payload)   # before `_track_menu` retires the turn
            self._track_menu(payload)
            self._sync_awake()
            self._check_usage_limit(payload)
            self._check_signed_out(payload)
            self._note_stop(payload)
            activity = activity_for_hook(payload)
            if activity is not None:
                cwd = payload.get("cwd") or ""
                session_id = self._resolve_session(cwd)
                if not session_id:
                    self.dropped_unknown_cwd += 1
                    return "unknown-cwd"
                if not self._forward():
                    return "not-forwarding"
                # A state transition, not a chat row: index -1 so it is never
                # persisted, and a dedicated kind the server maps to a status
                # frame rather than a message.
                #
                # "blocked" alone is not actionable away from the keyboard — it
                # says somebody is wanted, not what is being asked. Only on
                # `blocked` do we go and LOOK at the screen, because that read
                # costs a CDP round trip and this is the one state where the
                # agent has stopped and is waiting.
                payload_out: dict = {}
                if activity == "blocked" and self._read_menu is not None:
                    menu = self._safe_read_menu(cwd)
                    if menu is not None:
                        payload_out["menu"] = menu
                self._send(session_id, [{"kind": f"activity:{activity}",
                                         "seq": -1, "index": -1,
                                         "payload": payload_out}])
                self.forwarded += 1
                return f"activity:{activity}"
            events = events_for_hook(payload)
            if not events:
                return "ignored"          # not a forwarded event kind
            cwd = payload.get("cwd") or ""
            session_id = self._resolve_session(cwd)
            if not session_id:
                # Hooks are installed at USER level, so they fire for every
                # Claude Code session on this machine — including ones canopy
                # knows nothing about. Dropping them here is the expected path,
                # not an error.
                self.dropped_unknown_cwd += 1
                return "unknown-cwd"
            if not self._forward():
                return "not-forwarding"   # accepted and dropped, by configuration
            self._send(session_id, events)
            self.forwarded += 1
            return "forwarded"
        except Exception:  # noqa: BLE001 — a hook must never see a failure
            logger.debug("hook handling failed (non-fatal)", exc_info=True)
            return "error"

    def _note_stop(self, payload: dict) -> None:
        if self._on_stop is None or self._resolve_task is None \
                or payload.get("hook_event_name") != "Stop":
            return
        try:
            keys = self._resolve_task(payload.get("cwd") or "")
            if keys:
                self._on_stop(payload, keys)
        except Exception:  # noqa: BLE001 — a hook must never see a failure
            logger.debug("stop handling failed (non-fatal)", exc_info=True)

    def _check_api_error(self, payload: dict) -> None:
        """Did a canopy-launched session's turn just end on an API error?

        Same reading as `_check_usage_limit`: the transcript tail's `isApiErrorMessage`
        record, never the hook's text; a cap and a signed-out login are excluded (they
        pause the box instead). Only for a session this listener saw start a turn, so a
        human's own session never raises a failure. Checked before `_track_menu`, which
        drops the session from `_in_turn` on this very notification."""
        if self._on_api_error is None or self._resolve_task is None:
            return
        if payload.get("hook_event_name") not in TURN_CHECK_EVENTS:
            return
        path = payload.get("transcript_path")
        if not isinstance(path, str) or not path:
            return
        try:
            keys = self._resolve_task(payload.get("cwd") or "")
            if not keys or not any(k in self._in_turn for k in keys):
                return
            hit = api_error_at_transcript_end(path)
            if hit is None or (hit[0] and hit[0] == self._last_api_error_record):
                return
            self._last_api_error_record = hit[0]
            self._on_api_error(payload, keys, hit[1])
        except Exception:  # noqa: BLE001 — a hook must never see a failure
            logger.warning("api-error check failed (non-fatal)", exc_info=True)

    def _sync_awake(self) -> None:
        """Hold the Mac awake exactly while some session is in-turn."""
        try:
            now = time.monotonic()
            for key in list(self._in_turn):
                if now - self._in_turn_seen.get(key, now) > AWAKE_SILENCE_LIMIT:
                    self._in_turn.discard(key)
            for key in list(self._in_turn_seen):
                if key not in self._in_turn:
                    del self._in_turn_seen[key]
            if self._in_turn and self._awake is None:
                self._awake = self._keep_awake(os.getpid())
            elif not self._in_turn and self._awake is not None:
                holder, self._awake = self._awake, None
                holder.terminate()
        except Exception:  # noqa: BLE001 — a hook must never see a failure
            logger.debug("keep-awake sync failed (non-fatal)", exc_info=True)

    def _check_usage_limit(self, payload: dict) -> None:
        """Did this session's turn just end on a Claude usage cap?

        Checked on `Stop` and `Notification` — the cap is written as an API-error
        record, and like the 500s `turn_ended_in_api_error` handles, it may end
        the turn with no `Stop`, leaving only the idle notification. Reads the
        transcript tail, never the hook's own text: only Claude Code's
        `isApiErrorMessage` record counts, so an agent WRITING about limits
        cannot park the box. Not gated on canopy knowing the session — a cap in
        a human's own session on this login caps canopy's turns just the same.
        """
        if self._on_usage_limit is None:
            return
        if payload.get("hook_event_name") not in TURN_CHECK_EVENTS:
            return
        path = payload.get("transcript_path")
        if not isinstance(path, str) or not path:
            return
        try:
            hit = limit_at_transcript_end(path) or _cap_from_stop_failure(payload)
            if hit is None or hit[0] == self._last_cap_record:
                return
            self._last_cap_record = hit[0]
            self._on_usage_limit(hit[1])
            if self._on_capped_session is not None and self._resolve_task is not None:
                keys = self._resolve_task(payload.get("cwd") or "")
                if keys:
                    self._on_capped_session(payload, keys, hit[1], hit[0])
        except Exception:  # noqa: BLE001 — a hook must never see a failure
            logger.warning("usage-limit check failed (non-fatal)", exc_info=True)

    def _check_signed_out(self, payload: dict) -> None:
        """Did this session's turn just end on the CLI saying it is not signed in —
        or on a real reply? Same reading as `_check_usage_limit`: the transcript
        tail, the API-error flag, any session on the box."""
        if self._on_signed_out is None and self._on_answered is None:
            return
        if payload.get("hook_event_name") not in TURN_CHECK_EVENTS:
            return
        path = payload.get("transcript_path")
        if not isinstance(path, str) or not path:
            return
        try:
            hit = signed_out_at_transcript_end(path)
            if hit is not None:
                if hit[0] != self._last_signed_out_record and self._on_signed_out is not None:
                    self._last_signed_out_record = hit[0]
                    self._on_signed_out(hit[1])
            elif self._on_answered is not None and answered_at_transcript_end(path):
                self._on_answered()
        except Exception:  # noqa: BLE001 — a hook must never see a failure
            logger.warning("signed-out check failed (non-fatal)", exc_info=True)

    def _track_menu(self, payload: dict) -> None:
        """Hold, or drop, the dialog this session is waiting on.

        This is the ONLY producer that sees a menu while it is still up. The
        transcript cannot: Claude Code writes the `AskUserQuestion` tool_use
        record when the dialog is ANSWERED, so `pending_question` is structurally
        blind to a live one (39 records across 60 transcripts on a live box, all
        already answered, zero pending). The screen reader can, but
        only by driving CDP, which clicks the task and steals focus, so it can
        never run on a cadence.
        """
        if self._resolve_task is None:
            return
        try:
            keys = self._resolve_task(payload.get("cwd") or "")
            if not keys:
                return
            menu = menu_from_hook(payload) or menu_from_permission_request(payload)
            retire = menu is None and hook_retires_menu(payload)
            # Only the call it asked about ends a permission menu: a sibling in
            # the same batch can finish while the dialog is still up.
            settled = [k for k in keys
                       if hook_settles_permission(self._pending_menus.get(k), payload)]
            if settled:
                for key in settled:
                    self._pending_menus.pop(key, None)
                self._persist()
            # A `Notification` says a human is wanted but cannot say what is being
            # asked — no options, no command. It is recorded ONLY where nothing
            # better is already held: a real menu is strictly more useful, and
            # letting a notification overwrite one would replace buttons that work
            # with words that do not.
            # Turn state first — a Notification's meaning depends on it.
            event = payload.get("hook_event_name")
            now = time.monotonic()
            for k in keys:
                if k in self._in_turn or event == "UserPromptSubmit":
                    self._in_turn_seen[k] = now
            if event == "UserPromptSubmit":
                self._in_turn.update(keys)
            elif event in TURN_END_EVENTS:
                self._in_turn.difference_update(keys)
            elif (event == "Notification"
                    and any(k in self._in_turn for k in keys)
                    and turn_ended_without_stop(payload)):
                # The turn endings that fire no `Stop`: an API error, which Claude
                # Code writes as an assistant message before returning to the
                # prompt, and a hook's `continue: false`. Without this the session
                # stays marked in-turn forever and the
                # NEXT idle notification — the ordinary one, sixty seconds later
                # — is read as an agent asking a question. It is not: there is no
                # dialog on the screen, so the "Waiting on you" it raises can be
                # neither answered nor typed past. Correcting the turn STATE
                # rather than suppressing this one marker is deliberate: every
                # later notification on the same session was wrong too.
                self._in_turn.difference_update(keys)

            # A `Notification` fires for two different things: an agent stopping
            # MID-TURN to ask a human, and a prompt simply sitting idle after a
            # turn ends. Only the first is somebody waiting on you. Treating both
            # as blocked put four merely-idle sessions on the fleet's "waiting on
            # you" list within minutes of shipping it — and a
            # badge that counts every idle session is a badge nobody reads.
            #
            # The discriminator is turn STATE, not the message text: an idle
            # notification arrives after `Stop`, a real one between
            # `UserPromptSubmit` and `Stop`. Parsing the wording would be
            # guessing at strings Claude Code is free to change; this is observed.
            #
            # Fails closed. If we never saw the turn start (a runner restarted
            # mid-turn), a real permission prompt is missed rather than a false
            # "blocked" raised — silence costs a menu, noise costs the signal.
            marker = None
            if menu is None and not retire and any(k in self._in_turn for k in keys):
                marker = marker_from_hook(payload)
            if menu is None and marker is None and not retire:
                return
            for key in keys:
                if menu is not None:
                    self._pending_menus[key] = menu
                elif retire:
                    self._pending_menus.pop(key, None)
                elif key not in self._pending_menus:
                    self._pending_menus[key] = marker
            self._persist()
        except Exception:  # noqa: BLE001 — a hook must never see a failure
            logger.debug("menu tracking failed (non-fatal)", exc_info=True)

    def pending_menu(self, project: str, task: str) -> dict | None:
        """The dialog this session is waiting on, or None."""
        return self._pending_menus.get((project or "", task or ""))

    def note_answer(self, keys, outcome: str, note: str = "", screen=None) -> None:
        """Reconcile the cached menu against what the terminal actually showed.

        **The rule, and it is the whole state model in one line:** a tap always
        reconciles the cache to the authority. The dialog lives on a terminal;
        everything else — this dict, the store, `RunnerBinding.pending_question`,
        the phone — is a copy. The tap is the one moment both are in hand, so it
        is where they are made to agree.

            could we read the screen?
              yes -> the screen wins. Clear if it showed nothing, REPLACE if it
                     showed a different dialog. Never keep a cache the authority
                     has just contradicted.
              no  -> keep the cache and say why we could not check.

        That is what makes a refusal useful rather than merely honest: tapping a
        dialog somebody already answered removes it from your phone instead of
        leaving the buttons sitting there, and tapping one that CHANGED shows you
        what it changed to, so the next tap is against truth.

        `answer_error` therefore only ever rides a menu we are keeping — the
        outcomes where we could not consult the screen. A cleared menu carries no
        note by construction: there is no object left to hang it on, and the
        client knows it just tapped.
        """
        for key in keys or ():
            if outcome in (ANSWERED, NO_DIALOG):
                # ANSWERED: the key landed, the dialog is gone. NO_DIALOG: the
                # screen says there is nothing there — which is authoritative,
                # so the cache is wrong and goes.
                self._pending_menus.pop(key, None)
            elif screen is not None:
                # The screen showed a DIFFERENT dialog. Show that one.
                replaced = {**screen, "answer_note": note}
                held = self._pending_menus.get(key) or {}
                if outcome == UNMODELLED and "questions" not in screen \
                        and isinstance(held.get("questions"), list):
                    # A tabbed ask we could not drive: the screen draws one tab
                    # and so carries no `questions`, but it is the SAME ask. Drop
                    # the declared list and every retry is refused "none are
                    # held" — one bad match made a dialog unanswerable from the
                    # web for good.
                    replaced["questions"] = held["questions"]
                self._pending_menus[key] = replaced
            else:
                menu = self._pending_menus.get(key)
                if menu is not None:
                    self._pending_menus[key] = {**menu, "answer_error": outcome,
                                                "answer_note": note}
        self._persist()

    def _persist(self) -> None:
        """Best-effort. A store that cannot be written costs a restart's menus,
        which is exactly the status quo — never a hook's 200."""
        if self._menu_store is None:
            return
        try:
            self._menu_store.save(self._pending_menus)
        except Exception:  # noqa: BLE001
            logger.debug("could not persist pending menus", exc_info=True)

    def _safe_read_menu(self, cwd: str):
        """The dialog on this session's screen, or None.

        Never raises and never blocks the report: reading the screen means
        driving emdash over CDP, which can be slow, wedged, or looking at
        another task. A menu we fail to read costs the phone its buttons — the
        "blocked" state still ships, and the terminal can still answer.
        """
        try:
            return self._read_menu(cwd)
        except Exception:  # noqa: BLE001 — observability may never cost a turn
            logger.debug("could not read the menu for %s", cwd, exc_info=True)
            return None

    def _send(self, session_id: str, events: list[dict]) -> None:
        raise NotImplementedError  # set by `bind_sender`

    def bind_sender(self, send) -> None:
        """Inject the transport (the runner's client) after construction."""
        self._send = send

    # -- server lifecycle ----------------------------------------------------

    def start(self) -> None:
        if self.port <= 0 or self._server is not None:
            return
        listener = self

        class _Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                # Answer FIRST, work second: the hook's curl should never wait on
                # canopy-web, and its timeout should never become the agent's.
                token = self.headers.get("X-Canopy-Token", "")
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(min(length, MAX_BODY_BYTES)) if length else b""
                self.send_response(200)
                self.send_header("Content-Length", "0")
                self.end_headers()
                if token != listener.nonce:
                    logger.debug("hook rejected: bad nonce")
                    return
                try:
                    payload = json.loads(body or b"{}")
                except ValueError:
                    return
                if isinstance(payload, dict):
                    listener.handle_payload(payload)

            def log_message(self, *_args):  # silence BaseHTTPRequestHandler
                pass

        # Bound to 127.0.0.1 explicitly — never 0.0.0.0. This machine holds fleet
        # credentials; the listener must not be reachable off-box.
        #
        # The configured port is a PREFERENCE, not a contract: nothing outside
        # this process has to predict the number, because we WRITE it into
        # ~/.claude/settings.json ourselves. What it cannot be is machine-global.
        # Two accounts on one Mac each install their own settings.json pointing
        # at the same default 8787, so whichever runner starts first receives
        # BOTH accounts' hooks — and can only resolve its own emdash sessions,
        # so the other account's hooks are not merely lost but actively eaten as
        # "unknown-cwd". A loser that only logged a warning would run with live events
        # off forever (every restart of the second runner forwarding zero activity
        # events, and the chat UI's "running" indicator dead for every session that
        # runner drove). Taking a free port instead retires the whole collision
        # class.
        try:
            self._server = _Server(("127.0.0.1", self.port), _Handler)
        except OSError as exc:
            # Windows sockets report WSAEADDRINUSE (10048), not errno.EADDRINUSE, and
            # an exclusively held port can answer WSAEACCES (10013).
            if exc.errno not in (errno.EADDRINUSE, 10048, 10013):
                raise
            self._server = _Server(("127.0.0.1", 0), _Handler)
            taken, self.port = self.port, self._server.server_address[1]
            logger.warning(
                "hook port %d is held by another process; listening on :%d instead "
                "(the hook config is rewritten to match)", taken, self.port)
        threading.Thread(target=self._server.serve_forever, daemon=True,
                         name="hook-listener").start()
        logger.info("hook listener on 127.0.0.1:%d (forwarding=%s)",
                    self.port, self._forward())

    def stop(self) -> None:
        holder, self._awake = self._awake, None
        if holder is not None:
            holder.terminate()
        if self._server is not None:
            self._server.shutdown()
            self._server = None

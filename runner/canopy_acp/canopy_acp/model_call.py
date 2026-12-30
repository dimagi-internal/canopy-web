"""One plain model call for a host site, on this box's Claude subscription.

A site that calls canopy's mirror of Anthropic's API (canopy-web `apps/host_grants/site_claude.py`)
has its request answered by Claude Code here: signed in as it is for every turn, with no agent,
tool, plugin, project or saved session. Claude Code makes the call. This module never reads a
login's token or talks to Anthropic itself.

What the site asked for travels as Claude Code's documented `CLAUDE_CODE_EXTRA_BODY`, so messages,
tools and parameters go out as they were written. It must never go in as a prompt: there Claude
Code expands `@/path` into the file's contents and runs `/commands`, and the text is a stranger's.
Its answer is Anthropic's own event stream, which Claude Code prints as `stream_event`s.

Pure but for the subprocess: `cloud_runner` owns the credentials and the network (`Report`'s `post`).
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import signal
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable

#: Claude Code refuses a settings file over 2 MiB, and the request is JSON inside JSON.
SETTINGS_LIMIT = 2 * 1024 * 1024
#: Claude Code needs a prompt to start. The request's own `messages` replace it.
PLACEHOLDER_PROMPT = "."

#: Everything Claude Code would add to, change in or repeat of a request that is not its own.
QUIET = {
    "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
    "CLAUDE_CODE_DISABLE_ENVIRONMENT_INFO": "1",
    "CLAUDE_CODE_DISABLE_CURRENT_DATE": "1",
    "CLAUDE_CODE_DISABLE_ATTACHMENTS": "1",
    "CLAUDE_CODE_DISABLE_CLAUDE_MDS": "1",
    "CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1",
    # Omits the parameter, so a site that sets none gets the model's own default.
    "CLAUDE_CODE_DISABLE_THINKING": "1",
    "CLAUDE_CODE_NO_MODEL_FALLBACK": "1",
    "CLAUDE_CODE_DISABLE_REFUSAL_FALLBACK": "1",
    "CLAUDE_CODE_DISABLE_NONSTREAMING_FALLBACK": "1",
    # The site's SDK retries, as it would against Anthropic.
    "CLAUDE_CODE_MAX_RETRIES": "0",
}

_KINDS = {400: "invalid_request_error", 401: "authentication_error", 403: "permission_error",
          404: "not_found_error", 413: "request_too_large", 429: "rate_limit_error",
          500: "api_error", 504: "timeout_error", 529: "overloaded_error"}
#: What Claude Code puts before Anthropic's sentence.
_PREFIX = re.compile(r"^(?:Failed to authenticate\. )?API Error: (?:Request rejected \(\d+\) · |\d{3} )?")


#: How often the answer so far is sent, and how often a quiet one says it is alive.
SEND_SECONDS = 0.1
ALIVE_SECONDS = 15.0
#: What a call its runner could not finish before it left is told. Anthropic's SDKs ask again on it.
RESTARTING = {"status": 529, "type": "overloaded_error", "message": "the runner is restarting; try again"}


class TooLarge(Exception):  # noqa: N818 — an answer, not a fault
    pass


def system_text(system) -> str:
    """`system` as the one text Claude Code takes. Blocks keep their order; their
    `cache_control` is Claude Code's to place."""
    if isinstance(system, str):
        return system
    return "\n\n".join(b["text"] for b in system or [] if isinstance(b, dict) and isinstance(b.get("text"), str))


def write_request(folder: pathlib.Path, body: dict, betas: str = "") -> list[str]:
    """Put the request where Claude Code reads it; returns the CLI's arguments."""
    extra = {k: v for k, v in body.items() if k not in ("model", "system", "stream")}
    env = {**QUIET, "CLAUDE_CODE_EXTRA_BODY": json.dumps(extra, separators=(",", ":"))}
    if betas:
        env["ANTHROPIC_BETAS"] = betas
    settings = json.dumps({"env": env}).encode()
    if len(settings) > SETTINGS_LIMIT:
        raise TooLarge
    (folder / "settings.json").write_bytes(settings)
    (folder / "system.txt").write_text(system_text(body.get("system")))
    return ["-p", "--model", str(body["model"]),
            "--settings", str(folder / "settings.json"), "--system-prompt-file", str(folder / "system.txt"),
            "--tools", "", "--strict-mcp-config", "--setting-sources", "", "--disable-slash-commands",
            "--no-session-persistence", "--max-turns", "1",
            "--output-format", "stream-json", "--verbose", "--include-partial-messages"]


def error_of(result: dict) -> dict:
    """Anthropic's error, rebuilt from how Claude Code reports it: `{status, type, message}`."""
    status = result.get("api_error_status")
    status = status if isinstance(status, int) and 400 <= status < 600 else 502
    text = result.get("result") or " ".join(map(str, result.get("errors") or [])) or "Claude Code gave no answer"
    return {"status": status, "type": _KINDS.get(status, "api_error"),
            "message": _PREFIX.sub("", str(text))[:2000]}


def run(claude_bin: str, env: dict, body: dict, emit: Callable[[dict], bool], *, betas: str = "",
        timeout: float = 600) -> dict | None:
    """Make the call; `emit` gets each of Anthropic's events and returns False once nobody
    is listening. Returns None when an answer completed, else `error_of`'s error. The raw
    `result` line rides on it as `evt`, for the caller to read what it says of the login."""
    with tempfile.TemporaryDirectory(prefix="site-call-") as name:  # 0700, gone with the call
        folder = pathlib.Path(name)
        try:
            args = write_request(folder, body, betas)
        except TooLarge:
            return {"status": 413, "type": "request_too_large", "message": "the request is over 2 MB"}
        cwd = folder / "empty"
        cwd.mkdir()
        proc = subprocess.Popen([claude_bin, *args], cwd=cwd, env=env, stdin=subprocess.PIPE,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True,
                                start_new_session=True)
        late = threading.Event()

        def expire():
            late.set()
            _kill(proc)

        timer = threading.Timer(timeout, expire)
        timer.daemon = True
        timer.start()
        try:
            try:
                proc.stdin.write(PLACEHOLDER_PROMPT)
                proc.stdin.close()
            except OSError:
                pass  # it ended already; its output says why
            for line in proc.stdout:
                try:
                    evt = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(evt, dict):
                    continue
                if evt.get("type") == "stream_event" and isinstance(evt.get("event"), dict):
                    if not emit(evt["event"]):
                        return None
                    if evt["event"].get("type") == "message_stop":
                        # The one answer asked for. Left running, Claude Code would answer the
                        # site's tool call itself, or ask for more after `max_tokens`.
                        return None
                elif evt.get("type") == "result":
                    return {**error_of(evt), "evt": evt}
            if late.is_set():
                return {"status": 504, "type": "timeout_error", "message": f"no answer in {timeout:.0f} s"}
            return {"status": 502, "type": "api_error", "message": "Claude Code ended without an answer"}
        finally:
            timer.cancel()
            _kill(proc)
            proc.stdout.close()
            proc.wait()


def _kill(proc: subprocess.Popen) -> None:
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        pass


class Report:
    """Sends a call's events to canopy-web in numbered parts, from a thread of its own so the
    model's stream never waits on the network."""

    def __init__(self, post: Callable[[dict], tuple]):
        self._post = post  # one part's body -> (HTTP status, answer)
        self._events: list[dict] = []
        self._lock = threading.Lock()
        self._over = threading.Event()
        self._error: dict | None = None
        self.listening = True
        self.sent_any = False
        self._thread = threading.Thread(target=self._loop, daemon=True, name="site-call-report")
        self._thread.start()

    def emit(self, event: dict) -> bool:
        self.sent_any = True
        with self._lock:
            self._events.append(event)
        return self.listening

    def finish(self, error: dict | None) -> None:
        self._end(error)
        self.join(60)

    def restarting(self) -> None:
        """The runner leaves before the answer ended: say so, whatever the call says later."""
        self._end(RESTARTING)

    def join(self, seconds: float) -> None:
        self._thread.join(seconds)

    def _end(self, error: dict | None) -> None:
        with self._lock:
            if not self._over.is_set():  # the first to end the call says how it ended
                self._error = error and {k: error[k] for k in ("status", "type", "message")}
                self._over.set()

    def _loop(self) -> None:
        # The first part goes at once: it tells the site its call was taken.
        seq, last = 0, float("-inf")
        while self.listening:
            over = self._over.wait(SEND_SECONDS)
            with self._lock:
                events, self._events = self._events, []
            if not (events or over or time.monotonic() - last >= ALIVE_SECONDS):
                continue
            status, body = self._post({"seq": seq, "events": events, "done": over,
                                       "error": self._error if over else None})
            seq, last = seq + 1, time.monotonic()
            # Not retried: canopy-web may have had it, and a part twice reads as one lost.
            self.listening = status == 200 and bool((body or {}).get("listening"))
            if over:
                return

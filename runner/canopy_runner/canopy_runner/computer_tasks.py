"""Tasks that wait for this computer: ask its owner, and pass on what they said.

canopy-web keeps the tasks put on this computer (`apps/harness/task_computers.py`) and answers the ones to ask about now
in `/sync`, under `sections.computer_tasks`. Each gets a native dialog: Start, Later, or Open the card in the browser.
The answer goes back to canopy-web, which starts the turn, pinned here; this module starts nothing itself.

One dialog at a time, on its own thread, so the tick never waits for a person. A dialog nobody answers closes itself and
says so, and canopy-web asks again later. Later is the default button: a Return typed at something else starts nothing.
Off on a computer with no desktop session: the dialog cannot be shown, which counts as no answer.
"""
from __future__ import annotations

import logging
import os
import subprocess
import threading
import webbrowser

from . import platform_jobs

logger = logging.getLogger("canopy_runner")

SECTION = "computer_tasks"
START, LATER, OPENED, NO_ANSWER = "start", "later", "opened", "no_answer"
#: How long a dialog stays up.
SHOW_SECONDS = 15 * 60

# argv: the message, then the seconds. The words are arguments, never part of the script.
_APPLESCRIPT = """on run argv
    try
        set r to display dialog (item 1 of argv) with title "Canopy: a task for this computer" ¬
            buttons {"Open the card", "Later", "Start"} default button "Later" ¬
            giving up after ((item 2 of argv) as integer)
    on error
        return "no_answer"
    end try
    if gave up of r then return "no_answer"
    return button returned of r
end run"""

# Yes/No/Cancel (3), a question (32), No as the default (256). The message is read from stdin.
_POWERSHELL = r"""
$msg = [Console]::In.ReadToEnd()
try {
  $w = New-Object -ComObject WScript.Shell
  $r = $w.Popup($msg, $env:CANOPY_DIALOG_TIMEOUT -as [int], "Canopy: a task for this computer", 3 + 32 + 256)
} catch { Write-Output "no_answer"; exit 0 }
switch ($r) {
  6       { Write-Output "Start" }
  7       { Write-Output "Later" }
  2       { Write-Output "Open the card" }
  default { Write-Output "no_answer" }
}
"""
# A notice with one button, for a Start that started nothing.
_NOTICE = """on run argv
    display dialog (item 1 of argv) with title "Canopy: a task for this computer" ¬
        buttons {"OK"} default button "OK" giving up after ((item 2 of argv) as integer)
end run"""
_NOTICE_PS = r"""
$msg = [Console]::In.ReadToEnd()
$null = (New-Object -ComObject WScript.Shell).Popup($msg, $env:CANOPY_DIALOG_TIMEOUT -as [int], "Canopy: a task for this computer", 48)
"""
#: The words arrive as UTF-8, whatever the computer's code page.
_PS_UTF8 = "[Console]::InputEncoding = [Text.UTF8Encoding]::new($false)\n"
_WINDOWS_KEY = "\n\n[ Yes ] = Start     [ No ] = Later     [ Cancel ] = Open the card"
_SAID = {"Start": START, "Later": LATER, "Open the card": OPENED}

_lock = threading.Lock()
#: Tasks a dialog is up for, or is about to be. Emptied when its answer has reached canopy-web, or could not.
_asking: list[dict] = []


def message(row: dict) -> str:
    title = " ".join(str(row.get("title") or "").split())
    title = title[:197] + "…" if len(title) > 198 else title
    return (f"{row.get('agent') or 'Your agent'} has a task that waits for this computer:\n\n"
            f"{title}\n({row.get('key') or 'task'})\n\n"
            "Start runs it here now, in a new session. Later asks again in a few hours.")


def _show(msg: str, script: str, script_ps: str, seconds: int, run) -> str:
    """Show a dialog and wait; the button pressed, "" when it could not be shown."""
    env = None
    if platform_jobs.is_windows():
        cmd = ["powershell", "-NoProfile", "-NonInteractive", "-Command", _PS_UTF8 + script_ps]
        stdin, env = msg, {**os.environ, "CANOPY_DIALOG_TIMEOUT": str(seconds)}
    else:
        cmd, stdin = ["osascript", "-", msg, str(seconds)], script
    try:
        proc = run(cmd, input=stdin, capture_output=True, encoding="utf-8", errors="replace", timeout=seconds + 30,
                   **({"env": env} if env else {}), **platform_jobs.no_window())
    except (OSError, ValueError, subprocess.SubprocessError):
        return ""
    return (proc.stdout or "").strip()


def ask(row: dict, *, seconds: int = SHOW_SECONDS, run=subprocess.run) -> str:
    """Show the dialog and wait. One of START, LATER, OPENED, NO_ANSWER."""
    key = _WINDOWS_KEY if platform_jobs.is_windows() else ""
    return _SAID.get(_show(message(row) + key, _APPLESCRIPT, _POWERSHELL, seconds, run), NO_ANSWER)


def tell(row: dict, problem: str, *, run=subprocess.run) -> None:
    """Start started nothing: say why, where they pressed it."""
    _show(f"{row.get('key') or 'The task'} did not start: {problem or 'canopy could not be reached. It asks again later.'}",
          _NOTICE, _NOTICE_PS, 60, run)


def _ask_all(client, runner_id: str, ask_fn, open_url, tell_fn) -> None:
    while True:
        with _lock:
            row = _asking[0] if _asking else None
        if row is None:
            return
        said = ""
        try:
            said = ask_fn(row)
            if said == OPENED and str(row.get("url") or "").startswith("https://"):
                open_url(row["url"])
            answer = client.answer_computer_task(runner_id, row["id"], said) or {}
            if said == START and not answer.get("started"):
                logger.warning("task %s did not start here: %s", row.get("key"), answer.get("problem"))
                tell_fn(row, str(answer.get("problem") or "it was already answered"))
        except Exception:  # noqa: BLE001 — unanswered: canopy-web still has it, and the next `/sync` asks again
            logger.warning("task %s: the answer did not reach canopy", row.get("key"), exc_info=True)
            if said == START:
                tell_fn(row, "")
        with _lock:
            _asking.pop(0)
            if not _asking:
                return


def observe(client, runner_id: str, *, ask_fn=ask, open_url=webbrowser.open, tell_fn=tell, spawn=None) -> None:
    """Queue what `/sync` newly answered, and show it. Cheap when there is nothing."""
    rows = [r for r in client.sync_section(SECTION) if isinstance(r, dict) and r.get("id")]
    if not rows:
        return
    with _lock:
        idle = not _asking
        held = {r["id"] for r in _asking}
        _asking.extend(r for r in rows if r["id"] not in held)
    if idle:
        start = spawn or (lambda fn: threading.Thread(target=fn, daemon=True, name="canopy-computer-tasks").start())
        start(lambda: _ask_all(client, runner_id, ask_fn, open_url, tell_fn))

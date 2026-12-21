"""The hook-driven half of a live session: tool events, and the dialog a blocked
agent is waiting on.

Claude Code fires a hook per tool call straight to a loopback listener this
runner owns — the LIVE half of a session's record (the transcript is complete
but lags, so it cannot drive a view you are actively watching).

Menu ANSWERING lives here rather than in `menu.py` because it is hook-shaped:
it resolves a cwd/session_key to an emdash task. `menu.py` stays the pure
parser, which is what keeps this dependency one-directional."""
from __future__ import annotations

import datetime as dt
import json
import logging
import threading
import time
import uuid
from pathlib import Path

import canopy_transcript as transcript_core
from canopy_transcript.usage_limit import reset_at

from . import cdp_control, hook_install, menu, startup_watch
from .menu_store import MenuStore
from .client import Client
from .config import Config

logger = logging.getLogger("canopy_runner")


# --- Live hook events -------------------------------------
#
# Claude Code fires a hook per tool call straight to a loopback listener this
# runner owns. That is the LIVE half of a session's record: the transcript is
# complete but lags (the docs say so explicitly), so it cannot drive a view you
# are actively watching. The transcript remains the durable record, which is
# what makes it safe for this path to drop events freely.
#
# `{(project, session_key): session_id}`, refreshed from the stream sync each
# tick — the hook reports a cwd, and this is what turns that back into a canopy
# Session.
_hook_sessions: dict[tuple[str, str], str] = {}
_hook_listener = None


# None, NOT 0.0: `time.monotonic()` is near zero early in a process's life, so
# seeding this with 0.0 reads as "already reported just now" and suppresses the
# first report for a whole window — exactly when you are watching for it, because
# you have just turned the feature on. Found on the first live enablement; the
# original test hid it by starting its fake clock at 10,000.
_last_hook_report: float | None = None
# Same cadence as the idle-cycle line: often enough to answer "is it working?"
# without turning a busy agent into a log flood.
HOOK_REPORT_SECONDS = 300


def maybe_report_hooks(now_fn=time.monotonic) -> None:
    """Log what the hook listener has seen.

    Without this the live path is unobservable from the runner side: events are
    accepted, resolved and forwarded entirely silently, so "is it working?" can
    only be answered from the server's logs — which is exactly the question you
    have when you cannot reach them. Counters are cumulative since start.
    """
    global _last_hook_report
    listener = _hook_listener
    if listener is None:
        return
    if _last_hook_report is not None and now_fn() - _last_hook_report < HOOK_REPORT_SECONDS:
        return
    if listener.received == 0:
        # Nothing has fired yet; silence is the honest report — and crucially we
        # do NOT stamp, or an idle tick right after startup burns the whole
        # window and the first real report waits 5 minutes behind it.
        return
    _last_hook_report = now_fn()
    logger.info(
        "hooks: %d received, %d forwarded, %d dropped (cwd not a session we back), "
        "forwarding=%s",
        listener.received, listener.forwarded, listener.dropped_unknown_cwd,
        listener._forward(),
    )


def user_settings_path() -> Path:
    """The account-wide Claude Code settings this runner points its hooks from.

    One function, not two inline `Path.home()` literals, so a test suite can
    redirect it: a suite that starts a listener on an ephemeral port and writes
    THAT into the developer's real settings.json would, on a runner box, re-point
    every live session's hooks at a dead port until the daemon's next tick
    repaired it."""
    return Path.home() / ".claude" / "settings.json"


def ensure_hook_config(settings_path=None) -> bool:
    """Re-point the hook config at the live listener if it has drifted. Returns
    True if it was repaired.

    `install` runs ONCE, at startup — but `~/.claude/settings.json` is one file
    per ACCOUNT, shared by every runner instance and every Claude Code session on
    it, so whatever writes last wins permanently. The free-port fallback is
    itself such a writer: a second instance that loses the port race takes an
    ephemeral port and re-points the account's hooks at itself. When that
    instance exits, every hook on the account curls a port nothing is listening
    on — the live-events-off failure the fallback exists to prevent, arriving by
    a different port. Example: runner on :8788, config on :49366,
    nothing bound there.

    So the config is treated as observed state that converges, not as a fact
    declared once — the same shape as `capabilities["projects"]` (reported, never
    typed) and session liveness (polled, self-healing). One small read per tick
    buys an invariant that repairs itself within a poll no matter who wrote over
    it.

    Deliberately NOT folded into `maybe_report_hooks`: that returns early while
    `received == 0`, and "no hooks are arriving" is precisely the condition being
    healed, so the repair would be unreachable exactly when it is needed.
    """
    listener = _hook_listener
    if listener is None or listener.port <= 0:
        return False
    path = settings_path or user_settings_path()
    if hook_install.is_current(path, port=listener.port, nonce=listener.nonce):
        return False
    if not hook_install.install(path, port=listener.port, nonce=listener.nonce):
        return False
    logger.warning(
        "hook config no longer pointed at this listener (something else wrote %s); "
        "re-pointed it at :%d", path, listener.port)
    return True


def resolve_hook_session(cwd: str) -> str:
    """A hook's cwd -> canopy session id, or "" if this isn't a session we back.

    Hooks are installed at USER level, so they fire for every Claude Code
    session on the machine. Most are not ours; returning "" is the expected
    path, not a failure.
    """
    if not cwd:
        return ""
    parsed = transcript_core.parse_emdash_worktree(cwd, home=Path.home())
    if parsed is None:
        return ""
    project, task = parsed
    # The worktree dir may carry emdash's random de-dupe suffix, so try the exact
    # name first and the stripped one second — matching against sessions we
    # actually know rather than guessing which it is.
    for candidate in transcript_core.emdash_task_candidates(task):
        session_id = _hook_sessions.get((project, candidate))
        if session_id:
            return session_id
    return ""


def hook_project_task_keys(cwd: str, *, home: Path | None = None) -> list[tuple[str, str]]:
    """This cwd as the (project, emdash task) keys the session report looks up by.

    **Deliberately does NOT consult `_hook_sessions`.** That map is rebuilt
    wholesale from `sync_streams`, which returns only the sessions a VIEWER is
    attached to — so keying a menu off it would capture one exactly when somebody
    already had the chat open, and lose it in every case that matters. You go and
    look BECAUSE the session stopped; the menu has to be there before you arrive.
    Keying off it would repeat the viewer-attached-only mistake one layer down.

    Nothing here needs a canopy session id anyway: the report is keyed by
    (project, emdash task), and the worktree path carries both.

    Returns every candidate because the directory may carry emdash's random
    de-dupe suffix and the cwd alone cannot say which form the report uses. They
    are all derived from this one path, so at most one is ever queried — storing
    under each is a spelling, not an ambiguity.

    Still (project, task) and never the task alone: emdash task names are not
    unique across projects, and a menu attached to the wrong session puts
    somebody else's buttons on your phone.
    """
    if not cwd:
        return []
    parsed = transcript_core.parse_emdash_worktree(cwd, home=home or Path.home())
    if parsed is None:
        return []
    project, task = parsed
    return [(project, c) for c in transcript_core.emdash_task_candidates(task) if c]


def note_answer_outcome(session_key: str, outcome: str, screen=None) -> None:
    """Record a tap's outcome against the menu it was aimed at.

    Keyed by emdash task name across every project, because a `menu_answer` frame
    carries only the session_key — and a menu is stored per (project, task). Task
    names are effectively unique within one box's open set; the alternative is
    threading the project through the control frame for a note that is only ever
    read beside the menu it is attached to.

    The startup-stall marker lives outside the listener (`startup_watch`), so the
    same authoritative outcomes retire it there too — otherwise the next report
    re-derives it and Cancel looks dead.
    """
    if outcome in (ANSWERED, NO_DIALOG):
        try:
            startup_watch.forget_task(session_key)
        except Exception:  # noqa: BLE001 — never cost the wake listener its socket
            logger.debug("could not drop the startup watch for %s", session_key, exc_info=True)
    listener = _hook_listener
    if listener is None or not session_key:
        return
    try:
        keys = [k for k in listener._pending_menus if k[1] == session_key]
        listener.note_answer(keys, outcome, ANSWER_NOTES.get(outcome, ""), screen=screen)
    except Exception:  # noqa: BLE001 — never cost the wake listener its socket
        logger.debug("could not record the answer outcome for %s", session_key, exc_info=True)


def prune_menus(open_tasks) -> None:
    """Drop any held menu whose emdash task is no longer open.

    A menu is now persisted across restarts, which is what makes it durable — and
    also what lets it outlive the thing it describes. Observed within hours of
    shipping the store: a session whose emdash task had been deleted still served
    six buttons to a phone, and pressing one could only ever fail.

    The session report is the right place to notice, because it is the one thing
    that already knows the WHOLE open set — the same wholesale-reconciliation
    property the server relies on for liveness. Absence here is a direct
    observation, not an inference.
    """
    listener = _hook_listener
    if listener is None:
        return
    try:
        keep = {t for t in open_tasks if t}
        stale = [k for k in listener._pending_menus if k[1] not in keep]
        if not stale:
            return
        for key in stale:
            listener._pending_menus.pop(key, None)
        listener._persist()
        logger.info("dropped %d pending menu(s) whose emdash task is gone", len(stale))
    except Exception:  # noqa: BLE001 — never break the report
        logger.debug("menu prune failed (non-fatal)", exc_info=True)


def pending_hook_menu(project: str, task: str):
    """The dialog this session is waiting on, per the hook listener, or None."""
    listener = _hook_listener
    if listener is None:
        return None
    try:
        return listener.pending_menu(project, task)
    except Exception:  # noqa: BLE001 — this runs inside the liveness report
        logger.debug("pending hook menu read failed for %s/%s", project, task, exc_info=True)
        return None


def hook_task_name(cwd: str) -> str:
    """The emdash task backing this cwd, or "" — the handle CDP drives by."""
    if not cwd:
        return ""
    parsed = transcript_core.parse_emdash_worktree(cwd, home=Path.home())
    if parsed is None:
        return ""
    project, task = parsed
    for candidate in transcript_core.emdash_task_candidates(task):
        if _hook_sessions.get((project, candidate)):
            return candidate
    return ""


# The two functions below take the CDP module as an argument so the whole
# chain — screen in, keystrokes out — is testable against a captured terminal
# with no emdash, no browser and no Playwright. The `cdp_control`-bound wrappers
# under them are what the runner actually calls.



def _scope(project: str) -> dict:
    """`project=` for a CDP call when known. Task names are unique per project
    only, so every keystroke and read is aimed by (project, task) when it can be.
    Omitted when empty so a stand-in CDP without the parameter still works."""
    return {"project": project} if project else {}


def read_hook_menu_from(cdp, task: str, *, cdp_port: int = 9222, project: str = ""):
    """The dialog on `task`'s screen as a plain dict, or None."""
    if not task:
        return None
    found = menu.find_menu(cdp.read_terminal(task, port=cdp_port, **_scope(project)))
    if found is None:
        return None
    return _menu_dict(found, source="screen")


# What became of a human's tap. Every one of these is reported back rather than
# logged and dropped: the server answers the phone `ok:true` the instant it
# relays the frame, so a refusal that stops here is indistinguishable from a
# press that worked — which IS the "clicking does nothing" bug, and it survived
# every fix to the causes underneath it.
ANSWERED = "answered"
NO_DIALOG = "no_dialog"          # nothing on screen — already answered, or gone
NOT_ON_MENU = "not_on_menu"      # stale numbering; the dialog changed under the tap
UNMODELLED = "unmodelled"        # a tabbed ask we could not match to its questions
WRONG_PANE = "wrong_pane"        # a shell tab is selected; keys would run in it
UNREACHABLE = "unreachable"      # CDP/emdash could not be driven at all
NO_SESSION = "no_session"        # the emdash task is gone — nothing to press a key in
AMBIGUOUS = "ambiguous_session"  # can't tell which project's same-named task it is

# Human-readable, and shown on the phone beside the menu that did not move. Kept
# here rather than in the client so all three surfaces say the same thing.
ANSWER_NOTES = {
    NO_DIALOG: "That dialog is no longer on screen — it may already have been answered.",
    NOT_ON_MENU: "The dialog changed before that reached it. Here is what it shows now.",
    UNMODELLED: "This ask has several questions and they could not be matched to what is "
                "on screen — answer it in emdash.",
    WRONG_PANE: "A shell tab is selected for this session in emdash. Switch it to the "
                "Claude tab and tap again.",
    UNREACHABLE: "Could not reach emdash on this runner to press the key.",
    NO_SESSION: "That session is no longer open in emdash, so there is nothing left to "
                "answer.",
    AMBIGUOUS: "More than one agent has a session with this name in emdash, and this "
               "runner could not tell which one you meant — answer it in emdash.",
}


def _menu_dict(found, *, source: str) -> dict:
    """A parsed screen dialog as the one shape every producer emits."""
    options = [{"number": o.number, "label": o.label} for o in found.options]
    # NOT named `menu`: that shadows the module of the same name for the whole
    # function, and the `menu.SUBMIT_TAB` read below then fails on a dict — but
    # only for a dialog that HAS a tab strip, because the comprehension guarding
    # it is empty otherwise. Caught by the tabbed round-trip test.
    payload = {
        "question": found.question,
        "title": found.title,
        "body": found.body,
        "selected": found.selected,
        "options": options,
        "source": source,
    }
    # `questions` only when the screen genuinely holds the WHOLE ask — one
    # answerable tab. The terminal draws one tab at a time, so with several the
    # other questions are not on it and any list we built here would be a
    # truthful-looking lie about a form the client would then let somebody
    # submit. Its absence is what makes the client fall back and the driver
    # refuse, which is the correct outcome for a dialog we cannot see all of.
    answerable = [t for t in found.tabs if t != menu.SUBMIT_TAB]
    if len(answerable) <= 1 and not found.is_review:
        payload["questions"] = [{
            "index": 0,
            "question": found.question,
            "header": found.title,
            "multi_select": found.is_multi_select,
            "options": options,
        }]
    return transcript_core.stamp_observed(payload)


def held_questions(session_key: str, project: str = "") -> list[dict]:
    """The declared questions of the ask this session is blocked on.

    The SCREEN cannot supply these: it draws one tab at a time, so the questions
    behind the other tabs are simply not on it. The hook payload carried the
    whole `AskUserQuestion` input, which is what the client rendered its form
    from, so driving the tabs means reading the same list back.
    """
    listener = _hook_listener
    if listener is None or not session_key:
        return []
    try:
        for (_project, task), held in listener._pending_menus.items():
            if task == session_key and (not project or _project == project) \
                    and isinstance(held, dict):
                questions = held.get("questions")
                return questions if isinstance(questions, list) else []
    except Exception:  # noqa: BLE001 — never cost the wake listener its socket
        logger.debug("could not read held questions for %s", session_key, exc_info=True)
    return []


def holds_permission_menu(session_key: str, project: str = "") -> bool:
    """Whether what this session is blocked on came from `PermissionRequest`."""
    listener = _hook_listener
    if listener is None or not session_key:
        return False
    try:
        for (_project, task), held in listener._pending_menus.items():
            if task == session_key and (not project or _project == project) \
                    and isinstance(held, dict):
                return bool(held.get("permission_call"))
    except Exception:  # noqa: BLE001 — never cost the wake listener its socket
        logger.debug("could not read the held menu for %s", session_key, exc_info=True)
    return False


def _drive_selections(cdp, session_key, current, questions, selections, cdp_port,
                      texts=None, project=""):
    """Walk a tabbed / multi-select dialog to a complete, submitted answer.

    One step per screen read (see `menu.plan_step`): press, re-read, decide
    again. That is what makes answering IDEMPOTENT on a surface whose number
    keys toggle — pressing the same answer twice converges on the same state
    instead of undoing it — and it is why the double delivery this system
    already performs (control frame, then poll tick) is now harmless.
    """
    seen: set = set()
    for _ in range(menu.MAX_STEPS):
        # A step that pressed keys and changed NOTHING means our model of this
        # screen is wrong, and repeating it just thrashes. Observed live: a
        # free-text step that silently missed its row left the driver toggling a
        # checkbox on and off until the step cap — 60 presses into somebody's
        # terminal to accomplish nothing. Stopping on a repeat state turns that
        # into one wasted press and an honest refusal.
        state = menu.screen_state(current)
        if state in seen:
            logger.warning("the dialog on %s stopped responding to the answer "
                           "(state repeated) — refusing to press further", session_key)
            return UNMODELLED, _menu_dict(current, source="screen")
        seen.add(state)

        keys = menu.plan_step(current, questions, selections, texts)
        if keys is None:
            # Nothing further we can justify pressing. If every question already
            # reads as answered this is success; otherwise the screen is not the
            # dialog we were told about.
            return (ANSWERED, None) if current.is_review else (UNMODELLED, _menu_dict(current, source="screen"))
        if keys:
            cdp.send_keys(session_key, keys, port=cdp_port, **_scope(project))
        current = menu.find_menu_settled(
            lambda: cdp.read_terminal(session_key, port=cdp_port, **_scope(project)))
        if current is None:
            # The dialog is gone, which for this path means it was submitted.
            return ANSWERED, None
    logger.warning("gave up driving the dialog on %s after %d steps",
                   session_key, menu.MAX_STEPS)
    return UNMODELLED, _menu_dict(current, source="screen") if current else None


def _answer_startup_trust(cdp, session_key, current, option, selections, *, cdp_port,
                          project=""):
    """A tap on the startup marker's trust button (`startup_watch.stall_marker`).

    Pressed only when the screen IS the folder-trust gate, and on its Yes row found
    by label. The Chrome offer, a permissions variant, or anything else on screen
    is refused with what it shows, and stays a decision made in emdash."""
    if selections is not None:
        flat = [n for picks in selections for n in (picks or [])]
        option = flat[0] if len(selections) == 1 and len(flat) == 1 else None
    if option is None or int(option) != startup_watch.TRUST_YES_NUMBER:
        logger.warning("trust answer %r for %s is not the trust button", option, session_key)
        return NOT_ON_MENU, _menu_dict(current, source="screen")
    yes = startup_watch.trust_yes_option(current)
    if yes is None:
        logger.warning("trust Yes for %s refused: the dialog on screen is not the "
                       "folder-trust prompt", session_key)
        return NOT_ON_MENU, _menu_dict(current, source="screen")
    cdp.send_keys(session_key, menu.answer_keys(yes.number, current), port=cdp_port,
                  **_scope(project))
    logger.info("answered the folder-trust prompt on %s with Yes (row %d)",
                session_key, yes.number)
    return ANSWERED, None


def answer_menu_with(cdp, session_key: str, option, *, selections=None, texts=None,
                     cdp_port: int = 9222, project: str = ""):
    """Press a human's answer into `session_key`'s terminal.

    Returns `(outcome, screen)` — the verdict, and what the terminal ACTUALLY
    showed when we looked (a menu dict, or None for "no dialog", or None when we
    could not look at all). The caller reconciles the cached menu against it.

    Re-reads the screen FIRST and refuses an option that is not on it. A menu can
    go stale between the phone rendering it and a thumb reaching it — and a
    NUMBER typed at a session no longer showing a dialog lands in its prompt,
    where the agent reads a bare "1" as an instruction. Double-taps and two
    people answering at once both land here.

    The outcome is RETURNED, never merely logged. A refusal here is correct and
    also invisible: the API already told the phone `ok:true`, so silence reads as
    success and the human taps again, and again. Telling them what happened is
    the difference between a button that failed and a button that lied.
    """
    # Re-read with a settle: a single read can catch the TUI mid-render, and
    # dropping a human's tap because the footer had not painted yet is a bug
    # they experience as "the button did nothing".
    current = menu.find_menu_settled(
        lambda: cdp.read_terminal(session_key, port=cdp_port, **_scope(project)))
    if current is None:
        logger.info("menu answer for %s ignored — no dialog on screen now", session_key)
        return NO_DIALOG, None

    # The startup marker's trust button was offered without seeing the screen, so
    # its number means nothing on its own: press the trust gate's Yes BY LABEL, or
    # nothing. Cancel (no option) falls through to the plain Esc below.
    if (option is not None or selections is not None) and startup_watch.offers_trust(session_key):
        return _answer_startup_trust(cdp, session_key, current, option, selections,
                                     cdp_port=cdp_port, project=project)

    # A structured answer (one list of chosen option numbers per question) is the
    # only thing that can complete a multi-select or a multi-question ask: there
    # the number key toggles a checkbox and the dialog waits on an explicit
    # Submit, so the single-key recipe below changes state and answers nothing.
    if selections is not None:
        questions = held_questions(session_key, project)
        if not questions:
            # Nothing declared to map onto — safe only when the screen itself is
            # the whole ask, which is exactly the one-question case.
            if len(selections) != 1:
                logger.warning("structured answer for %s has %d questions but none are held",
                               session_key, len(selections))
                return UNMODELLED, _menu_dict(current, source="screen")
            questions = [{"index": 0, "question": current.question,
                          "multi_select": current.is_multi_select}]
        outcome, screen = _drive_selections(
            cdp, session_key, current, questions, selections, cdp_port, texts,
            project=project)
        logger.info("answered the dialog on %s with %s (%s)", session_key,
                    selections, outcome)
        return outcome, screen

    number = None if option is None else int(option)
    if not current.allows(number):
        logger.warning("menu answer %r for %s is not on the dialog now showing (%d options)",
                       number, session_key, len(current.options))
        return NOT_ON_MENU, _menu_dict(current, source="screen")
    # A permission menu's button was built without seeing the screen, so `allows`
    # is not enough: option 1 of some other dialog is on the menu too. Pressing it
    # would answer a question nobody read.
    if number is not None and holds_permission_menu(session_key, project) and not any(
            o.number == number and o.label.strip().lower() == transcript_core.PERMISSION_YES.lower()
            for o in current.options):
        logger.warning("Yes for %s refused: option %s on the dialog now showing is not Yes",
                       session_key, number)
        return NOT_ON_MENU, _menu_dict(current, source="screen")
    cdp.send_keys(session_key, menu.answer_keys(number, current), port=cdp_port, **_scope(project))
    logger.info("answered the dialog on %s with %s", session_key,
                "Esc" if number is None else f"option {number}")
    return ANSWERED, None


def read_hook_menu(cwd: str, *, cdp_port: int):
    """The dialog on this session's screen, or None.

    Only called when a session reports BLOCKED: a hook can say an agent wants a
    human but never what it is asking, and emdash owns the session, so the
    question and its options exist only on the terminal.
    """
    parsed = transcript_core.parse_emdash_worktree(cwd, home=Path.home()) if cwd else None
    return read_hook_menu_from(cdp_control, hook_task_name(cwd), cdp_port=cdp_port,
                               project=parsed[0] if parsed else "")


_answer_locks: dict[str, threading.Lock] = {}
_answer_locks_guard = threading.Lock()


def _answer_lock(session_key: str) -> threading.Lock:
    """One lock per session, so two deliveries cannot interleave keystrokes.

    A plain answer is a single `send_keys` and atomic by being tiny, but
    driving a tabbed dialog is a read-decide-press loop that runs for seconds,
    and this system delivers every answer TWICE by design — once on the control
    frame, once from the poll tick that guarantees it survives a dead channel.
    Those run on different threads. Without this, the second delivery can press
    Tab into a terminal the first is halfway through toggling, and the two
    interleave into an answer neither asked for.

    The waiter is not wasted: it re-reads afterwards, finds the boxes already
    right (or the dialog gone) and presses nothing. That is the whole reason the
    driver decides from the drawn state rather than from a key program.
    """
    with _answer_locks_guard:
        lock = _answer_locks.get(session_key)
        if lock is None:
            lock = _answer_locks[session_key] = threading.Lock()
        return lock


def answer_menu(session_key: str, option, *, selections=None, texts=None,
                cdp_port: int = 9222, project: str = "", emdash_db: str | None = None):
    """`answer_menu_with` bound to real CDP, with transport failures classified.

    Aimed by (project, task): `project` comes from the server and is checked
    against emdash; with none, it is derived only when the task name is held by
    exactly one project. Otherwise the answer is REFUSED (AMBIGUOUS) — a key
    pressed in another agent's same-named session lands in its prompt.

    Never raises: this runs on the wake-listener thread, which also carries wake
    and cancel, and losing that socket over one keystroke would cost the runner
    its liveness.
    """
    from . import session_target

    try:
        target = session_target.resolve(emdash_db, session_key, project)
    except Exception:  # noqa: BLE001
        logger.debug("could not resolve the project for %s", session_key, exc_info=True)
        target = session_target.Target("", session_target.UNKNOWN)
    if target.reason == session_target.ABSENT:
        logger.info("menu answer for %s: no live task by that name under %r",
                    session_key, project or "any project")
        return NO_SESSION, None
    if not target.ok:
        logger.warning("menu answer for %s REFUSED (%s): cannot tell which project's "
                       "session it is", session_key, target.reason)
        return AMBIGUOUS, None
    try:
        with _answer_lock(session_key):
            return answer_menu_with(cdp_control, session_key, option,
                                    selections=selections, texts=texts,
                                    cdp_port=cdp_port, project=target.project)
    except Exception as exc:  # noqa: BLE001
        # NOT_A_CLAUDE_PANE is the one refusal a human can act on themselves, and
        # it is the one that actually bit: with a shell tab selected, every tap on
        # a real dialog died here for 45 minutes with nothing said.
        # It is deliberately still a refusal — clicking the Claude
        # tab for somebody would mean guessing at emdash's tab controls, and the
        # cost of guessing wrong is a digit executed in their shell.
        # A deleted task and an unreachable box both surface as a CDP error and
        # want opposite things from a reader: "that session is over" versus "go
        # find out what broke". Collapsing them told somebody their runner was
        # down when the truth was that the session had ended.
        text = str(exc)
        if "NOT_A_CLAUDE_PANE" in text:
            outcome = WRONG_PANE
        elif "TASK_NOT_FOUND" in text:
            outcome = NO_SESSION
        else:
            outcome = UNREACHABLE
        logger.warning("menu answer for %s failed (%s)", session_key, outcome, exc_info=True)
        # No screen: we never got to look, which is what keeps the cached menu.
        return outcome, None



#: How long to park when a cap names no reset we can read. Short on purpose: too
#: long idles a box for nothing; too short just caps again and re-parks.
CAP_PAUSE_FALLBACK = dt.timedelta(minutes=30)


def pause_for_usage_limit(cfg: Config, client: Client, text: str) -> None:
    """This box's Claude login is capped: pause the runner on canopy-web and have
    the server unpause it at the reset the CLI named, so routing sends work to a
    runner that can still spend tokens. The server-side pause flows back down to
    `~/.canopy/PAUSED` on the next tick (`main.reconcile_pause`), and its
    scheduled unpause deletes it again — no local timer to drift.
    """
    now = dt.datetime.now(dt.timezone.utc)
    until = reset_at(text, now)
    when = until or now + CAP_PAUSE_FALLBACK
    note = (f"Claude usage cap — resumes {when:%Y-%m-%dT%H:%MZ}"
            + ("" if until else " (reset unreadable; retrying then)")
            + f": {text.strip()}")[:200]
    client.set_paused(cfg.runner_id, True, note=note, until=when.isoformat())
    logger.warning("usage cap on this box's Claude login — runner paused until %s", when)


def report_signed_out(cfg: Config, client: Client, text: str) -> None:
    """This box's Claude login is gone. Mark it not ready — the server then stops
    giving it turns and tells whoever is waiting why — and, the first time, raise
    the `claude_auth_required` alert that mails and pushes the people who run it
    (`apps/harness/credential_notify.py`). Without it a signed-out laptop would keep
    claiming and answering every message with the CLI's one-liner. Never raises."""
    from . import readiness

    first = readiness.mark_signed_out(cfg)
    logger.warning("this box's Claude login is gone (%s) — not claiming until it is back",
                   text.strip()[:120])
    if not first:
        return
    import socket

    try:
        name = socket.gethostname() or "this runner"
    except OSError:
        name = "this runner"
    try:
        client.post_alert({
            "source": "runner.credential",
            "kind": "claude_auth_required",
            "level": "error",
            "summary": (f"Claude is not signed in on {name}. It takes no turns until "
                        f"someone signs in there (`claude /login`); once they do, the "
                        f"runner checks the login itself and is ready again within "
                        f"about 2 minutes."),
            "key": f"auth-required:{cfg.runner_id}",
        })
    except Exception:  # noqa: BLE001 — the alert must never break the hook
        logger.warning("could not raise the signed-out alert", exc_info=True)


def note_signed_in(cfg: Config) -> None:
    """A session here just got a real reply: the login works, so lift a
    signed-out mark at once rather than waiting out its TTL."""
    from . import readiness

    if readiness.clear_signed_out(cfg):
        logger.info("Claude answered on this box again — signed-out mark cleared")


def report_api_error(client: Client, payload: dict, keys, text: str) -> None:
    """A canopy-launched session's turn ended on a generic API error — fail the turn it
    served, so canopy-web opens a failure investigation as it does for a cloud turn.

    The turn reads DONE already (an emdash turn is finished at spawn), and the abort route
    accepts that. Keyed by the emdash task: the project/task candidates all come from one
    worktree path, so at most one has a recorded turn. Posted off the hook's thread."""
    from . import caller

    turn_id = ""
    for _project, task in keys:
        turn_id = caller.turn_for_task(task)
        if turn_id:
            break
    if not turn_id:
        return  # a session canopy did not launch: not ours to report

    def post():
        try:
            client.abort_turn(turn_id, f"Claude Code ended the turn on an API error: {text}",
                              tool="claude-code")
        except Exception:  # noqa: BLE001
            logger.warning("could not report turn %s's API error", turn_id, exc_info=True)

    threading.Thread(target=post, daemon=True, name="api-error-report").start()


def report_capped_session(client: Client, payload: dict, keys, text: str, record: str,
                          *, background: bool = True) -> None:
    """A canopy-launched session hit the usage cap before the agent did anything: ask
    canopy-web to queue its turn again, so another runner does the work.

    A laptop turn reads DONE the moment its session exists, so the cap that answers a
    moment later would otherwise leave the work undone with nobody told. Called after
    the box paused itself (canopy-web requeues only while it is paused, or the next
    claim would land on the same capped login). Only when the cap was the session's
    whole answer (`capped_before_any_reply`), so nothing runs twice; `record` (the
    cap's transcript record) makes a re-read of the same cap one request. Best-effort,
    off the hook's thread."""
    from canopy_transcript.usage_limit import capped_before_any_reply

    from . import caller

    path = payload.get("transcript_path")
    if not isinstance(path, str) or not path or not capped_before_any_reply(path):
        return
    turn_id = ""
    for _project, task in keys:
        turn_id = caller.turn_for_task(task)
        if turn_id:
            break
    if not turn_id:
        return  # a session canopy did not launch: nothing to queue again

    note = ("This runner's Claude credential reached its usage limit before the agent "
            f"did anything, so the turn went back in the queue: {text.strip()}")[:500]

    def post():
        try:
            client.requeue_capped_turn(turn_id, attempt=record or "cap", note=note)
        except Exception:  # noqa: BLE001
            logger.warning("could not queue capped turn %s again", turn_id, exc_info=True)

    if background:
        threading.Thread(target=post, daemon=True, name="capped-turn-requeue").start()
    else:
        post()


def send_owner_ask(client: Client, payload: dict, keys, *, profile_root=None,
                   background: bool = True) -> None:
    """A caller's session just ended a turn: if its final message carries the
    `For <Agent>'s owner:` line, send it to the turn, whose result note is what
    the owner reads. Only for a `cx-` session, whose profile
    names the turn it is serving; everything else is not a caller's session.
    Posted off the hook's thread, and best-effort: the note is a convenience,
    the transcript is still the record."""
    from canopy_transcript import owner_ask

    from . import caller, session_naming

    root = profile_root or caller.PROFILE_ROOT
    for _project, task in keys:
        if not session_naming.is_restricted_task(task):
            continue
        turn_id = None
        for name in dict.fromkeys((task, task[len("emdash-"):] if task.startswith("emdash-") else task)):
            try:
                turn_id = json.loads((Path(root) / f"{name}.json").read_text()).get("turn_id")
                break
            except (OSError, ValueError):
                continue
        line = owner_ask.from_stop_hook(payload) if turn_id else None
        if not line:
            continue

        def post(turn_id=turn_id, line=line):
            try:
                client.post_events(turn_id, [{"kind": "owner_ask", "payload": {"line": line}}])
            except Exception:  # noqa: BLE001
                logger.warning("could not send turn %s its owner line", turn_id, exc_info=True)

        if background:
            threading.Thread(target=post, daemon=True, name="owner-ask").start()
        else:
            post()
        return


def start_hook_listener(cfg: Config, client: Client):
    """Install the user-level hook and start the loopback listener.

    Returns the listener, or None when disabled (`hook_port = 0`), in which case
    any previously-installed canopy hook is REMOVED — turning the feature off
    must not leave a curl pointing at a port nothing is listening on.
    """
    global _hook_listener
    settings_path = user_settings_path()
    if cfg.hook_port <= 0:
        if hook_install.remove(settings_path):
            logger.info("hook listener disabled; removed canopy's hook from %s",
                        settings_path)
        return None
    from .hook_listener import HookListener

    nonce = uuid.uuid4().hex
    # NO read_menu here, deliberately. Reading a session's screen means driving
    # emdash over CDP, and `openTask` CLICKS the task in the sidebar and focuses
    # its terminal — so wiring it to a hook meant every Notification yanked
    # emdash to whatever agent had just asked for input, mid-typing.
    #
    # The failure: focus taken, a few characters typed into the
    # newly-focused prompt, then the message that was meant for that task never
    # arrived. The second half is the collision guard working exactly as designed
    # — `open_and_send` found unsent text, refused to clobber it, and defaulted to
    # a fresh session — so this bug MANUFACTURED the leaked-keystroke case that
    # guard exists to catch.
    #
    # A menu can still be read on demand (`cdp_control.read_terminal`), where the
    # task switch is something a human just asked for. It cannot be read on a
    # signal, because there is no way to read a NON-active task: emdash marks no
    # task as current in the DOM (checked — no aria-current, no data-state), so
    # identifying whose screen you are looking at requires activating it first.
    listener = HookListener(
        port=cfg.hook_port, nonce=nonce,
        resolve_session=resolve_hook_session,
        forward=lambda: cfg.forward_sessions,
        # NOT read_menu (see above) — this is the cheap half: `PreToolUse` for
        # AskUserQuestion already carries the whole dialog, so the listener can
        # hold it for the session report without touching emdash at all. And it
        # resolves off the cwd alone, so it covers every session on the box
        # rather than only the ones somebody is already watching.
        resolve_task=hook_project_task_keys,
        # Beside runner.json and the PAUSED sentinel — per-box state, not config.
        menu_store=MenuStore(Path.home() / ".canopy" / "pending-menus.json"),
        on_usage_limit=lambda text: pause_for_usage_limit(cfg, client, text),
        on_signed_out=lambda text: report_signed_out(cfg, client, text),
        on_answered=lambda: note_signed_in(cfg),
        on_stop=lambda payload, keys: send_owner_ask(client, payload, keys),
        on_api_error=lambda payload, keys, text: report_api_error(client, payload, keys, text),
        on_capped_session=lambda payload, keys, text, record: report_capped_session(
            client, payload, keys, text, record),
    )
    listener.bind_sender(
        lambda session_id, events: client.post_session_stream(
            cfg.runner_id, session_id, events)
    )
    try:
        listener.start()
    except OSError as exc:
        # `start` already falls back to a free port when the configured one is
        # merely taken, so reaching here means the loopback socket itself is
        # unusable. Live events are an overlay, so it stays non-fatal — but it is
        # logged at ERROR, because the failure is silent everywhere else: the
        # chat UI just never says "running" again, which reads as the app
        # ignoring you rather than as a runner with a dead listener.
        logger.error("hook listener could not bind (%s); live events OFF — the chat "
                     "UI will not show agent activity for this runner's sessions", exc)
        return None
    # `listener.port`, not `cfg.hook_port`: the fallback above may have taken a
    # different one, and the hook config has to point where we are ACTUALLY
    # listening. Installing the configured port after binding another is how a
    # collision turns into hooks curling into a hole.
    hook_install.install(settings_path, port=listener.port, nonce=nonce)
    logger.info("live hook events: listener on :%d, forwarding=%s",
                listener.port, cfg.forward_sessions)
    _hook_listener = listener
    return listener


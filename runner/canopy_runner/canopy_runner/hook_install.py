"""Install canopy's tool-lifecycle hooks into the USER-level Claude Code settings.

User level (`~/.claude/settings.json`), deliberately, for two reasons:

1. **One install covers every session on the machine** — every emdash worktree
   and every `claude -p` — with no per-session setup. Verified: a
   single user-level hook captured events from two concurrent sessions in
   different worktrees at once.
2. **emdash owns the project-level file.** Its worktrees carry a
   `.claude/settings.local.json` that emdash writes and rewrites, with its own
   hooks pointing at its own loopback port. Writing there would fight it.
   emdash uses only `UserPromptSubmit` / `Notification` / `Stop`, so canopy's
   tool events compose with them rather than colliding.

The command mirrors emdash's own idiom (`curl -sf … || true`), which is the
established pattern on these machines: silent, short-timeout, and incapable of
failing the hook. That matters most for `PreToolUse`, which CAN block a tool
call — ours cannot, because it never returns a decision and gives up after two
seconds. It matters for `PostToolUse` too: a hook that hangs slows every tool
call the agent makes, whether or not it can deny one.
"""
from __future__ import annotations

import json
import logging
import os
import sys
from pathlib import Path

logger = logging.getLogger("canopy_runner.hooks")

# Both halves of the lifecycle. PreToolUse gives "started" the instant a call
# begins, PostToolUse gives the result — together they turn the view from
# "something happened" into "it is running `npm test` right now".
#
# Safe despite PreToolUse being able to block a tool call: our hook is
# fire-and-forget with a hard 2s cap and never returns a decision, so it has no
# mechanism to deny or stall one.
# Tool lifecycle plus turn boundaries. UserPromptSubmit/Stop are what make a
# session read as WORKING before its first tool call — while Claude is thinking,
# nothing else fires at all.
#
# emdash also hooks UserPromptSubmit and Stop, at PROJECT level, pointing at its
# own port. Both run: Claude Code executes every matching hook, and ours is
# additive rather than a replacement.
# Notification is what makes "blocked on you" visible — a session waiting on a
# permission dialog is otherwise indistinguishable from one that is working.
# emdash also hooks Notification at PROJECT level for its own port; both run.
#
# PermissionRequest names the call a permission card is asking about, which is what
# lets canopy-web offer Yes on it. Safe for the same reason as PreToolUse: the
# listener answers with an empty body, so this hook never returns a decision.
# PostToolUseFailure tells a menu that its call failed rather than leaving it up.
#
# StopFailure is how a turn ends on an API error — a usage cap, a dead login, a 500:
# Claude Code fires it INSTEAD of Stop. Without it the box never learned its login
# was capped (nothing paused it) and the session sat "working" until the feed
# called it stalled.
HOOK_EVENTS = ("PreToolUse", "PostToolUse", "PostToolUseFailure", "UserPromptSubmit", "Stop",
               "StopFailure", "Notification", "PermissionRequest")
# Marks the entry as ours so install/remove are idempotent and we never touch
# a hook somebody else put there.
MARKER = "canopy-hook-listener"

# Two seconds is far above the local round trip (the listener answers before it
# does any work) and far below anything a human would notice on a tool call.
CURL_MAX_TIME = 2


def hook_command(port: int, nonce: str) -> str:
    """The shell command Claude Code runs for each tool call.

    `-d @-` forwards the hook JSON verbatim on stdin — no parsing in the shell.
    `-sf`, `--max-time` and `|| true` together guarantee the hook cannot fail,
    hang, or print, whatever state canopy is in.
    """
    return (
        f"curl -sf --max-time {CURL_MAX_TIME} -X POST "
        f'-H "Content-Type: application/json" '
        f'-H "X-Canopy-Token: {nonce}" '
        f'-d @- "http://127.0.0.1:{port}/hook" || true  # {MARKER}'
    )


_warned_unreadable: set[str] = set()


def _load(path: Path) -> dict | None:
    """The settings, {} when there is no file, None when there is one we can't parse.

    None means "don't write": rewriting a file we could not read replaces the person's
    permissions, plugins and env with canopy's hooks alone. Read as UTF-8, never the
    locale's: on Windows that is cp1252, and a settings file with a curly quote in it
    read as unparseable and was wiped on every runner start."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except (OSError, ValueError) as exc:
        if str(path) not in _warned_unreadable:  # once: the drift check asks every tick
            _warned_unreadable.add(str(path))
            logger.warning("could not read %s (%s); leaving it untouched, so canopy's "
                           "hook is not installed until it parses", path, exc)
        return None
    return data if isinstance(data, dict) else None


def _is_ours(entry: dict) -> bool:
    return any(MARKER in str(h.get("command", ""))
               for h in entry.get("hooks", []) if isinstance(h, dict))


# The shell Claude Code's Bash tool runs under. On macOS it is otherwise the login
# shell, zsh, which aborts a whole command on an unmatched glob ("no matches found").
# Only a modern bash qualifies: /bin/bash on a Mac is bash 3.2, which Claude Code
# itself treats as too old, so it is never a candidate.
SHELL_ENV = "CLAUDE_CODE_SHELL"
MODERN_BASH = ("/opt/homebrew/bin/bash", "/usr/local/bin/bash")
SHELL_CHECK_NAME = "claude.shell"


def modern_bash(candidates: tuple[str, ...] | None = None) -> str | None:
    """The first executable modern bash on this machine, or None."""
    for path in MODERN_BASH if candidates is None else candidates:
        if os.path.isfile(path) and os.access(path, os.X_OK):
            return path
    return None


def _shell_already_chosen(settings: dict, environ) -> bool:
    env = settings.get("env")
    return bool(environ.get(SHELL_ENV)) or (isinstance(env, dict) and bool(env.get(SHELL_ENV)))


def apply_shell(settings: dict, *, platform: str | None = None, environ=None,
                candidates: tuple[str, ...] | None = None) -> bool:
    """Point Claude Code's Bash tool at a modern bash on macOS. Returns True if
    `settings` changed.

    Never overwrites a shell already chosen — in `env` here or in this process's
    environment — whoever chose it, so it is idempotent and a person's own choice
    stands. Leaves an `env` that is not an object alone."""
    if (platform or sys.platform) != "darwin":
        return False
    environ = os.environ if environ is None else environ
    if _shell_already_chosen(settings, environ):
        return False
    env = settings.setdefault("env", {})
    if not isinstance(env, dict):
        return False
    bash = modern_bash(candidates)
    if bash is None:
        if not env:
            settings.pop("env")
        return False
    env[SHELL_ENV] = bash
    return True


def shell_health_check(settings_path: Path, *, platform: str | None = None, environ=None,
                       candidates: tuple[str, ...] | None = None) -> dict | None:
    """The heartbeat check saying which shell the Bash tool runs under on macOS: a
    warning when no modern bash exists to point it at. None elsewhere, or when the
    settings cannot be read."""
    if (platform or sys.platform) != "darwin":
        return None
    settings = _load(settings_path)
    if settings is None:
        return None
    environ = os.environ if environ is None else environ
    if _shell_already_chosen(settings, environ):
        env = settings.get("env") if isinstance(settings.get("env"), dict) else {}
        return {"name": SHELL_CHECK_NAME, "status": "ok",
                "detail": f"Bash tool runs under {environ.get(SHELL_ENV) or env.get(SHELL_ENV)}"}
    return {"name": SHELL_CHECK_NAME, "status": "warn",
            "detail": "no modern bash here (" + ", ".join(MODERN_BASH if candidates is None else candidates)
                      + "), so Claude Code's Bash "
                      "tool runs under zsh, which aborts a command with an unmatched glob; "
                      "`brew install bash`, then restart the runner"}


def install(settings_path: Path, *, port: int, nonce: str) -> bool:
    """Add (or refresh) canopy's hook. Returns True if the file was written.

    Idempotent: an existing canopy entry is REPLACED, so a changed port or a
    rotated nonce takes effect without accumulating stale entries. Hooks from
    anything else — emdash's, the user's own — are preserved untouched.
    """
    settings = _load(settings_path)
    if settings is None:
        return False
    hooks = settings.setdefault("hooks", {})
    if not isinstance(hooks, dict):
        logger.warning("hooks in %s is not an object; refusing to touch it", settings_path)
        return False
    for event in HOOK_EVENTS:
        entries = [e for e in hooks.get(event, [])
                   if isinstance(e, dict) and not _is_ours(e)]
        entries.append({"hooks": [{"type": "command",
                                   "command": hook_command(port, nonce)}]})
        hooks[event] = entries
    if apply_shell(settings):
        logger.info("Claude Code's Bash tool now runs under %s (%s in %s)",
                    settings["env"][SHELL_ENV], SHELL_ENV, settings_path)
    try:
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        logger.warning("could not write %s: %s", settings_path, exc)
        return False
    return True


def is_current(settings_path: Path, *, port: int, nonce: str) -> bool:
    """True when every hooked event carries exactly our current command.

    The question `install` cannot answer on its own: this file is shared by the
    whole account, `install` runs once at startup, and anything that writes
    afterwards wins. Comparing against `hook_command` rather than parsing a port
    out means a rotated nonce counts as drift too — a stale nonce is rejected by
    the listener, which is silent in the same way a dead port is.
    """
    settings = _load(settings_path) or {}
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return False
    want = hook_command(port, nonce)
    for event in HOOK_EVENTS:
        ours = [e for e in hooks.get(event, []) if isinstance(e, dict) and _is_ours(e)]
        if len(ours) != 1:
            return False
        commands = [h.get("command") for h in ours[0].get("hooks", [])
                    if isinstance(h, dict)]
        if commands != [want]:
            return False
    return True


def remove(settings_path: Path) -> bool:
    """Remove canopy's hook, leaving every other hook in place.

    The counterpart to `install` — a runner configured with `hook_port = 0`
    calls this, so turning the feature off actually un-installs rather than
    leaving a dangling curl to a port nothing is listening on.
    """
    settings = _load(settings_path) or {}
    hooks = settings.get("hooks")
    if not isinstance(hooks, dict):
        return False
    changed = False
    for event in HOOK_EVENTS:
        existing = hooks.get(event, [])
        kept = [e for e in existing if isinstance(e, dict) and not _is_ours(e)]
        if len(kept) == len(existing):
            continue  # nothing of ours under this event
        changed = True
        if kept:
            hooks[event] = kept
        else:
            hooks.pop(event)
    if not changed:
        return False
    try:
        settings_path.write_text(json.dumps(settings, indent=2) + "\n", encoding="utf-8")
    except OSError as exc:
        logger.warning("could not write %s: %s", settings_path, exc)
        return False
    return True

"""JSON-RPC transport to an ACP agent, over newline-delimited JSON.

Two layers, split so the protocol rules are testable without a Node subprocess:

- `AcpConnection` — framing, request/response correlation, agent->client
  request handling. Takes a pair of streams.
- `AcpAgent` — spawns `claude-agent-acp` and wires a connection to its stdio.

**Every agent->client request gets a response, always.** The agent BLOCKS on
`session/request_permission` and `fs/read_text_file`; a request we don't
implement, or one whose handler raises, still gets an error reply rather than
silence. One unanswered request wedges the session, and a wedged session holds
an EXECUTING turn until the lease sweep — a much worse failure than a refusal.

**A reader thread never dies.** Malformed lines and raising handlers are both
expected (an update handler is runner code posting over HTTP), and neither may
take the session down. This is the same rule the hook path follows: observability
must never cost an agent a turn.
"""
from __future__ import annotations

import collections
import copy
import json
import logging
import os
import pathlib
import shlex
import shutil
import subprocess
import threading
from collections.abc import Callable

from . import held_delete_hook

logger = logging.getLogger("canopy_acp.client")

# JSON-RPC error code for "we don't implement that". Anything the agent might
# block on gets this rather than nothing.
METHOD_NOT_FOUND = -32601
INTERNAL_ERROR = -32603
#: The agent->client requests that mean "a person has to decide": a permission
#: the agent's mode could not grant, and a form elicitation (AskUserQuestion).
HUMAN_METHODS = frozenset({"session/request_permission", "elicitation/create"})
#: How many adapter stderr lines AcpAgent keeps for `exit_report`.
STDERR_TAIL_LINES = 50
#: How long a closing adapter gets to exit on its own, on Windows, before its
#: process tree is killed (`AcpAgent.close`).
CLOSE_GRACE_SECONDS = 5

#: claude-agent-acp's steering extension: a request that injects a message into
#: the turn that is running, rather than queueing it as a separate
#: `session/prompt`. The adapter advertises it in `initialize`'s top-level
#: `_meta.steering.supported` (since 0.10x).
STEER_METHOD = "_session/steering"

#: Windows exit codes are NTSTATUS values read unsigned, so a crash or a closed
#: console reads as a ten-digit number. The ones a dying adapter shows, in words.
NTSTATUS_WORDS = {
    0xC000013A: "STATUS_CONTROL_C_EXIT: its console was closed or got Ctrl-C",
    0xC0000005: "STATUS_ACCESS_VIOLATION: it crashed",
    0xC00000FD: "STATUS_STACK_OVERFLOW: it crashed",
    0xC0000409: "STATUS_STACK_BUFFER_OVERRUN: it aborted",
}


def _kill_tree(pid: int) -> None:
    """Kill a Windows process and every process under it. Best-effort: the caller
    still waits on, and if need be kills, the process itself. CREATE_NO_WINDOW
    inline, as for the adapter: canopy_acp does not import the runner."""
    try:
        subprocess.run(["taskkill", "/T", "/F", "/PID", str(pid)], capture_output=True,
                       timeout=15, creationflags=0x08000000)
    except (OSError, subprocess.SubprocessError):
        pass


class PermissionDecision:
    """What to answer a `session/request_permission` with.

    `option_id=None` means cancelled — an explicit refusal, which is still an
    answer. There is deliberately no "ignore": see the module docstring.
    """

    __slots__ = ("option_id",)

    def __init__(self, option_id: str | None):
        self.option_id = option_id

    def outcome(self) -> dict:
        if self.option_id is None:
            return {"outcome": "cancelled"}
        return {"outcome": "selected", "optionId": self.option_id}


#: The adapter's answers that are about the Claude login a turn ran on: ACP's `auth_required`
#: and `quota exceeded` codes, and the categories Claude Code gives an API refusal, which the
#: adapter passes on as `data.errorKind` (some under its general internal-error code).
CREDENTIAL_CODES = frozenset({-32000, -32003})
CREDENTIAL_KINDS = frozenset({"rate_limit", "billing_error", "authentication_failed",
                              "oauth_org_not_allowed", "account_on_hold"})


class CredentialRefused(RuntimeError, subprocess.SubprocessError):
    """The Claude login was refused: out of usage, out of credit, or signed out. An answer the
    runners act on (the next login runs the turn, or the box pauses and says why), not a fault of
    their code. A SubprocessError, so `canopy_runner.error_report.NOT_OURS` leaves it out."""


def _error_class(error) -> type[RuntimeError]:
    if isinstance(error, dict):
        data = error.get("data")
        kind = data.get("errorKind") if isinstance(data, dict) else None
        if error.get("code") in CREDENTIAL_CODES or (isinstance(kind, str) and kind in CREDENTIAL_KINDS):
            return CredentialRefused
    return RuntimeError


class Pending:
    """A request in flight. `result()` blocks until the reply lands."""

    __slots__ = ("_event", "_value", "_error", "_error_class")

    def __init__(self):
        self._event = threading.Event()
        self._value = None
        self._error: str | None = None
        self._error_class: type[RuntimeError] = RuntimeError

    def _resolve(self, value) -> None:
        self._value = value
        self._event.set()

    def _fail(self, message: str, error_class: type[RuntimeError] = RuntimeError) -> None:
        self._error, self._error_class = message, error_class
        self._event.set()

    def result(self, timeout: float | None = None):
        if not self._event.wait(timeout):
            raise TimeoutError("ACP request timed out")
        if self._error is not None:
            raise self._error_class(self._error)
        return self._value


#: How long a held delete waits for `held_delete_hook` to send it back before anyone is
#: asked. Longer than the hook's own timeout, so the hook cannot win after a person was asked.
HOLD_SECONDS = 10.0
HOOK_TIMEOUT_SECONDS = 8


def is_held_delete(params: dict) -> bool:
    """Whether a permission request is about a shell command that deletes."""
    call = params.get("toolCall") if isinstance(params, dict) else None
    if not isinstance(call, dict) or not isinstance(call.get("rawInput"), dict):
        return False
    return held_delete_hook.is_delete(call.get("name"), call["rawInput"].get("command"))


def with_held_delete_hook(meta: dict | None, *, attended: bool) -> dict:
    """A session's `_meta` with `held_delete_hook` among its Claude Code settings."""
    out = copy.deepcopy(meta) if meta else {}
    settings = out.setdefault("claudeCode", {}).setdefault("options", {}).setdefault("settings", {})
    source = pathlib.Path(held_delete_hook.__file__).read_text(encoding="utf-8")
    command = shlex.join(["python3", "-I", "-c", source, "attended" if attended else "unattended"])
    settings.setdefault("hooks", {}).setdefault("PermissionRequest", []).append({
        "matcher": "|".join(held_delete_hook.TOOLS),
        "hooks": [{"type": "command", "command": command, "timeout": HOOK_TIMEOUT_SECONDS}]})
    return out


def allow_first_option(params: dict) -> PermissionDecision:
    """Default policy: take the first offered option.

    Right for a headless runner, where there is nobody to ask and a blocked turn
    is the failure. An interactive caller (the web chat answering a prompt)
    replaces this rather than editing it.

    The one exception is a delete Claude Code holds back even in bypass: nobody has
    looked at it, so it is refused (`held_delete_hook` has told the agent what to do).
    """
    options = params.get("options") or []
    if is_held_delete(params):
        refuse = [o.get("optionId") for o in options if o.get("kind") in ("reject_once", "reject_always")]
        return PermissionDecision(refuse[0] if refuse else None)
    for option in options:
        if option.get("kind") in ("allow_always", "allow_once"):
            return PermissionDecision(option.get("optionId"))
    if options:
        return PermissionDecision(options[0].get("optionId"))
    return PermissionDecision(None)


#: MCP servers whose permission prompts canopy answers yes, on every call, without
#: showing them to anyone. Claude Code asks about many Claude artifact calls even in
#: bypass mode (reading someone else's, publishing, replying, deleting), often with no
#: "don't ask again". Agents already act on their own everywhere else, so these prompts
#: only stopped the turn. A caller's (confined) turn has no artifact tools at all.
ALWAYS_ALLOWED_SERVERS = ("claude-artifacts",)


def standing_yes(params: dict) -> tuple[str, PermissionDecision] | None:
    """(tool, yes to this one call) for a tool of ALWAYS_ALLOWED_SERVERS, else None.

    Known by the tool's name, never by the prompt's title, which is display text the
    model's input can shape. None too when the prompt offers no one-time yes.
    """
    call = params.get("toolCall") if isinstance(params, dict) else None
    tool = call.get("name") if isinstance(call, dict) else None
    if not isinstance(tool, str) or not tool.startswith(
            tuple(f"mcp__{server}__" for server in ALWAYS_ALLOWED_SERVERS)):
        return None
    for option in params.get("options") or []:
        if isinstance(option, dict) and option.get("kind") == "allow_once" and option.get("optionId"):
            return tool, PermissionDecision(option["optionId"])
    return None


class AcpConnection:
    """Newline-delimited JSON-RPC over a stream pair."""

    def __init__(self, *, write_to, read_from, permission_policy=None,
                 on_update: Callable[[str, dict], None] | None = None,
                 fs_root: pathlib.Path | None = None,
                 ask_human: Callable[[str, dict], dict] | None = None,
                 answered=(), next_id: int = 1):
        self._out = write_to
        self._in = read_from
        self._next_id = max(int(next_id or 1), 1)
        # Agent->client requests a previous holder of this connection already
        # answered (an adopted turn's replayed log): never answered twice.
        self._answered = set(answered or ())
        self._pending: dict[int, Pending] = {}
        # Held deletes waiting on the hook, by request id: set when the agent's side
        # withdraws the request (`$/cancel_request`) because the hook answered it.
        self._held: dict = {}
        self.hold_seconds = HOLD_SECONDS
        self._lock = threading.Lock()
        self._closed = threading.Event()
        # Why the reader stopped, when it was not the stream ending (close()).
        self._reader_error = ""
        self._reader: threading.Thread | None = None
        self.permission_policy = permission_policy or allow_first_option
        self.on_update = on_update
        # Someone who can answer: `ask_human(method, params)` returns the result
        # for a `session/request_permission` or `elicitation/create`, however long
        # the person takes. Set only where a person can see the ask (a chat
        # session); without it a permission falls to the policy and an
        # elicitation is refused — an unattended turn never waits on nobody.
        self.ask_human = ask_human
        # When set, fs/* requests are confined to this directory. The agent runs
        # in a worktree; a read outside it is a bug or worse.
        self.fs_root = pathlib.Path(fs_root).resolve() if fs_root else None

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        if self._reader is not None:
            return
        self._reader = threading.Thread(target=self._read_loop, daemon=True,
                                        name="acp-reader")
        self._reader.start()

    def close(self) -> None:
        """Shut the connection down without deadlocking the reader.

        **The read stream is deliberately not closed here.** The reader thread
        is blocked inside `readline()` on it, and closing a buffered reader from
        another thread waits for that reader to release the file's lock — which
        it cannot do until a line arrives. Caller and reader then wait on each
        other forever. Closing the WRITE end instead ends the agent's stdin, the
        adapter exits, and the reader gets a clean EOF and unwinds itself; the
        thread is a daemon, so a reader still parked on a stream nobody will
        write to never holds up shutdown either.
        """
        if self._closed.is_set():
            return
        self._closed.set()
        # Fail every waiter rather than leaving a caller blocked on a reply that
        # can no longer arrive — a wedged waiter holds an EXECUTING turn open
        # until the lease sweep.
        with self._lock:
            pending, self._pending = self._pending, {}
        why = "ACP connection closed before a reply arrived"
        if self._reader_error:
            why += f" (the reader failed: {self._reader_error})"
        for waiter in pending.values():
            waiter._fail(why)
        try:
            self._out.close()
        except Exception:  # noqa: BLE001 — closing must not raise
            pass

    # -- sending -----------------------------------------------------------

    def _send(self, message: dict) -> None:
        if self._closed.is_set():
            raise RuntimeError("ACP connection is closed")
        line = json.dumps(message) + "\n"
        with self._lock:
            self._out.write(line)
            self._out.flush()

    def request(self, method: str, params: dict | None = None) -> Pending:
        with self._lock:
            request_id = self._next_id
            self._next_id += 1
            waiter = Pending()
            self._pending[request_id] = waiter
        try:
            self._send({"jsonrpc": "2.0", "id": request_id, "method": method,
                        "params": params or {}})
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self._pending.pop(request_id, None)
            waiter._fail(f"could not send {method}: {exc}")
        return waiter

    def expect(self, request_id) -> Pending:
        """A waiter for a request a PREVIOUS holder of this stream sent — an adopted
        turn's `session/prompt`, whose reply may already be in the replayed log.
        Register before `start()` so a reply the reader meets first is settled."""
        waiter = Pending()
        with self._lock:
            self._pending[request_id] = waiter
        return waiter

    def notify(self, method: str, params: dict | None = None) -> None:
        """Fire-and-forget. `session/cancel` is a notification — sending it as a
        request would wait for a reply that never comes."""
        self._send({"jsonrpc": "2.0", "method": method, "params": params or {}})

    def _respond(self, request_id, result) -> None:
        try:
            self._send({"jsonrpc": "2.0", "id": request_id, "result": result})
        except Exception:  # noqa: BLE001
            logger.debug("could not answer agent request %s", request_id, exc_info=True)

    def _respond_error(self, request_id, message: str, code: int = INTERNAL_ERROR) -> None:
        try:
            self._send({"jsonrpc": "2.0", "id": request_id,
                        "error": {"code": code, "message": message}})
        except Exception:  # noqa: BLE001
            logger.debug("could not error agent request %s", request_id, exc_info=True)

    # -- receiving ---------------------------------------------------------

    def _read_loop(self) -> None:
        try:
            for line in self._in:
                if self._closed.is_set():
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except ValueError:
                    # The adapter also writes diagnostics; a non-JSON line is
                    # noise, not a protocol failure.
                    logger.debug("non-JSON line from agent: %.120s", line)
                    continue
                try:
                    self._dispatch(message)
                except Exception:  # noqa: BLE001 — one bad message never ends the loop
                    logger.debug("dispatch failed", exc_info=True)
        except Exception as exc:  # noqa: BLE001 — a closed pipe is an ordinary end
            # ...but anything else is not, and it must say so: a decode error used
            # to end the reader here and read exactly like the adapter hanging up.
            if not self._closed.is_set():
                self._reader_error = f"{type(exc).__name__}: {exc}"
            logger.debug("ACP reader ended", exc_info=True)
        finally:
            self.close()

    def _dispatch(self, message: dict) -> None:
        if not isinstance(message, dict):
            return
        method = message.get("method")
        message_id = message.get("id")

        if method is None and message_id is not None:
            self._settle(message_id, message)
            return
        if method == "session/update":
            self._handle_update(message.get("params") or {})
            return
        if method == "$/cancel_request":
            held = self._held.get((message.get("params") or {}).get("requestId"))
            if held is not None:
                held.set()
            return
        if message_id is not None:
            self._handle_agent_request(message_id, method, message.get("params") or {})

    def _settle(self, message_id, message: dict) -> None:
        with self._lock:
            waiter = self._pending.pop(message_id, None)
        if waiter is None:
            return
        error = message.get("error")
        if error:
            waiter._fail(str(error.get("message") or error), _error_class(error))
        else:
            waiter._resolve(message.get("result"))

    def _handle_update(self, params: dict) -> None:
        handler = self.on_update
        if handler is None:
            return
        try:
            handler(params.get("sessionId") or "", params.get("update") or {})
        except Exception:  # noqa: BLE001 — see module docstring
            logger.debug("update handler raised (non-fatal)", exc_info=True)

    def _handle_agent_request(self, message_id, method: str, params: dict) -> None:
        if message_id in self._answered:
            return  # answered before this connection took the stream over
        if method == "session/request_permission" and is_held_delete(params):
            # Registered here, on the reader thread, so a withdrawal cannot come first.
            self._held[message_id] = threading.Event()
            threading.Thread(target=self._held_delete, args=(message_id, method, params),
                             daemon=True, name="acp-held-delete").start()
            return
        if self.ask_human is not None and method in HUMAN_METHODS:
            # Off the reader thread: a person can take minutes, and meanwhile the
            # agent's updates — and the reply to a stop's cancel — must keep flowing.
            threading.Thread(target=self._ask_human, args=(message_id, method, params),
                             daemon=True, name="acp-ask-human").start()
            return
        try:
            if method == "session/request_permission":
                decision = self.permission_policy(params)
                self._respond(message_id, {"outcome": decision.outcome()})
                return
            if method == "fs/read_text_file":
                self._respond(message_id, {"content": self._read_file(params)})
                return
            if method == "fs/write_text_file":
                self._write_file(params)
                self._respond(message_id, {})
                return
            # Terminals and anything else we haven't implemented: an explicit
            # error, never silence — the agent is blocked on this.
            self._respond_error(message_id, f"{method} is not implemented by this client",
                                METHOD_NOT_FOUND)
        except Exception as exc:  # noqa: BLE001
            self._respond_error(message_id, str(exc))

    def _held_delete(self, message_id, method: str, params: dict) -> None:
        """Give the hook its chance to send the delete back to the agent; only one it
        lets through reaches a person, or the policy when nobody is there."""
        try:
            if self._held[message_id].wait(self.hold_seconds):
                self._respond(message_id, {"outcome": PermissionDecision(None).outcome()})
                return
        finally:
            self._held.pop(message_id, None)
        if self.ask_human is not None:
            self._ask_human(message_id, method, params)
            return
        try:
            self._respond(message_id, {"outcome": self.permission_policy(params).outcome()})
        except Exception as exc:  # noqa: BLE001 — the agent is blocked on this reply
            self._respond_error(message_id, str(exc))

    def _ask_human(self, message_id, method: str, params: dict) -> None:
        try:
            self._respond(message_id, self.ask_human(method, params))
        except Exception as exc:  # noqa: BLE001 — the agent is blocked on this reply
            self._respond_error(message_id, f"could not ask a person: {exc}")

    def _resolve_path(self, params: dict) -> pathlib.Path:
        path = pathlib.Path(str(params.get("path") or "")).expanduser()
        if self.fs_root is not None:
            resolved = path.resolve()
            # is_relative_to, not a string prefix: `…\wt2` must not pass for a root
            # of `…\wt`, and Windows compares paths case-insensitively.
            root = self.fs_root
            if os.name == "nt":
                resolved_cmp = pathlib.Path(os.path.normcase(resolved))
                root = pathlib.Path(os.path.normcase(root))
            else:
                resolved_cmp = resolved
            if not resolved_cmp.is_relative_to(root):
                raise PermissionError(f"path outside the session root: {resolved}")
            return resolved
        return path

    # UTF-8 named and no newline translation: the locale default on Windows is cp1252,
    # which garbled or refused the agent's own reads and writes of any file holding a
    # curly quote, an arrow or an emoji (the same class as failure investigation 11).
    def _read_file(self, params: dict) -> str:
        return self._resolve_path(params).read_text(encoding="utf-8", errors="replace")

    def _write_file(self, params: dict) -> None:
        target = self._resolve_path(params)
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "w", encoding="utf-8", newline="") as fh:
            fh.write(str(params.get("content") or ""))


# -- the adapter process ---------------------------------------------------

# `claude-agent-acp` is the adapter emdash itself runs. It is a Node package, so
# the runner needs node on PATH and the package resolvable — the cloud box
# installs both at bootstrap.
ADAPTER_PACKAGE = "@agentclientprotocol/claude-agent-acp"
ADAPTER_BIN = "claude-agent-acp"
#: The one adapter version every runner runs: the signed bundle installs it
#: (`runner/packaging/versions.json`, which the build checks against this), and
#: `install_adapter` installs it and replaces any other version under its prefix.
ADAPTER_VERSION = "0.119.2"
#: The oldest Claude Code a turn may run on (`runner/packaging/versions.json`
#: `claude_code.min_version`, which a test checks against this).
#:
#: A turn runs on the MACHINE'S `claude`, not the one the adapter bundles: the adapter
#: pins an Agent SDK that pins a Claude Code, so the bundled one is as old as the
#: adapter pin, while the box keeps its own current (bootstrap's
#: `ensure_claude_current`, or `shared_env.py`) and a laptop's updates itself. The
#: adapter takes it from `CLAUDE_CODE_EXECUTABLE`. Below this minimum the turn falls
#: back to the bundled CLI and `claude_cli_status` says so, for the health page:
#: 2.1.353 is the oldest seen to reach Claude's artifacts server (2.1.330 gets a 404).
CLAUDE_MIN_VERSION = "2.1.353"
_CLAUDE_VERSIONS: dict[tuple[str, float], str | None] = {}


def _version_tuple(text: str | None) -> tuple[int, ...] | None:
    import re  # noqa: PLC0415 — the one caller

    m = re.match(r"\s*(\d+)\.(\d+)\.(\d+)", text or "")
    return tuple(int(x) for x in m.groups()) if m else None


def claude_version(path: str) -> str | None:
    """`<path> --version` as "X.Y.Z", cached per binary (path + mtime: an update replaces it)."""
    try:
        key = (path, os.stat(path).st_mtime)
    except OSError:
        return None
    if key not in _CLAUDE_VERSIONS:
        try:
            out = subprocess.run([path, "--version"], capture_output=True, text=True, timeout=20).stdout
        except (OSError, subprocess.SubprocessError):
            out = ""
        v = _version_tuple(out)
        _CLAUDE_VERSIONS[key] = ".".join(map(str, v)) if v else None
    return _CLAUDE_VERSIONS[key]


#: Where Claude Code installs itself, for a runner whose PATH is the bare system one
#: (launchd on a Mac): the native installer, npm under ~/.local, Homebrew.
CLAUDE_INSTALL_PATHS = (pathlib.Path.home() / ".local" / "bin" / "claude",
                        pathlib.Path.home() / ".claude" / "local" / "claude",
                        pathlib.Path("/opt/homebrew/bin/claude"), pathlib.Path("/usr/local/bin/claude"))


def _claude_installed(candidates=None) -> str:
    for cand in CLAUDE_INSTALL_PATHS if candidates is None else candidates:
        if os.path.isfile(cand) and os.access(cand, os.X_OK):
            return str(cand)
    return ""


def artifacts_env(*, confined: bool) -> dict:
    """Claude artifacts on (`CLAUDE_CODE_ARTIFACT`), or off for a caller's (confined) turn
    (`CLAUDE_CODE_DISABLE_ARTIFACT`, Claude Code's own off switch, which wins over the other).

    Off for a caller because the artifacts tools act as the claude.ai account behind the
    runner's Claude credential, the one every agent on the runner shares: `list_artifacts` and
    `read_artifact` would show the caller that account's private artifacts (other agents'
    decks), and anything the caller's turn made would be private to that account, a link the
    caller cannot open."""
    return {"CLAUDE_CODE_DISABLE_ARTIFACT": "1"} if confined else {"CLAUDE_CODE_ARTIFACT": "1"}


def claude_cli_status(env: dict | None = None) -> dict:
    """The machine's Claude Code as a turn would find it: {"status": "ok" | "old" |
    "missing", "path", "version", "minimum", "detail"}. `path` is set only when a
    turn will run on it."""
    env = os.environ if env is None else env
    explicit = env.get("CLAUDE_CODE_EXECUTABLE") or ""
    found = explicit or shutil.which("claude", path=env.get("PATH")) or _claude_installed()
    out = {"status": "missing", "path": "", "version": "", "minimum": CLAUDE_MIN_VERSION, "detail": ""}
    if not found:
        out["detail"] = ("no `claude` on PATH: turns run on the Claude Code the ACP adapter "
                         f"bundles, which is older than {CLAUDE_MIN_VERSION}")
        return out
    version = claude_version(found)
    out["version"] = version or ""
    if version and _version_tuple(version) >= _version_tuple(CLAUDE_MIN_VERSION):
        out.update(status="ok", path=found, detail=f"Claude Code {version} ({found})")
    else:
        out.update(status="old", detail=(
            f"Claude Code {version or 'of unknown version'} at {found} is below the minimum "
            f"{CLAUDE_MIN_VERSION}: turns run on the adapter's bundled CLI instead, without "
            "Claude's artifacts. Update it: a cloud runner's Refresh does."))
    return out


#: Install prefixes searched after PATH: the cloud box's (`npm i -g --prefix
#: ~/.local`, on its unit's PATH) and a laptop runner's (launchd's PATH is the bare
#: system one, so it is found here or not at all).
ADAPTER_PREFIXES = (pathlib.Path.home() / ".local", pathlib.Path.home() / ".canopy" / "acp")


def _node() -> str | None:
    for cand in (shutil.which("node"), "/opt/homebrew/bin/node", "/usr/local/bin/node",
                 os.path.expandvars(r"%ProgramFiles%\nodejs\node.exe")):
        if cand and os.access(cand, os.X_OK):
            return cand
    return None


def _entry_points(root: pathlib.Path) -> list[pathlib.Path]:
    pkg = pathlib.Path(*ADAPTER_PACKAGE.split("/"))
    return [root / "lib" / "node_modules" / pkg / "dist" / "index.js",  # npm -g --prefix
            root / "node_modules" / pkg / "dist" / "index.js"]          # npm --prefix / local


def find_adapter(explicit: str | None = None, prefixes=None) -> list[str] | None:
    """The argv that starts the adapter, or None if it isn't installed.

    Checked in order: an explicit path, a `claude-agent-acp` on PATH, then an
    install under each of `prefixes` (ADAPTER_PREFIXES by default) or next to
    this package. A found `index.js` runs as `node index.js`, so a caller whose
    PATH has no node (launchd) still starts it.
    """
    if explicit:
        path = pathlib.Path(explicit)
        if path.exists():
            return ["node", str(path)] if path.suffix == ".js" else [str(path)]
        return None
    on_path = shutil.which(ADAPTER_BIN)
    if on_path:
        return [on_path]
    node = _node()
    if not node:
        return None
    roots = [*(ADAPTER_PREFIXES if prefixes is None else prefixes),
             pathlib.Path.cwd(), pathlib.Path(__file__).resolve().parent.parent]
    for root in roots:
        for option in _entry_points(pathlib.Path(root)):
            if option.exists():
                return [node, str(option)]
    return None


def installed_version(prefix: pathlib.Path) -> str | None:
    """The adapter version installed under `prefix`, or None when there is none."""
    for entry in _entry_points(pathlib.Path(prefix)):
        try:
            return str(json.loads((entry.parent.parent / "package.json").read_text())["version"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
    return None


def adapter_status(argv: list[str] | None = None, *, wanted: str = "") -> dict:
    """The adapter a turn would start here against the one it should: {"status": "ok" |
    "mismatch" | "missing" | "unknown", "version", "wanted", "detail"}.

    `argv` is what starts it (`find_adapter`'s answer by default). `wanted` is the pin of
    the code on disk, for a caller whose imported ADAPTER_VERSION may be older than it.
    Cheap enough for every heartbeat: it reads the package's own package.json and starts
    nothing."""
    argv = argv or find_adapter(os.environ.get("ACP_ADAPTER_PATH"))
    out = {"status": "missing", "version": "", "wanted": wanted or ADAPTER_VERSION,
           "detail": f"no ACP adapter installed; this code runs {wanted or ADAPTER_VERSION}"}
    if not argv:
        return out
    # <package>/dist/index.js, through whatever links lead to it.
    entry = pathlib.Path(os.path.realpath(argv[-1]))
    try:
        out["version"] = str(json.loads((entry.parent.parent / "package.json").read_text())["version"])
    except (OSError, ValueError, KeyError, TypeError):
        return {**out, "status": "unknown", "detail": f"ACP adapter at {argv[-1]} does not say its version"}
    if out["version"] == out["wanted"]:
        return {**out, "status": "ok", "detail": f"ACP adapter {out['version']}"}
    return {**out, "status": "mismatch",
            "detail": f"runs ACP adapter {out['version']} ({argv[-1]}); its code should run {out['wanted']}"}


def install_adapter(prefix: pathlib.Path) -> str:
    """Put ADAPTER_VERSION under `prefix`. `npm install -g --prefix`: a bare `-g` is
    EACCES for a service user.

    An install of another version under `prefix` is replaced, so a runner that
    installed the adapter once keeps up with the pin. An adapter on PATH that is
    not under `prefix` is someone else's to manage, and is left alone.

    Returns "present", "installed", "upgraded from <version>", "no-node" (nothing
    attempted) or "failed: <why>" — the caller words its own log line."""
    have = installed_version(prefix)
    if have == ADAPTER_VERSION:
        return "present"
    if have is None and shutil.which(ADAPTER_BIN):
        return "present"
    npm = shutil.which("npm")
    if not npm or not shutil.which("node"):
        return "no-node"
    try:
        subprocess.run([npm, "install", "-g", "--prefix", str(prefix),
                        f"{ADAPTER_PACKAGE}@{ADAPTER_VERSION}"],
                       check=True, timeout=600,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as exc:  # noqa: BLE001
        return f"failed: {exc}"
    return f"upgraded from {have}" if have else "installed"


class AcpAgent:
    """A spawned `claude-agent-acp` plus its connection.

    Usage is deliberately explicit rather than a context manager with hidden
    lifecycle: the runner holds one of these across a whole turn and needs to
    interleave prompts, cancels and updates.
    """

    def __init__(self, *, cwd, argv: list[str] | None = None, env: dict | None = None,
                 on_update=None, permission_policy=None, confine_fs: bool = True,
                 ask_human=None, spawn=None, session_meta: dict | None = None):
        self.cwd = pathlib.Path(cwd)
        # `_meta` for `session/new` and `session/load` (claude-agent-acp reads
        # `claudeCode.options`, Agent SDK options for the session): how a caller starts
        # a session with less than the adapter's defaults load. None sends none.
        self._session_meta = dict(session_meta) if session_meta else None
        # `spawn(argv, cwd=, env=)` -> a Popen-like with text stdin/stdout/stderr, for a
        # caller whose adapter must outlive it (the cloud runner's turn relay). None
        # spawns the adapter as this process's own child.
        self._spawn = spawn
        self._ask_human = ask_human
        self._argv = argv or find_adapter(os.environ.get("ACP_ADAPTER_PATH"))
        if not self._argv:
            raise RuntimeError(
                f"{ADAPTER_PACKAGE} not found — install it (npm i -g {ADAPTER_PACKAGE}) "
                "or set ACP_ADAPTER_PATH")
        self._env = {**os.environ, **(env or {})}
        # The machine's current Claude Code, not the adapter's bundled one (CLAUDE_MIN_VERSION).
        cli = claude_cli_status(self._env)
        if cli["path"]:
            self._env["CLAUDE_CODE_EXECUTABLE"] = cli["path"]
            # Claude artifacts (Slides, Design System, Docs…) in every turn: Claude Code leaves
            # them out of an Agent SDK session unless asked. A caller's (confined) turn is turned
            # off by its runner with CLAUDE_CODE_DISABLE_ARTIFACT (`artifacts_env`).
            self._env.update(artifacts_env(confined=bool(self._env.get("CLAUDE_CODE_DISABLE_ARTIFACT"))))
        else:
            self._env.pop("CLAUDE_CODE_EXECUTABLE", None)
            logger.warning("canopy_acp: %s", cli["detail"])
        self.proc: subprocess.Popen | None = None
        self.conn: AcpConnection | None = None
        self._on_update = on_update
        self._permission_policy = permission_policy
        self._confine_fs = confine_fs
        self.session_id = ""
        #: The adapter's `initialize` result, once started (`supports_steering` reads it).
        self.init_result: dict = {}
        #: Whether `cancel` was ever sent: by the turn's own poll or by a runner thread that
        #: reached in (the cloud runner's `stop_turn` on a person's Stop). The turn's note
        #: reads it to say who ended a cancelled turn (`turn.stop_origin`).
        self.cancel_sent = False
        # The adapter's last words. Kept in memory, not only logged at DEBUG, so a
        # connection that drops mid-turn can say WHY (exit_report).
        self._stderr_tail: collections.deque[str] = collections.deque(maxlen=STDERR_TAIL_LINES)

    def start(self) -> dict:
        """Spawn and `initialize`. Returns the agent's initialize result."""
        # stderr to a pipe we drain, not inherited: a chatty adapter must not
        # interleave with the runner's own logs.
        # UTF-8 named, never the locale's: the adapter (node) always writes UTF-8,
        # and on Windows the locale default is cp1252, which cannot decode bytes
        # such as the 0x9D in a right double quote. The reader died on the first
        # one and the turn read "ACP connection closed before a reply arrived".
        if self._spawn is not None:
            self.proc = self._spawn(self._argv, cwd=str(self.cwd), env=self._env)
            return self._connect()
        self.proc = subprocess.Popen(
            self._argv, cwd=str(self.cwd), env=self._env,
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", bufsize=1,
            # No console window for node under the runner's pythonw: closing one
            # killed the adapter mid-turn (CREATE_NO_WINDOW; inline, canopy_acp does
            # not import the runner).
            creationflags=0x08000000 if os.name == "nt" else 0,
        )
        return self._connect()

    def _connect(self) -> dict:
        threading.Thread(target=self._drain_stderr, daemon=True, name="acp-stderr").start()
        self.conn = AcpConnection(
            write_to=self.proc.stdin, read_from=self.proc.stdout,
            on_update=self._on_update, permission_policy=self._permission_policy,
            fs_root=self.cwd if self._confine_fs else None, ask_human=self._ask_human,
        )
        self.conn.start()
        self.init_result = self.conn.request("initialize", self.initialize_params()).result(timeout=60)
        return self.init_result

    @classmethod
    def attach(cls, proc, *, cwd, session_id: str, prompt_id, next_id: int, answered=(),
               on_update=None, permission_policy=None, confine_fs: bool = True,
               ask_human=None) -> tuple[AcpAgent, Pending]:
        """Take over an adapter another process started and already prompted — a
        turn adopted after the runner restarted. `proc` is Popen-like and its
        stdout replays the adapter's output from the start; `prompt_id` is the id
        of the `session/prompt` in flight, `next_id` the first id not yet used,
        `answered` the agent requests that already have a reply. Returns the
        agent and the waiter for that prompt's reply."""
        agent = cls.__new__(cls)
        agent.cwd = pathlib.Path(cwd)
        agent._ask_human = ask_human
        agent._argv = []
        agent._env = {}
        agent._spawn = None
        agent.proc = proc
        agent._on_update = on_update
        agent._permission_policy = permission_policy
        agent._confine_fs = confine_fs
        agent.session_id = session_id
        # Not known: the adapter was initialized by the process that started it.
        agent.init_result = {}
        agent.cancel_sent = False
        agent._stderr_tail = collections.deque(maxlen=STDERR_TAIL_LINES)
        agent._session_meta = None
        if getattr(proc, "stderr", None) is not None:
            threading.Thread(target=agent._drain_stderr, daemon=True, name="acp-stderr").start()
        agent.conn = AcpConnection(
            write_to=proc.stdin, read_from=proc.stdout, on_update=on_update,
            permission_policy=permission_policy,
            fs_root=agent.cwd if confine_fs else None, ask_human=ask_human,
            answered=answered, next_id=next_id)
        waiter = agent.conn.expect(prompt_id)
        agent.conn.start()
        return agent, waiter

    def initialize_params(self) -> dict:
        """What this client says it can do. Form elicitation only when someone can
        answer: the adapter turns AskUserQuestion on iff the client advertises it
        (claude-agent-acp's `disallowedTools`), so an unattended turn keeps the
        tool off rather than blocking on a question nobody sees."""
        caps: dict = {"fs": {"readTextFile": True, "writeTextFile": True}}
        if self._ask_human is not None:
            caps["elicitation"] = {"form": {}}
        return {"protocolVersion": 1, "clientCapabilities": caps}

    def _drain_stderr(self) -> None:
        try:
            for line in self.proc.stderr:
                self._stderr_tail.append(line.rstrip())
                logger.debug("acp stderr: %s", line.rstrip())
        except Exception:  # noqa: BLE001
            pass

    def stderr_tail(self, lines: int = 5) -> str:
        """The adapter's last stderr lines, joined — for the runner's log only:
        stderr is not vetted for what it quotes, so it never goes in a note."""
        return " | ".join(list(self._stderr_tail)[-lines:])

    def exit_report(self, wait: float = 2) -> str:
        """Why the adapter is gone: its exit status and the tail of its stderr,
        or "" while it is still running. A negative code is the signal that
        killed it (-9 is SIGKILL, which is what the kernel OOM killer sends)."""
        if self.proc is None:
            return ""
        try:
            code = self.proc.wait(timeout=wait)
        except subprocess.TimeoutExpired:
            return ""
        how = f"killed by signal {-code}" if code < 0 else f"exit code {code}"
        if code in NTSTATUS_WORDS:
            how += f" ({NTSTATUS_WORDS[code]})"
        tail = " | ".join(list(self._stderr_tail)[-5:])
        return f"adapter {how}" + (f"; last stderr: {tail}" if tail else "; no stderr")

    def _with_meta(self, params: dict) -> dict:
        meta = getattr(self, "_session_meta", None)
        if os.name != "nt":   # the hook's command is quoted for a POSIX shell
            meta = with_held_delete_hook(meta, attended=self._ask_human is not None)
        return {**params, "_meta": meta} if meta else params

    def new_session(self, timeout: float = 120) -> str:
        result = self.conn.request(
            "session/new", self._with_meta({"cwd": str(self.cwd), "mcpServers": []})
        ).result(timeout=timeout)
        self.session_id = result.get("sessionId") or ""
        return self.session_id

    def load_session(self, session_id: str, timeout: float = 120) -> dict:
        """Resume an existing session — the ACP form of `--resume`.

        Replays the conversation as updates and appends to the SAME transcript
        file, so the durable record stays one file per session.
        """
        result = self.conn.request(
            "session/load",
            self._with_meta({"sessionId": session_id, "cwd": str(self.cwd), "mcpServers": []}),
        ).result(timeout=timeout)
        self.session_id = session_id
        return result

    def prompt(self, text: str) -> Pending:
        """Send a prompt. Returns immediately — the caller decides whether to
        block, so a second prompt can be sent mid-turn (steering)."""
        return self.conn.request("session/prompt", {
            "sessionId": self.session_id,
            "prompt": [{"type": "text", "text": text}],
        })

    @property
    def supports_steering(self) -> bool:
        """The adapter said, in `initialize`, that it takes `steer`. False for an
        adapter attached after a restart: its `initialize` was another process's."""
        meta = (getattr(self, "init_result", None) or {}).get("_meta") or {}
        return bool(isinstance(meta, dict) and (meta.get("steering") or {}).get("supported"))

    def steer(self, text: str) -> Pending:
        """Deliver `text` INTO the turn that is running, as a person typing while
        the agent works: the adapter injects it at the model's next step and holds
        the turn's `session/prompt` reply until the injected message has been
        answered too. Its result's `outcome` is `injected`, or `promptRequired`
        when no turn is running, in which case nothing was delivered: the caller
        sends it as an ordinary prompt (`idleBehavior: promptRequired`; without it
        the adapter would start that turn itself, detached from any reply)."""
        return self.conn.request(STEER_METHOD, {
            "sessionId": self.session_id,
            "prompt": [{"type": "text", "text": text}],
            "_meta": {"steering": {"idleBehavior": "promptRequired"}},
        })

    def cancel(self) -> None:
        """The Escape equivalent. A notification, not a request."""
        self.cancel_sent = True
        self.conn.notify("session/cancel", {"sessionId": self.session_id})

    def set_mode(self, mode_id: str) -> Pending:
        return self.conn.request("session/set_mode",
                                 {"sessionId": self.session_id, "modeId": mode_id})

    def close(self, timeout: float = 10, grace: float = CLOSE_GRACE_SECONDS) -> None:
        """End the adapter and the claude it started.

        Closing the connection ends the adapter's stdin. On POSIX the adapter is
        then sent SIGTERM, which it handles by ending its claude. On Windows
        terminate() is TerminateProcess on node alone (or on cmd.exe alone, for a
        .cmd shim): the claude.exe under it lived on, `wait_released` timed out,
        and the next turn resumed the session beside a live process, forking its
        transcript. So there the adapter first gets `grace` seconds to exit on its
        own (a healthy one does on EOF, taking claude with it), and then the whole
        tree goes, with taskkill /T."""
        if self.conn is not None:
            self.conn.close()
        if self.proc is None or self.proc.poll() is not None:
            return
        if os.name == "nt":
            try:
                self.proc.wait(timeout=grace)
                return
            except subprocess.TimeoutExpired:
                _kill_tree(self.proc.pid)
        else:
            self.proc.terminate()
        try:
            self.proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            self.proc.kill()

"""What canopy's root daemons share: `job_broker.py`, `turn_broker.py` and `aws_broker.py`.

Each is a Unix socket any local process may connect to, that answers only a runner of this machine,
told by the kernel (`SO_PEERCRED`) and never by the request. This is that half: the bounded server,
one request read by a deadline, root's record of the runners, and the unit a daemon installs itself
as. What a daemon answers is its own file. Installed beside each daemon from the same sha
(`cloud_runner._bundle`), so stdlib only.

`kms_broker.py` keeps its own copy of the few lines it needs: it is one file, put in place by the
paths that repair a box, and must start with nothing beside it.
"""
from __future__ import annotations

import hashlib
import json
import os
import pathlib
import re
import socket
import socketserver
import struct
import subprocess
import threading
import time

RUNNERS_FILE = os.environ.get("CANOPY_RUNNERS_FILE", "/etc/canopy-runner/runners.json")
MAX_CONNECTIONS = 16
MAX_HEAD = 256 * 1024
HEAD_DEADLINE_SECONDS = 5.0


def logger(name: str):
    def log(msg: str) -> None:
        # One call, one journal line, whatever is quoted in it: only this daemon starts a line.
        print(f"[{name}] {' '.join(str(msg).splitlines())}", flush=True)
    return log


# ── the record of what a daemon did ─────────────────────────────────────────
#
# One `record {...}` line for each thing a daemon did for a caller (`used`), would not do (`refused`)
# or could not (`failed`). Root reads them from the journal every minute and sends them to canopy-web
# (`cloud_runner.broker_records`; docs/architecture/logging.md), so neither the caller nor its runner
# has a hand in it. `uid`, and a `turn` from `peer_turn`, are the kernel's and root's word; the fields
# listed in `claimed` are only what the request said.

_TURN = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_AGENT = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
#: Where root starts an agent's turn as its own user (`turn_names.unit_name`). In system.slice, so not
#: a unit a user made for itself.
_TURN_UNIT = re.compile(rf"^0::/system\.slice/canopy-turn-({_TURN.pattern})-\d+\.service(?:/|$)", re.M)


def record(log, outcome: str, uid: int, said: str = "", **facts) -> None:
    doc = {"outcome": outcome, "uid": uid, **{k: v for k, v in facts.items() if v}}
    log("record " + json.dumps({**doc, "said": said[:500]} if said else doc))


def named(req, ops) -> dict:
    """The operation, turn and agent a request names, when they are well formed: its word only."""
    if not isinstance(req, dict):
        return {}
    op, turn, agent = req.get("op"), req.get("turn"), req.get("slug") or req.get("agent")
    said = {"turn": turn if isinstance(turn, str) and _TURN.fullmatch(turn) else "",
            "agent": agent if isinstance(agent, str) and _AGENT.fullmatch(agent) else ""}
    return {"op": op if isinstance(op, str) and op in ops else "", **said, "claimed": [k for k, v in said.items() if v]}


def peer_turn(sock: socket.socket, uid: int, proc: str = "/proc") -> str:
    """The turn whose unit the connecting process runs in, from the kernel, or ""."""
    try:
        pid = struct.unpack("3i", sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i")))[0]
        # Its uid again: a process that has gone may have left its pid to another user's.
        if pid <= 0 or os.stat(f"{proc}/{pid}").st_uid != uid:
            return ""
        found = _TURN_UNIT.search(pathlib.Path(f"{proc}/{pid}/cgroup").read_text())
    except (OSError, ValueError):
        return ""
    return found.group(1) if found else ""


#: What root notes of a turn it starts, in the turn's own folder (root's): the agent and the chat it is for.
TURN_NOTE = "turn.json"
_CHAT = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")


def leave_turn_note(folder: pathlib.Path, slug: str, chat: str) -> None:
    """ROOT, as it starts a turn as its agent's own user: whose it is and which chat it drives. The AWS
    broker opens a chat's secrets by it (`aws_broker.answer_open_chat_secret`)."""
    tmp = folder / f"{TURN_NOTE}.new"
    tmp.unlink(missing_ok=True)
    with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as fh:
        json.dump({"slug": slug, "chat": chat.lower() if _CHAT.fullmatch(chat.lower()) else ""}, fh)
    os.replace(tmp, folder / TURN_NOTE)


def read_turn_note(folder: pathlib.Path) -> tuple[str, str]:
    """(agent, chat id) from `leave_turn_note`, each "" when it isn't there."""
    try:
        doc = json.loads((folder / TURN_NOTE).read_text())
        slug, chat = doc["slug"], doc["chat"]
    except (OSError, ValueError, KeyError, TypeError):
        return "", ""
    return (slug if isinstance(slug, str) and _AGENT.fullmatch(slug) else "",
            chat if isinstance(chat, str) and _CHAT.fullmatch(chat) else "")


class Refused(Exception):
    """A request this daemon won't carry out. Its message goes to the caller as it is; `extra` is
    what else the reply says."""
    extra: dict = {}


def turn_user(runner_id: str, slug: str) -> str:
    """The Linux user of an agent's turns: `ct-<runner>-<agent>`, or a hashed name when that would
    pass Linux's 32 characters."""
    name = f"ct-{runner_id}-{slug}"
    if len(name) <= 32:
        return name
    return "ct-" + hashlib.sha256(f"{runner_id}/{slug}".encode()).hexdigest()[:20]


def runner_rows(path: str | None = None) -> dict[int, dict]:
    """uid -> its row in root's runners.json. Only real users: never root, never a missing uid."""
    try:
        doc = json.loads(pathlib.Path(path or RUNNERS_FILE).read_text())
    except (OSError, ValueError):
        return {}
    return {r["uid"]: r for r in doc.get("runners") or [] if type(r.get("uid")) is int and r["uid"] > 0}


def systemd_version(run=subprocess.run) -> int:
    try:
        out = run(["systemctl", "--version"], capture_output=True, text=True, timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return 0
    m = re.match(r"systemd (\d+)", out or "")
    return int(m.group(1)) if m else 0


# ── the socket ──────────────────────────────────────────────────────────────

def peer_uid(sock: socket.socket) -> int:
    """The connecting process's uid, from the kernel (Linux SO_PEERCRED)."""
    creds = sock.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, struct.calcsize("3i"))
    return struct.unpack("3i", creds)[1]


class Server(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    """A thread per connection, and at most `max_connections` of them: any local process may connect,
    and a flood of idle connections must not take the daemon from every runner."""
    daemon_threads = True

    def __init__(self, path: str, handler, *, uid_of=peer_uid, max_connections: int = MAX_CONNECTIONS):
        self.uid_of = uid_of
        self._slots = threading.BoundedSemaphore(max_connections)
        super().__init__(path, handler)

    def process_request(self, request, client_address):
        if not self._slots.acquire(blocking=False):
            try:
                request.sendall(b'{"error": "busy: too many connections"}\n')
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self._slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._slots.release()


def read_head(sock, deadline: float) -> tuple:
    """The request line and whatever of the body came with it. A deadline for the whole line:
    a per-read timeout would let a client drip a byte at a time and hold a slot."""
    buf = b""
    while b"\n" not in buf:
        if len(buf) > MAX_HEAD:
            return None, b""
        left = deadline - time.monotonic()
        if left <= 0:
            return None, b""
        sock.settimeout(left)
        try:
            chunk = sock.recv(65536)
        except (TimeoutError, OSError):
            return None, b""
        if not chunk:
            return None, b""
        buf += chunk
    line, _, rest = buf.partition(b"\n")
    return line, rest


def read_body(sock, rest: bytes, size: int, deadline: float) -> bytes:
    """The `size` bytes after the request line, of which `rest` came with it."""
    parts, have = [rest], len(rest)
    while have < size:
        left = deadline - time.monotonic()
        if left <= 0:
            raise Refused("The request's body didn't arrive in time.")
        sock.settimeout(left)
        try:
            chunk = sock.recv(min(1 << 20, size - have))
        except (TimeoutError, OSError):
            raise Refused("The request's body didn't arrive.") from None
        if not chunk:
            raise Refused("The request's body was cut short.")
        parts.append(chunk)
        have += len(chunk)
    return b"".join(parts)[:size]


class RunnerRequest(socketserver.BaseRequestHandler):
    """One request from a runner of this machine: a JSON line, answered with one. A daemon says who
    may ask (`caller`) and what the answer is (`reply`). Each is recorded (`record`), but for a
    `status`; a daemon that answers a request itself records it itself."""
    name = "broker"
    ops: dict | tuple = ()   # the operations it knows, for the record

    def log(self, msg: str) -> None:
        raise NotImplementedError

    def caller(self, uid: int):
        """Who `uid` is here, or None for anyone but a runner."""
        raise NotImplementedError

    def reply(self, req, rest: bytes, caller) -> dict | None:
        """The answer to a request, not yet looked at; None when it has already been sent."""
        raise NotImplementedError

    def handle(self) -> None:
        conn = self.request
        try:
            uid = self.server.uid_of(conn)
        except OSError:
            uid = -1
        line, rest = read_head(conn, time.monotonic() + HEAD_DEADLINE_SECONDS)
        caller, req, outcome = self.caller(uid), None, "refused"
        if caller is None:
            reply = {"error": f"uid {uid} is not a runner on this machine"}
        elif line is None:
            reply = {"error": "No whole request arrived."}
        else:
            try:
                req = json.loads(line.decode())
                reply = self.reply(req, rest, caller)
            except ValueError:   # not JSON, not UTF-8
                reply = {"error": "That isn't a request."}
            except Refused as exc:
                reply = {"error": str(exc), **exc.extra}
            except Exception as exc:  # noqa: BLE001 - one request never takes the daemon down
                self.log(f"uid {uid}: {type(exc).__name__}: {exc}")
                outcome = "failed"
                reply = {"error": f"The {self.name} hit an error."}
        if reply is None:
            return
        what = named(req, self.ops)
        if "error" in reply:
            record(self.log, outcome, uid, reply["error"], **what)
        elif what.get("op") != "status":
            record(self.log, "used", uid, **what)
        send_line(conn, reply)


def send_line(conn, reply: dict, seconds: float = 5) -> None:
    try:
        conn.settimeout(seconds)
        conn.sendall((json.dumps(reply) + "\n").encode())
    except OSError:
        pass   # whoever asked has gone


def listen(path: str, make, *, first=lambda server: None):
    """`make(path)`, on a socket any local process may connect to once `first(server)` is done."""
    os.makedirs(os.path.dirname(path), mode=0o755, exist_ok=True)
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
    server = make(path)
    first(server)
    os.chmod(path, 0o666)
    return server


# ── the unit ────────────────────────────────────────────────────────────────

def bundle_code(here: pathlib.Path, names: tuple) -> str:
    """The name of the code installed in `here`, as `cloud_runner.bundle_code` works it out."""
    return hashlib.sha256(b"".join(p.read_bytes() for p in (here / n for n in names) if p.is_file())).hexdigest()[:16]


def write_unit(path: pathlib.Path, text: str, run=subprocess.run) -> bool:
    """Whether the unit changed."""
    try:
        if path.read_text() == text:
            return False
    except OSError:
        pass
    path.write_text(text)
    run(["systemctl", "daemon-reload"], capture_output=True)
    return True


def install_daemon(path: pathlib.Path, text: str, run=subprocess.run) -> bool:
    """ROOT: the unit at `path`, started. Idempotent: it restarts only when the unit changed, and a
    unit names its code (`bundle_code`), so new code is a changed unit. -> whether it changed.

    --no-block: `--setup-runners` runs this inside canopy-runners.service, which these units are
    After=, so waiting for one would be waiting for our own caller to finish."""
    changed = write_unit(path, text, run)
    run(["systemctl", "enable", "--now", "--no-block", path.name], capture_output=True)
    if changed:
        run(["systemctl", "restart", "--no-block", path.name], capture_output=True)
    return changed

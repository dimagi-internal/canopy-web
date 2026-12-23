#!/usr/bin/env python3
"""Canopy cloud runner — a headless `kind=cloud` executor for EC2.

Self-contained (stdlib only) on purpose: the emdash-coupled runner/canopy_runner
drives a GUI over CDP, which is wrong for a headless box. This pairs a cloud runner,
claims harness Turns, runs `claude -p` (stream-json) on the turn's prompt, streams
the assistant/tool output into the TurnEvent ledger, and finishes the turn.

SESSION-CAPABLE, OPT-IN: this runner CAN declare
`capabilities.sessions` (RUNNER_SESSIONS=1; default OFF) to become eligible to claim
chat/session-targeted Turns — see Runner.session_capable() in apps/harness/models.py.
It is off by default for a runner started by hand (runner.cfn.yaml turns it on);
see the RUNNER_SESSIONS comment at its declaration for the durable-record path a
session turn depends on. Every
raw stream-json line the CLI emits is ALSO forwarded verbatim to
POST /turns/{id}/transcript (batched by bytes; see runner/ec2/README.md), in
addition to the reduced TurnEvents. And a session turn's CLI session id is captured
from the stream and round-tripped through the existing resolve-session/record-session
RPCs so a later turn on the same canopy Session — or an agent turn on the same
named thread, e.g. one email thread (`_agent_thread_key`) — can `--resume` it instead of
cold-starting — see _session_resume_plan / _record_session_resume below for exactly
which field carries that id and why.

Config comes from the environment (see runner/ec2/README.md):
  CANOPY_BASE_URL   e.g. https://canopy.dimagi.com
  CANOPY_TOKEN      OPTIONAL once the box's device key is approved: a person's PAT,
                    used only to pair a new box and register its device key. After
                    that the box signs in as itself (`_bearer`, keyless).
  RUNNER_NAME       display name (default: this hostname)
  RUNNER_PROJECTS   comma-separated repo names this runner may drive (e.g. canopy-web)
  RUNNER_AGENTS     comma-separated agent slugs this runner may drive (e.g. echo,ada)
  RUNNER_SESSIONS   whether this runner claims chat/session turns (default: OFF —
                     opt-in; see the RUNNER_SESSIONS declaration for why)
  RUNNER_HOST       stable identity for session-reuse gating (default: RUNNER_NAME).
                     Analogous to emdash's per-macOS-account host, but for a headless
                     box it just needs to be STABLE across process restarts on the
                     SAME instance — a new EC2 instance getting a new value is the
                     correct behavior (see _session_resume_plan).
  RUNNER_WORKSPACE  optional workspace slug (defaults to the token's default)
  CLAUDE_BIN        path to the claude binary (default: claude)
  WORK_DIR          scratch dir for project/session turns and clone-less agents
                     (default: /tmp/canopy-runner-work)
  AGENT_ROOT         where bootstrapped agent clones live (default: /opt/agents);
                     an agent turn with a clone here runs in its OWN worktree of
                     it, WORK_DIR/agents/<slug>/<turn>
  RUNNER_SRC_DIR    the runner's OWN canopy-web clone (default:
                     /opt/canopy-runner/src) — the in-repo packages it imports and
                     the bootstrap_agents.sh it runs come from here, never from a
                     clone agent turns can reach
  CANOPY_WEB_REPO_DIR/CANOPY_WEB_REPO_URL  the shared canopy-web clone the
                     auto-updater reads (`git show`), and the repo URL both use
  POLL_SECONDS      idle poll interval (default: 15)
  STATE_FILE        runner-id cache (default: ~/.canopy-cloud-runner.json)
  RUNNER_HOME       where this runner's bytes + its two auto-update files live
                     (default: /opt/canopy-runner) — `build-info.json` says what
                     code is installed, `in-flight` says whether now is a safe
                     moment to replace it. Both are written here and read by
                     runner/ec2/update_runner.sh.
`claude` authenticates from CLAUDE_CODE_OAUTH_TOKEN (a dedicated setup-token from
Secrets Manager, staged into the service env by cloud-init). AGENT_SLUGS /
AGENT_REPO_ORG / GITHUB_TOKEN are consumed by
bootstrap_agents.sh (see runner/ec2/README.md), not this file directly.
"""
from __future__ import annotations

import abc
import base64
import codecs
import collections
import contextlib
import copy
import datetime
import fcntl
import fnmatch
import functools
import glob
import gzip
import hashlib
import hmac
import http.client
import importlib
import inspect
import io
import json
import os
import pathlib
import pty
import re
import secrets
import select
import shlex
import shutil
import signal
import socket
import stat
import struct
import subprocess
import sys
import tarfile
import tempfile
import termios
import threading
import time
import typing
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zlib

#: A box's address when it differs from its stack parameter. Moving a box is
#: manual: write the new https address here and restart the service. Not
#: runner.env: the unit's ExecStartPre (canopy-fetch-env) re-renders that from the
#: stack parameter on EVERY start. Nothing re-renders this file. cloud-ec2-2's
#: stack still names labs.connect.dimagi.com/canopy, so this file is what keeps it
#: on canopy.dimagi.com — do not delete it there.
BASE_URL_OVERRIDE_FILE = os.environ.get("CANOPY_BASE_URL_OVERRIDE_FILE",
                                        "/opt/canopy-runner/base_url.override")


def _initial_base_url() -> str:
    """The env's address, unless this box has moved (BASE_URL_OVERRIDE_FILE). A
    moved box also exports the new address to its children (bootstrap_agents.sh,
    the canopy CLI), which read CANOPY_BASE_URL / CANOPY_WEB_API_URL themselves."""
    env = os.environ.get("CANOPY_BASE_URL", "").rstrip("/")
    try:
        moved = pathlib.Path(BASE_URL_OVERRIDE_FILE).read_text().strip().rstrip("/")
    except Exception:  # noqa: BLE001 — no file is the normal case
        moved = ""
    if not moved.startswith("https://"):
        return env
    os.environ["CANOPY_BASE_URL"] = moved
    if os.environ.get("CANOPY_WEB_API_URL", "").rstrip("/") in ("", env):
        os.environ["CANOPY_WEB_API_URL"] = moved
    return moved


BASE_URL = _initial_base_url()
TOKEN = os.environ.get("CANOPY_TOKEN", "")
RUNNER_NAME = os.environ.get("RUNNER_NAME") or f"cloud-{socket.gethostname()}"


def _csv(name: str) -> list[str]:
    return [x.strip() for x in (os.environ.get(name, "") or "").split(",") if x.strip()]


def _bool_env(name: str, default: bool) -> bool:
    """A tri-state env flag: unset -> `default`; anything else -> its truthiness,
    with the obvious falsy spellings ("0"/"false"/"no"/"") honored regardless of
    case. Same env-var-only philosophy as _csv (no JSON in the env file)."""
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() not in ("0", "false", "no", "")


# Capabilities as plain comma-separated env vars — no JSON in the env file, which
# bash `source` and systemd EnvironmentFile both mangle (they strip the quotes).
RUNNER_CAPS: dict[str, object] = {}
if _csv("RUNNER_PROJECTS"):
    RUNNER_CAPS["projects"] = _csv("RUNNER_PROJECTS")
if _csv("RUNNER_AGENTS"):
    RUNNER_CAPS["agents"] = _csv("RUNNER_AGENTS")
# This box can finish an agent's Google sign-in ("Connect Google mailbox") itself, so
# canopy-web never holds the token (`_drain_google_mint`).
RUNNER_CAPS["google_mint"] = True
# The durable-record path: a session turn ships its transcript rows via
# POST /runners/{id}/session-stream -> services.persist_transcript_rows
# (`_ship_transcript_rows`), lands ordinal-keyed Message rows, and resumes its
# CLI session on the next turn. RUNNER_SESSIONS therefore defaults ON in
# runner.cfn.yaml; this env default stays OFF so a runner started by hand,
# outside the template, opts in deliberately.
#
# That path depends on two things, and either failing silently loses the
# conversation:
#   * the WS claim frame (apps/realtime/consumers._serialize_turn) must carry
#     origin_ref, or `_chat_session_id` comes back "" and BOTH the stable
#     per-session cwd and `_ship_transcript_rows` silently no-op;
#   * `canopy_transcript` must be installed by a method Ubuntu 24.04 accepts
#     (PEP 668 + no pip), or `_transcript_core()` returns None regardless.
# A runner that streams a perfect-looking live reply and then loses the
# conversation is worse than one that never claims.
#
# /runners/{id}/streams + /backfills are implemented too
# (_sync_session_streams / _drain_backfills), so an attached viewer gets a live
# transcript tail rather than the reduced TurnEvent stream, and a
# server-requested backfill rebuilds history, matching runner/canopy_runner for
# session work.
RUNNER_SESSIONS = _bool_env("RUNNER_SESSIONS", False)
if RUNNER_SESSIONS:
    RUNNER_CAPS["sessions"] = True
RUNNER_WORKSPACE = os.environ.get("RUNNER_WORKSPACE", "")
# A stable identity for THIS process/instance, load-bearing for session-reuse
# gating (RunnerBinding.reusable_by requires host to match — see
# _session_resume_plan). Unlike emdash's per-macOS-account host, a headless box
# has no account concept; RUNNER_NAME (which defaults to the hostname) is a fine
# stand-in as long as it is stable across restarts of the SAME instance.
RUNNER_HOST = os.environ.get("RUNNER_HOST") or RUNNER_NAME
CLAUDE_BIN = os.environ.get("CLAUDE_BIN", "claude")
WORK_DIR = os.environ.get("WORK_DIR", "/tmp/canopy-runner-work")
# Agent-fleet bootstrap (runner/ec2/bootstrap_agents.sh) — see
# bootstrap_agent_fleet() below for why this runs from here and not cloud-init.
AGENT_ROOT = os.environ.get("AGENT_ROOT", "/opt/agents")
#: Which agents this box has clones (and gog credentials) for. Set by cloud-init
#: from the same CFN parameter bootstrap_agents.sh provisions from, so the list
#: the mailbox map is built from is the list that was actually provisioned.
AGENT_SLUGS = os.environ.get("AGENT_SLUGS", "")
#: The timer half of inbox delivery. The doorbell is the delivery mechanism; this
#: is the AUDITOR — mail the timer finds is mail push failed to ring for, which is
#: what makes a broken watch loud instead of silent. Same 300s as the laptop.
INBOX_POLL_SECONDS = int(os.environ.get("INBOX_POLL_SECONDS", "300"))
CANOPY_WEB_REPO_DIR = os.environ.get("CANOPY_WEB_REPO_DIR", "/opt/canopy-web")
CANOPY_WEB_REPO_URL = os.environ.get("CANOPY_WEB_REPO_URL", "https://github.com/dimagi-internal/canopy-web.git")
#: The runner's own clone, kept apart from CANOPY_WEB_REPO_DIR on purpose. That
#: one is reachable by agent turns (it is where anything that wants a canopy-web
#: checkout finds one), and a turn can leave it on a local branch: the
#: next start's `git pull --ff-only` would fail, the packages below would never be put on
#: sys.path, and the box would run with no transcripts, no inbox and no ACP
#: while reporting ready. Nothing but this process writes here, and it is reset
#: to origin/main on every start rather than merged into.
RUNNER_SRC_DIR = os.environ.get("RUNNER_SRC_DIR", "/opt/canopy-runner/src")

#: Which commits this box runs as code: only a full commit id that canopy-web's
#: main contains. canopy-web names the sha (build-info's, which the updater took
#: from `expected_code_sha`); it does not decide what counts as runner code. Main is
#: fetched by this explicit refspec, never a server-named commit, and the sha is
#: checked against it (`_commit_on_main`). The twin of update_runner.sh
#: `trusted_commit`; a signed-release check later replaces both, not their callers.
MAIN_REFSPEC = "+refs/heads/main:refs/remotes/origin/main"
MAIN_REF = "refs/remotes/origin/main"
_COMMIT_ID = re.compile(r"[0-9a-f]{40}")


def _commit_on_main(git, sha: str) -> bool:
    """Is `sha` a full commit id that the clone's origin/main contains? `git(*args)`
    runs git in that clone and returns a CompletedProcess. False whenever it cannot
    tell: fail closed."""
    if not _COMMIT_ID.fullmatch(sha or ""):
        return False
    try:
        return git("merge-base", "--is-ancestor", sha, MAIN_REF).returncode == 0
    except Exception:  # noqa: BLE001
        return False
POLL_SECONDS = int(os.environ.get("POLL_SECONDS", "15"))
# App-level heartbeat cadence (keeps the lease + status fresh).
HEARTBEAT_SECONDS = int(os.environ.get("HEARTBEAT_SECONDS", "20"))
# Short recv poll so the WS loop regains control regularly and drives the heartbeat
# on a wall clock. MUST stay below uvicorn's --ws-ping-interval (5s): the server
# pings every 5s and websocket-client auto-pongs and keeps recv() looping, so a
# heartbeat gated on recv() timing out would never fire and the runner would go
# stale while still connected.
WS_POLL_TIMEOUT = float(os.environ.get("WS_POLL_TIMEOUT", "3"))
# How often to tail the transcripts of sessions a viewer is attached to. This is
# the live view's latency floor, so it is deliberately far tighter than
# POLL_SECONDS (the turn-claim clock): at 15s a watcher sees a streaming reply
# arrive in 15-second lumps. Costs one small GET /streams per tick when idle.
STREAM_POLL_SECONDS = float(os.environ.get("STREAM_POLL_SECONDS", "3"))
# Idle back-off for that clock: once no transcript has grown for
# STREAM_IDLE_AFTER_SECONDS, tail every STREAM_IDLE_POLL_SECONDS instead. A
# viewer attaching rings the `stream` doorbell, which syncs at once whatever the
# clock says, and the first growth snaps the clock back to STREAM_POLL_SECONDS.
# At 3s an idle box would ask /streams 1,200 times an hour for nothing.
STREAM_IDLE_AFTER_SECONDS = float(os.environ.get("STREAM_IDLE_AFTER_SECONDS", "60"))
STREAM_IDLE_POLL_SECONDS = float(os.environ.get("STREAM_IDLE_POLL_SECONDS", "15"))
# How often the lease-renewal thread heartbeats WHILE a turn is executing (both
# loops block inside run_claude() for the whole turn, so nothing else heartbeats
# during that window). Must stay comfortably under DEFAULT_LEASE_SECONDS (900s,
# apps/harness/services.py) or a long turn gets swept LOST mid-execution.
LEASE_HEARTBEAT_SECONDS = int(os.environ.get("LEASE_HEARTBEAT_SECONDS", "60"))
STATE_FILE = pathlib.Path(os.environ.get("STATE_FILE", str(pathlib.Path.home() / ".canopy-cloud-runner.json")))
#: When this runner last finished a bootstrap (unix seconds), beside its state file.
BOOTSTRAPPED_MARKER = STATE_FILE.with_name(".canopy-bootstrapped-at")
#: What bootstrap_agents.sh is replacing right now, beside the state file: "tools" while
#: it reinstalls `claude` or `canopy`, "agent:<slug>" while it prepares that agent. See
#: `setting_up`. A file because the script is another process; older than
#: SETUP_HOLD_MAX_SECONDS it is what a killed script left, and means nothing.
SETUP_HOLD_FILE = STATE_FILE.with_name(".canopy-setup-hold")
SETUP_HOLD_MAX_SECONDS = int(os.environ.get("SETUP_HOLD_MAX_SECONDS", "600"))

# Where this runner's bytes live, and the two files the auto-updater
# (runner/ec2/update_runner.sh) shares with it:
#   build-info.json — what code is installed, stamped by whoever installed it.
#   in-flight       — how many turns this box is carrying right now.
#   runner-token.json — this box's current runner token (0600), so the updater
#                     reads its expected code as the box, not with a PAT.
RUNNER_HOME = pathlib.Path(os.environ.get("RUNNER_HOME", "/opt/canopy-runner"))
BUILD_INFO_FILE = pathlib.Path(os.environ.get("BUILD_INFO_FILE", str(RUNNER_HOME / "build-info.json")))
IN_FLIGHT_FILE = pathlib.Path(os.environ.get("IN_FLIGHT_FILE", str(RUNNER_HOME / "in-flight")))
RUNNER_TOKEN_FILE = pathlib.Path(os.environ.get("RUNNER_TOKEN_FILE", str(RUNNER_HOME / "runner-token.json")))

# Bound on reaping the claude subprocess in run_claude's cleanup (review N1) —
# a bare, untimed proc.wait() can hang the RUNNER forever if the child is still
# alive with an undrained stdout pipe (a mid-loop exception leaves exactly that
# state). Always kill/close before waiting, and never wait unboundedly.
PROC_REAP_TIMEOUT_SECONDS = 15.0

# The server caps a single POST /turns/{id}/transcript body at 1 MiB of line bytes
# (apps/harness/api.py::TRANSCRIPT_APPEND_MAX_BYTES) and 422s over it — batch well
# under that so this runner never has to handle (or silently drop on) that error.
TRANSCRIPT_APPEND_MAX_BYTES = 900 * 1024
# Flush the accumulated raw-line buffer once it reaches this many bytes...
TRANSCRIPT_FLUSH_BYTES = 512 * 1024
# ...or this many seconds have passed since the last flush, whichever comes first —
# a quiet turn (waiting on a long tool call) must not sit on unflushed lines forever.
TRANSCRIPT_FLUSH_SECONDS = 10.0

_stop = False
#: Set by the stop handler when the box itself is powering off (`_handle_stop`).
_SHUTTING_DOWN = False


def _log(msg: str) -> None:
    """Every line this daemon says. One said while an exception is being handled counts that exception in the error
    report (`_report_errors`): here the log line IS where a failure that was survived shows."""
    print(f"[cloud-runner] {msg}", flush=True)
    _count_error()


def _count_error() -> None:
    """Counts the exception being handled, if any. Nothing until `_report_errors` replaces it."""


_REPORTS_ERRORS = False


class CanopyCliFailed(subprocess.SubprocessError):
    """The canopy CLI ran and said no, or could not reach canopy. A program that failed, so `error_report.NOT_OURS`
    covers it; the caller's log line, health check or the turn's own note says why."""


def _cli_failure(res: subprocess.CompletedProcess) -> Exception:
    """What to raise for a canopy CLI run that gave no usable answer, in the CLI's own words. A CLI that crashed, or
    ended well and answered something unreadable, is canopy's own defect: a RuntimeError, which is counted."""
    said = " ".join((res.stderr or "").split())      # never stdout: some of these commands print credentials there
    ours = res.returncode == 0 or "Traceback (most recent call last)" in (res.stderr or "")
    return (RuntimeError if ours else CanopyCliFailed)(said[-300:] or f"exit {res.returncode}")


def _clone_is_this_version() -> bool:
    """Is the clone at the commit this daemon was installed from? Yes when no stamp says which commit that is."""
    sha = build_info()["sha"]
    if not sha:
        return True
    try:
        head = subprocess.run(["git", "-C", RUNNER_SRC_DIR, "rev-parse", "HEAD"], timeout=10,
                              capture_output=True, text=True)
    except (OSError, subprocess.SubprocessError):
        return False
    return head.returncode == 0 and head.stdout.strip() == sha


def _report_errors(runner_id: str) -> None:
    """Report this daemon's own errors to canopy: their kind, where in this code and how often, never what they said
    (`canopy_runner/error_report.py`, off the clone; without it this box runs the same and reports none). The classes
    this file raises to say no, or to give up on purpose, are answers and not errors.

    Called at the start, and again once the clone is current: until then a new box has none, and an updated one still
    has the clone of the version before. That one's reporter is not used: what it leaves out is what THAT version left
    out, and its reports would carry this version's name."""
    global _count_error, _REPORTS_ERRORS
    if _REPORTS_ERRORS or not runner_id:
        return
    if not _clone_is_this_version():
        _log("error reports: not yet, this box's clone is not at the version it runs")
        return
    importlib.invalidate_caches()       # the clone may have changed under a folder Python has already listed
    try:
        from canopy_runner import error_report  # noqa: PLC0415
        from canopy_sdk import errors  # noqa: PLC0415
    except ImportError as exc:
        _log(f"error reports: off, {exc.name or 'a package'} is not in this box's clone ({exc})")
        return
    if error_report.install(
            lambda report: _api("POST", f"/runners/{runner_id}/errors", report, quiet=True),
            release=build_info()["sha"], root=str(pathlib.Path(__file__).resolve().parent),
            ignore=(JobRefused, StoredAgentError, MintTimeout, ForkError, ConfineError)):
        _count_error, _REPORTS_ERRORS = errors.capture, True


# ── keyless: the box signs in as itself ─────────────────────────────────────
# The box's API credential is a RunnerAccessToken canopy-web hands it for a fresh
# proof of its APPROVED device key — this box's EC2 instance role
# (`POST /api/runner-sessions/`, canopy-web apps/harness/api_runner_sessions.py).
# It lasts an hour and opens the runner protocol only, so no long-lived secret
# has to live on the box. CANOPY_TOKEN (a person's PAT) is only the fallback for
# a box whose key is not approved yet — and the reason this exists: a
# revoked PAT would otherwise lose every turn the box claims.
_RUNNER_TOKEN = {"raw": "", "exp": 0.0, "failed_at": 0.0, "announced": False}
_RUNNER_TOKEN_LOCK = threading.Lock()
#: Get the next token this long before the current one runs out.
RUNNER_TOKEN_RENEW_SECONDS = 600
#: After a failed exchange, wait this long before trying again (the fallback, if
#: any, is used meanwhile) — a pending key must not cost an STS round trip per call.
RUNNER_TOKEN_RETRY_SECONDS = 60


def _exchange_device_proof(runner_id: str) -> bool:
    """Trade a fresh device proof for a runner token — the instance role's, or for a
    runner on a machine of several its own software key's (`_exchange_runner_proof`). Never raises."""
    if RUNNER_INSTANCE:
        raw, exp = _exchange_runner_proof(runner_id)
        if not raw:
            return False
        _RUNNER_TOKEN.update(raw=raw, exp=exp)
        _share_runner_token(raw, exp)
        if not _RUNNER_TOKEN["announced"]:
            _RUNNER_TOKEN["announced"] = True
            _log(f"keyless: runner {RUNNER_INSTANCE} signed in with its own device key (no PAT, no instance role)")
        return True
    url = f"{BASE_URL}/api/runner-sessions/"
    headers = _aws_proof_headers(url)
    if not headers:
        return False
    req = urllib.request.Request(url, data=json.dumps({"runner": runner_id}).encode(),
                                 method="POST")
    for name, value in headers.items():
        req.add_header(name, value)
    req.add_header("Content-Type", "application/json")
    req.add_header("X-Canopy-Client", "canopy-cloud-runner")
    req.add_header("User-Agent", f"canopy-cloud-runner host={socket.gethostname()}")
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            body = json.loads(resp.read() or b"{}")
    except urllib.error.HTTPError as exc:
        _log(f"keyless: canopy-web refused the device proof ({exc.code}) — is this box's "
             f"device key approved? (Settings → Security → Device keys)")
        return False
    except Exception as exc:  # noqa: BLE001
        _log(f"keyless: could not reach canopy-web for a runner token ({exc})")
        return False
    raw = body.get("access_token") or ""
    try:
        exp = datetime.datetime.fromisoformat(
            str(body.get("expires_at", "")).replace("Z", "+00:00")).timestamp()
    except ValueError:
        exp = time.time() + 3000
    if not raw:
        return False
    _RUNNER_TOKEN.update(raw=raw, exp=exp)
    _share_runner_token(raw, exp)
    if not _RUNNER_TOKEN["announced"]:
        _RUNNER_TOKEN["announced"] = True
        _log("keyless: signed in with this box's device key (no PAT in use)")
    return True


def _share_runner_token(raw: str, exp: float) -> None:
    """Hand the auto-updater (a separate unit, update_runner.sh) this box's token.

    It reads its expected code with this token, not CANOPY_TOKEN from runner.env (a
    revoked PAT would make every check come back "unknown" and the box stop
    updating). 0600 and written atomically; the token opens the runner
    protocol only and lasts an hour. Never raises."""
    try:
        tmp = RUNNER_TOKEN_FILE.with_name(RUNNER_TOKEN_FILE.name + ".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            json.dump({"access_token": raw, "expires_at": exp}, fh)
        os.replace(tmp, RUNNER_TOKEN_FILE)
    except OSError as exc:
        _log(f"warn: could not share the runner token with the updater ({exc})")


def _bearer(min_life: float = RUNNER_TOKEN_RENEW_SECONDS) -> str:
    """The credential for the next canopy-web call: this box's own runner token
    while its device key can get one, else the CANOPY_TOKEN fallback.

    `min_life`: how long the token must still be good for, or a fresh one is got.
    A child process handed the token (bootstrap, prepare) cannot renew it itself,
    so it asks for one that outlives the child."""
    if _RUNNER_ID and os.environ.get("CANOPY_DEVICE_KEY", "1") != "0":
        with _RUNNER_TOKEN_LOCK:
            now = time.time()
            if _RUNNER_TOKEN["raw"] and _RUNNER_TOKEN["exp"] - now > min_life:
                return _RUNNER_TOKEN["raw"]
            if now - _RUNNER_TOKEN["failed_at"] > RUNNER_TOKEN_RETRY_SECONDS:
                if _exchange_device_proof(_RUNNER_ID):
                    return _RUNNER_TOKEN["raw"]
                _RUNNER_TOKEN["failed_at"] = now
            # An unexpired token is still good while the renewal is retried.
            if _RUNNER_TOKEN["raw"] and _RUNNER_TOKEN["exp"] > now:
                return _RUNNER_TOKEN["raw"]
    # No PAT fallback for a box that holds none by design (spec §5): a runner sharing its machine, or a box
    # paired by invitation. Without a token it reports itself unauthenticated and its
    # device-key path asks the owner — it never borrows a person's credential.
    if _no_pat_fallback():
        return ""
    return TOKEN


#: The state file's `paired_by`, read once (`_no_pat_fallback`); pairing sets it.
_PAIRED_BY: dict = {"v": None}


def _no_pat_fallback() -> bool:
    if RUNNER_INSTANCE:
        return True
    if _PAIRED_BY["v"] is None:
        try:
            _PAIRED_BY["v"] = str(json.loads(STATE_FILE.read_text()).get("paired_by") or "")
        except (OSError, ValueError, AttributeError):
            return False
    return _PAIRED_BY["v"] == "invitation"


def _drop_runner_token() -> bool:
    """Forget the runner token after a 401 (its key was revoked, or the server
    restarted its clock on it). True if there was one to drop."""
    with _RUNNER_TOKEN_LOCK:
        had = bool(_RUNNER_TOKEN["raw"])
        _RUNNER_TOKEN.update(raw="", exp=0.0, failed_at=0.0)
    return had


def _api(method: str, path: str, body: dict | None = None, *,
         prefix: str = "/api/harness",
         headers: dict | None = None, quiet: bool = False,
         _retried: bool = False) -> tuple[int, dict | None]:
    """Call canopy-web. `prefix` defaults to the harness router this runner lives
    on; pass another (e.g. `/api/events`) for the few cross-router calls. `quiet`
    leaves the failure lines (an HTTP error, an unreachable canopy-web) to a
    caller that logs its own, once; a refused token is still announced."""
    url = f"{BASE_URL}{prefix}{path}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    for name, value in (headers or {}).items():
        if value:
            req.add_header(name, value)
    bearer = _bearer()
    if bearer:
        req.add_header("Authorization", f"Bearer {bearer}")
    req.add_header("Content-Type", "application/json")
    # Provenance (canopy-web apps/common/request_context.py): what canopy records
    # as the program behind anything this request creates.
    req.add_header("X-Canopy-Client", "canopy-cloud-runner")
    req.add_header("User-Agent", f"canopy-cloud-runner host={socket.gethostname()}")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read()
            _note_token_accepted()
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        if not quiet:
            _log(f"{method} {path} -> {exc.code}: {raw[:300]!r}")
        if exc.code == 401:
            if bearer.startswith("crt_") and not _retried and _drop_runner_token():
                # A runner token can die mid-hour (its device key revoked): get
                # a fresh one — or fall back — and try this call once more.
                return _api(method, path, body, prefix=prefix, headers=headers, quiet=quiet, _retried=True)
            _note_token_refused()
        return exc.code, None
    except urllib.error.URLError as exc:
        if not quiet:
            _log(f"{method} {path} -> URLError {exc.reason}")
        return 0, None
    except (OSError, http.client.HTTPException) as exc:
        # The connection died AFTER urlopen handed back a response (or before it
        # parsed one): ConnectionResetError, RemoteDisconnected, a read timeout,
        # IncompleteRead. None of those are URLError, so they would escape every
        # caller — a turn's finish among them, which then sat EXECUTING until the
        # lease sweep marked finished work LOST. Same answer as "unreachable".
        if not quiet:
            _log(f"{method} {path} -> {type(exc).__name__} {exc}")
        return 0, None


# canopy-web refusing this box's token (a 401 on any call). While it does, the
# box must not CLAIM: a claim can still succeed over an already-open socket, and
# then the turn's events, transcript and finish are all refused and the turn is
# lost (e.g. after a PAT is revoked).
# Cleared by the next accepted call, so replacing the token recovers on its own.
_TOKEN_REFUSED_AT = 0.0


def _note_token_refused() -> None:
    global _TOKEN_REFUSED_AT
    if not _TOKEN_REFUSED_AT:
        _log("canopy-web REFUSED this box's token (401) — not claiming turns until "
             "it is replaced (secret canopy/cloud-runner/canopy-pat, then restart)")
    _TOKEN_REFUSED_AT = time.time()


def _note_token_accepted() -> None:
    global _TOKEN_REFUSED_AT
    if _TOKEN_REFUSED_AT:
        _log("canopy-web accepts this box's token again — claiming resumes")
    _TOKEN_REFUSED_AT = 0.0


# ── a turn's finish is delivered, not merely sent ─────────────────────────────
#
# A finish that does not land leaves the turn EXECUTING on canopy-web until its
# lease runs out, and the sweep then marks finished work LOST and starts a
# debugger on it. So a finish canopy-web did not accept for a reason that can
# pass (no connection, a 5xx, a refused token) is kept on disk, beside the state
# file, and re-sent on the following poll ticks with backoff until canopy-web
# answers. Its turn rides every heartbeat meanwhile, so the lease is renewed while
# the finish waits. Safe to repeat: canopy-web answers a second finish of an
# already-terminal turn 200 and changes nothing (runner_protocol.finish).
#
# Given up on: an answer that cannot change (404, 409, 422 — the turn is gone or
# was never this box's), or FINISH_GIVE_UP_SECONDS of trying.
PENDING_FINISH_FILE = STATE_FILE.with_name(".canopy-pending-finishes.json")
FINISH_RETRY_BASE_SECONDS = float(os.environ.get("FINISH_RETRY_BASE_SECONDS", "15"))
FINISH_RETRY_MAX_SECONDS = float(os.environ.get("FINISH_RETRY_MAX_SECONDS", "300"))
FINISH_GIVE_UP_SECONDS = float(os.environ.get("FINISH_GIVE_UP_SECONDS", str(6 * 3600)))
_PENDING_FINISH_LOCK = threading.Lock()


def _finish_retryable(status: int) -> bool:
    return status == 0 or status in (401, 408, 429) or status >= 500


def _read_pending_finishes() -> dict:
    try:
        data = json.loads(PENDING_FINISH_FILE.read_text())
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_pending_finishes(data: dict) -> None:
    try:
        if not data:
            PENDING_FINISH_FILE.unlink(missing_ok=True)
            return
        PENDING_FINISH_FILE.parent.mkdir(parents=True, exist_ok=True)
        tmp = PENDING_FINISH_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        os.chmod(tmp, 0o600)
        os.replace(tmp, PENDING_FINISH_FILE)
    except OSError as exc:
        _log(f"warn: could not write {PENDING_FINISH_FILE}: {exc}")


def _pending_finish_ids() -> list[str]:
    with _PENDING_FINISH_LOCK:
        return list(_read_pending_finishes())


def _post_finish(turn_id: str, body: dict) -> tuple[int, dict | None]:
    """POST a turn's finish; keep it for `_retry_pending_finishes` when canopy-web
    did not take it for a reason that can pass. Returns the first attempt's answer.
    Every way a turn ends comes through here, so its memory use goes with it here."""
    if memory := _turn_memory_take(turn_id):
        body = {**body, "memory_use": memory}
    status, data = _api("POST", f"/turns/{turn_id}/finish", body)
    if _finish_retryable(status):
        now = time.time()
        with _PENDING_FINISH_LOCK:
            pending = _read_pending_finishes()
            pending[turn_id] = {"body": body, "first_at": now, "attempts": 1,
                                "next_at": now + FINISH_RETRY_BASE_SECONDS, "last": status}
            _write_pending_finishes(pending)
        _log(f"finish of turn {turn_id[:8]} not delivered (canopy-web said {status}) — "
             "kept, and re-sent on the next poll ticks")
    return status, data


def _retry_pending_finishes(*, now: float | None = None) -> None:
    """One pass over the kept finishes that are due. Called on every poll tick."""
    now = time.time() if now is None else now
    with _PENDING_FINISH_LOCK:
        due = {tid: rec for tid, rec in _read_pending_finishes().items()
               if isinstance(rec, dict) and float(rec.get("next_at") or 0) <= now}
    if not due:
        return
    outcome: dict[str, dict | None] = {}   # None = drop it
    for turn_id, rec in due.items():
        status, _ = _api("POST", f"/turns/{turn_id}/finish", rec.get("body") or {}, quiet=True)
        attempts = int(rec.get("attempts") or 1) + 1
        if 200 <= status < 300:
            _log(f"finish of turn {turn_id[:8]} delivered on attempt {attempts}")
            outcome[turn_id] = None
        elif not _finish_retryable(status):
            _log(f"finish of turn {turn_id[:8]}: canopy-web said {status} on attempt "
                 f"{attempts} — not retrying")
            outcome[turn_id] = None
        elif now - float(rec.get("first_at") or now) >= FINISH_GIVE_UP_SECONDS:
            _log(f"GAVE UP on the finish of turn {turn_id[:8]} after {attempts} attempts "
                 f"(last: {status}) — the lease sweep will close it")
            outcome[turn_id] = None
        else:
            wait = min(FINISH_RETRY_MAX_SECONDS, FINISH_RETRY_BASE_SECONDS * 2 ** (attempts - 1))
            outcome[turn_id] = {**rec, "attempts": attempts, "next_at": now + wait, "last": status}
    with _PENDING_FINISH_LOCK:
        pending = _read_pending_finishes()
        for turn_id, rec in outcome.items():
            if turn_id not in pending:
                continue
            if rec is None:
                pending.pop(turn_id)
            else:
                pending[turn_id] = rec
        _write_pending_finishes(pending)


_FINISH_RETRIER: dict = {"thread": None}


def maybe_retry_pending_finishes() -> bool:
    """Start a retry pass when finishes are waiting and none is running. Its own
    thread: each re-send can take `_api`'s full timeout, and the WS loop that calls
    this must keep answering pings. True when started."""
    running = _FINISH_RETRIER["thread"]
    if running is not None and running.is_alive():
        return False
    if not _pending_finish_ids():
        return False
    t = threading.Thread(target=_retry_pending_finishes, name="finish-retry", daemon=True)
    _FINISH_RETRIER["thread"] = t
    try:
        t.start()
    except RuntimeError as exc:   # no thread to be had: the next tick tries again
        _log(f"warn: could not start a finish retry: {exc}")
        return False
    return True


def _token_refused() -> bool:
    return bool(_TOKEN_REFUSED_AT)


# ── code provenance + the busy marker (auto-update's two shared files) ──────
_BUILD_INFO: dict | None = None


def build_info(*, refresh: bool = False) -> dict:
    """What code is this box running — `{"sha": str, "committed_at": int}`.

    Stamped into a file by whoever INSTALLED the bytes (canopy-fetch-env for the
    first-boot seed, update_runner.sh for every update since), because there is no
    git history at /opt/canopy-runner to derive it from. The laptop runner has the
    same two provenances and the same answer: `_build_info.py`, stamped at build
    time by install-runner.sh.

    Missing, unreadable, or malformed yields empty/0 — which every consumer treats
    as UNKNOWN and stays silent about. A staleness alert fired on partial
    information is worse than no alert.

    Cached for the process's lifetime ON PURPOSE, exactly as `provenance.code_sha`
    is: this answers "which bytes did I START with". The updater rewrites the stamp
    moments before restarting the service, so re-reading it live would report the
    new sha while still executing the old code — clearing the staleness banner for
    the box that is still stale.
    """
    global _BUILD_INFO
    if _BUILD_INFO is not None and not refresh:
        return _BUILD_INFO
    info = {"sha": "", "committed_at": 0}
    try:
        raw = json.loads(BUILD_INFO_FILE.read_text())
        info["sha"] = str(raw.get("sha") or "").strip()
        info["committed_at"] = int(raw.get("committed_at") or 0)
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    _BUILD_INFO = info
    return info


_MARKER_LOCK = threading.Lock()


def _mark_in_flight(count: int) -> None:
    """Publish how many turns this box is carrying, for the auto-updater.

    An update restarts the service, so it must not land mid-turn. Same file shape
    and same semantics as the laptop's `update.mark_busy` — including that a marker
    older than 120s means the daemon has stopped writing it (stopped, wedged,
    crash-looping) and therefore must NOT read as busy: that is the case
    auto-update exists to rescue.

    `count` is what the caller's heartbeat names, which is not always every turn: the
    start and credential beats name none and a lease renewal names its own. The marker
    always says at least how many are really running (`_running_turns`), or root takes a
    busy runner for an idle one and restarts it under its turns. Written atomically: a
    half-written marker also reads as idle.

    Best-effort: a failure here can never affect a turn.
    """
    try:
        IN_FLIGHT_FILE.parent.mkdir(parents=True, exist_ok=True)
        try:
            count = max(int(count), len(_running_turns()))
        except Exception:  # noqa: BLE001 — the caller's count is still worth writing
            pass
        body = {"count": int(count), "at": time.time()}
        try:
            # `pinned`: turns a handoff could not carry (a caller's confined turn, a
            # relay that failed to start). Present only from a daemon that can hand
            # off, so the updater reads its absence as "every turn is pinned".
            if _supervised() and ADOPT_TURNS:
                body["pinned"] = int(_adoptable_in_flight()[1])
                body["handoff"] = 1
        except Exception:  # noqa: BLE001 — the count alone is still the truth
            pass
        with _MARKER_LOCK:  # every beat's thread writes it, through one temporary name
            _write_json_atomic(IN_FLIGHT_FILE, body, mode=0o644)
    except OSError:
        pass


# --- the update doorbell -----------------------------------------------------
#
# The server rings `update_available` down the WS the moment a heartbeat reports
# a sha that differs from the deployed expectation — on EVERY stale beat, so a
# missed frame costs one beat, not one timer cycle. The daemon owns the throttle.
UPDATE_NUDGE_MIN_SECONDS = 600.0
_last_update_nudge = 0.0


def _start_update_unit() -> None:
    # `systemctl start`, never running update_runner.sh as a child: the updater
    # restarts canopy-runner.service, and a child of this process would be
    # killed in the daemon's own cgroup mid-install by that restart. Handing
    # the work to systemd puts it in the unit's cgroup, where the restart it
    # performs cannot reach it. `--no-block` because the oneshot takes ~a
    # minute and this thread carries wake and heartbeat. The scoped sudoers
    # line ships in runner.cfn.yaml.
    subprocess.run(
        ["sudo", "-n", "systemctl", "start", "--no-block", "canopy-runner-update.service"],
        capture_output=True, timeout=15, check=True,
    )


def _update_request_file() -> pathlib.Path:
    """Where a runner sharing its machine asks root's updater to run now: its own state dir
    (`/home/cu-<id>/.canopy-runner`), which `canopy-runner-update.path` watches."""
    return pathlib.Path(IN_FLIGHT_FILE).parent / "update-requested"


def _request_update() -> None:
    """Ask root's updater to run now, from a runner that has no sudo (one sharing its
    machine). The updater installs the code canopy-web expects, if it is not installed,
    and restarts every runner on the machine onto it. Raises on a write it cannot make."""
    path = _update_request_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"{time.time():.0f}\n")


def _nudge_updater(expected_sha: str, *, now: float | None = None) -> bool:
    """The `update_available` doorbell: start the SEPARATE update unit now
    instead of waiting out its 30-minute timer.

    Never installs in-process — the unit re-checks staleness and the in-flight
    marker itself, so busy deferral and the crash-loop rescue are inherited,
    not re-implemented. Skips when the frame raced an install that already
    happened. Never raises: the WS loop it runs on also carries wake,
    heartbeat and claim."""
    global _last_update_nudge
    now = time.time() if now is None else now
    expected = (expected_sha or "").strip()
    installed = build_info()["sha"]
    # Empty on either side is UNKNOWN, never "stale" — the fleet provenance rule.
    if not expected or not installed or expected == installed:
        return False
    if now - _last_update_nudge < UPDATE_NUDGE_MIN_SECONDS:
        return False
    # Advance the throttle on the ATTEMPT, not the success: a broken systemctl
    # would otherwise warn on every ~20s beat, and the timer rescues that case.
    _last_update_nudge = now
    try:
        if os.environ.get("CANOPY_RUNNER_INSTANCE", "").strip():
            # A runner sharing its machine has no sudo: it asks root's updater, which
            # installs for every runner on it (`canopy-runner-update.path`).
            _request_update()
        else:
            _start_update_unit()
    except Exception as exc:  # noqa: BLE001
        _log(f"update nudge: could not start canopy-runner-update.service: {exc}")
        return False
    _log(f"update nudge: started canopy-runner-update.service "
         f"(expected {expected[:12]}, installed {installed[:12]})")
    return True


#: Agents whose `gog-token` canopy-web says changed (the `credentials_changed` frame),
#: waiting for this box to have no turn in flight. Added on the socket's thread, drained
#: on the chores thread, hence the lock.
_CREDENTIALS_PENDING: set[str] = set()
_CREDENTIALS_PENDING_LOCK = threading.Lock()


def _note_credentials_changed(slug: str) -> bool:
    """The `credentials_changed` doorbell: an agent this box may run has a new Google
    login in its vault. Remember it and run the credentials pass now if the box is idle,
    so the box copies the new token into gog within a minute instead of at the next
    30-minute timer. Returns whether the pass was started."""
    with _CREDENTIALS_PENDING_LOCK:
        _CREDENTIALS_PENDING.add(slug or "?")
    return _refresh_credentials_if_idle()


def _refresh_credentials_if_idle() -> bool:
    """Start the update unit — whose credentials pass copies each agent's vault token into
    gog (`bootstrap_agents.sh --credentials-only`) — once nothing is in flight here. The
    pass skips a busy runner (it touches the keyring a running turn uses), so starting it
    mid-turn would do nothing; the chores thread calls this on every poll tick until it
    runs. The 30-minute timer stays the backstop for a frame this box never heard.
    Never raises."""
    if _in_flight_ids():
        return False
    with _CREDENTIALS_PENDING_LOCK:
        if not _CREDENTIALS_PENDING:
            return False
        agents = ", ".join(sorted(_CREDENTIALS_PENDING))
        _CREDENTIALS_PENDING.clear()
    try:
        if os.environ.get("CANOPY_RUNNER_INSTANCE", "").strip():
            _request_update()
        else:
            _start_update_unit()
    except Exception as exc:  # noqa: BLE001
        _log(f"credentials refresh for {agents}: could not start canopy-runner-update.service: "
             f"{exc} (the 30-minute timer will run it)")
        return False
    _log(f"credentials refresh: started canopy-runner-update.service for a new Google login ({agents})")
    return True


def _heartbeat_body(active_turn_ids: list[str], **extra) -> dict:
    """THE heartbeat payload — one stamping point, for all four call sites.

    `services.heartbeat` assigns code_sha/code_committed_at unconditionally, so any
    call site that omits them RESETS the fields. This runner heartbeats from four
    places (pairing, the idle REST loop, the WS beat, the per-turn lease renewer),
    and the laptop already paid for the version of this bug where four of six sites
    silently cleared `code_branch` (see provenance.py). Building the body in one
    function is what makes that unrepresentable rather than merely fixed.

    `code_branch` is deliberately absent: /opt/canopy-runner is not a checkout, and
    reporting a branch would be inventing one. Writing the busy marker here too
    means it is refreshed by whatever heartbeat is live — including the lease
    renewer, which is the only one beating while a long turn runs.
    """
    info = build_info()
    _mark_in_flight(len(active_turn_ids))
    # A turn whose finish is still waiting to be delivered keeps its lease: until
    # canopy-web hears the finish, the sweep would otherwise mark it LOST.
    waiting = [t for t in _pending_finish_ids() if t not in active_turn_ids]
    body = {
        "active_turn_ids": [*active_turn_ids, *waiting],
        "host": RUNNER_HOST,
        "code_sha": info["sha"],
        "code_committed_at": info["committed_at"],
        "health": health_report(),
        # Whether canopy may give this box a CALLER's turn (see `_confine`).
        "profiles": profiles_supported(),
        # The caller-envelope version this code reads (2 = `profile: "confined"`);
        # canopy-web gives caller turns only to a box that reports it.
        "envelope": ENVELOPE_VERSION,
        # This code keeps nothing of an `isolated` turn (a learning run's) for later turns
        # (`ISOLATED_TURN_ENV`); canopy-web hands such a turn only to a box that reports it.
        "isolated": ISOLATED_VERSION,
        # Whether this box delivers a follow-up into a running turn (`deliver_rider`).
        "midturn": midturn_version(),
        # A REST beat's reply is the slim one (`RunnerHeartbeatSlimOut`): this box
        # reads only `paused`, `paused_note`, `expected_canopy_version`,
        # `refresh_pending` and `cancel_turn_ids` off it (`_observe_beat`,
        # `honour_stops`, `maybe_self_refresh`). The socket's ack ignores it.
        "slim_reply": 1,
    }
    # This code reads its work through `GET /runners/{id}/sync` when `v` moves,
    # rather than polling each drain route; 0 once a server answered it has none.
    body["sync"] = 1 if sync_in_use() else 0
    # Omitted until the first inbox probe: absent is "unknown", [] is "none".
    readable = mailboxes_readable()
    if readable is not None:
        body["mailboxes_readable"] = readable
    unprepared = agents_unprepared()
    if unprepared is not None:
        body["agents_unprepared"] = unprepared
    # Omitted while any credential might work, so the server default (ready)
    # stands; a box whose every credential was just proven not to answer says so.
    ready, ready_note = _credential_readiness()
    mode_ok, mode_note = sensitive_data_readiness()
    if not mode_ok:
        ready, ready_note = False, mode_note
    body.update(sensitive_data_posture())
    if not ready:
        body["ready"] = False
        body["ready_note"] = ready_note[:200]   # Runner.ready_note is 200 chars
    return {**body, **extra}


# ── self-reported health ─────────────────────────────────────────────────────
# What this box can actually do, one named check each, sent on every heartbeat
# (Runner.health on the server). The reason it exists: a box can
# read online + ready + code-current while some of its features are off, with
# the only evidence in journald. A feature that turns itself off must say so
# where an operator looks — the runner page — without anyone opening a shell.
#
# Cheap checks (imports, the credential cascade) are recomputed on every beat;
# checks that start a process (versions) are cached for HEALTH_SLOW_SECONDS.

HEALTH_SLOW_SECONDS = int(os.environ.get("HEALTH_SLOW_SECONDS", "600"))
_HEALTH: dict[str, dict] = {}
_HEALTH_LOCK = threading.Lock()
_HEALTH_SLOW_AT = 0.0
#: When bootstrap_agent_fleet last FINISHED (epoch). Reported so the server can
#: discharge a refresh request by observation; 0 = not since this process started.
_BOOTSTRAPPED_AT = 0.0


def _set_check(name: str, status: str, detail: str = "") -> None:
    with _HEALTH_LOCK:
        _HEALTH[name] = {"name": name, "status": status, "detail": detail[:2000]}


def _package_checks() -> None:
    """Did each in-repo package this box depends on actually IMPORT? Asks the
    same lazy loaders the features use, so this cannot disagree with them."""
    _set_check("packages.transcripts", *(
        ("ok", "") if _transcript_core() is not None
        else ("fail", "canopy_transcript did not import: chat sessions on this box write no durable rows")))
    _set_check("packages.inbox", *(
        ("ok", "") if _inbox_core() is not None
        else ("fail", "canopy_runner did not import: this box reads no mail and the Gmail doorbell does nothing")))
    _executor().check_packages()
    _claude_cli_check()


def _credential_check() -> None:
    # A credential that left the cascade takes its probe with it: a dot for a
    # token nobody holds any more would be a report about nothing.
    staged = {c[0] for c in _CLAUDE_CREDS}
    with _PROBES_LOCK:
        for label in [lb for lb in _PROBES if lb not in staged]:
            del _PROBES[label]
    with _HEALTH_LOCK:
        for name in [k for k in _HEALTH
                     if k.startswith("claude.probe.") and k[len("claude.probe."):] not in staged]:
            del _HEALTH[name]
    # Only none is a problem. Any mix of logins, tokens and API keys, one or
    # several, is a working box — how many to hold is the operator's choice.
    n = len(_CLAUDE_CREDS)
    if n == 0:
        _set_check("claude.credentials", "fail",
                   "no Claude credential staged: this box cannot run a turn. Add a login, "
                   "token or API key on the runner's credentials.")
    else:
        _set_check("claude.credentials", "ok",
                   "1 credential" if n == 1 else f"{n} credentials, used in order")
    # The credentials page reads this check to show which account the box's own
    # login is. A box with no login is not missing anything, so it reports nothing.
    first = next((c[0] for c in _CLAUDE_CREDS if _is_login(c[0])), "")
    if first:
        who = box_login_account(key=_login_key_of(first))
        _set_check("claude.login", "ok",
                   f"signed in on this box as {who} — claude.ai connectors available" if who
                   else "signed in on this box — claude.ai connectors available")
    else:
        with _HEALTH_LOCK:
            _HEALTH.pop("claude.login", None)


#: Root-volume thresholds (percent used). a root volume can reach 100% (a plugin
#: cache holding every version it ever installed) and nothing says so
#: until turns start failing on writes. Overridable for a box with odd mounts.
DISK_WARN_PCT = float(os.environ.get("DISK_WARN_PCT", "80"))
DISK_FAIL_PCT = float(os.environ.get("DISK_FAIL_PCT", "90"))
DISK_PATH = os.environ.get("DISK_PATH", "/")


def _disk_check() -> None:
    """How full the root volume is. One statvfs, so cheap enough for every beat —
    and a disk filling up is exactly the thing that should not wait ten minutes."""
    try:
        du = shutil.disk_usage(DISK_PATH)
    except OSError as exc:
        _set_check("disk", "warn", f"could not read usage of {DISK_PATH}: {exc}")
        return
    pct = 100.0 * du.used / du.total if du.total else 0.0
    gib = 1024 ** 3
    detail = (f"{DISK_PATH} {pct:.0f}% used ({du.used / gib:.1f} of {du.total / gib:.1f} GiB, "
              f"{du.free / gib:.1f} GiB free)")
    where = _disk_largest() if pct >= DISK_WARN_PCT else ""
    if pct >= DISK_FAIL_PCT:
        _set_check("disk", "fail", detail + ": turns will start failing on writes. The runner "
                   "clears old scratch and caches on its own; if this stays, what "
                   "fills it is not scratch (see the `scratch` check) — grow the volume (VolumeSize)"
                   + where)
    elif pct >= DISK_WARN_PCT:
        _set_check("disk", "warn", detail + ": the runner clears old scratch and caches "
                   "every half hour while it is this full" + where)
    else:
        _set_check("disk", "ok", detail)


#: Where the space is, measured by root's update tick (update_runner.sh
#: record_disk_usage) while the volume is at warn: a runner cannot read the
#: other homes, and its sweep reaches only its own files — so a warning whose space
#: sits elsewhere (e.g. 35 GB in the home of a user from before several runners)
#: says where. Older than two ticks and it is not quoted.
DISK_USAGE_FILE = pathlib.Path(os.environ.get("DISK_USAGE_FILE", str(RUNNER_HOME / "disk-usage.json")))
DISK_USAGE_MAX_AGE_SECONDS = 2 * 3600


def _disk_largest() -> str:
    """"; largest: /home/ubuntu 35.0 GiB, /tmp 12.1 GiB, …" from root's record, or ""."""
    try:
        doc = json.loads(DISK_USAGE_FILE.read_text())
        if time.time() - float(doc.get("at") or 0) > DISK_USAGE_MAX_AGE_SECONDS:
            return ""
        rows = [(str(p), int(n)) for p, n in doc.get("largest") or []][:6]
        missed = [str(p) for p in doc.get("missed") or []][:4]
    except (OSError, ValueError, TypeError):
        return ""
    return (("; largest: " + ", ".join(f"{p} {n / 1024 ** 3:.1f} GiB" for p, n in rows) if rows else "")
            + ("; took too long to measure: " + ", ".join(missed) if missed else ""))


def _disk_pct() -> float:
    try:
        du = shutil.disk_usage(DISK_PATH)
    except OSError:
        return 0.0
    return 100.0 * du.used / du.total if du.total else 0.0


# ── disk hygiene: the scratch turns leave behind ────────────────────────────────
# A full root volume crashes turns (a CLI cannot write its session file under
# /tmp). Bootstrap's cache prune is not the answer: agents' own scratch clones in
# /tmp (weeks old) and chat-session worktrees under WORK_DIR/sessions are what
# fill it, and nothing else removes either. So the
# runner sweeps them itself, when idle (maybe_sweep_disk) — and keeps, and names,
# anything holding git work that exists nowhere else.
#
# Agents also leave checkouts and scratch inside WORK_DIR itself — WORK_DIR/<name>,
# WORK_DIR/scratch/<name>, WORK_DIR/repos/<repo>/<key> — and each carries its own
# installed dependencies (node_modules, .venv: about 1 GB a copy). On one box those
# held 53 GB of a 145 GB volume, 27 GB of it dependency dirs, none of it ever
# swept. So those entries are candidates too, under the session rule; and a
# dependency dir in a checkout idle for DEPS_MAX_AGE is removed even when the
# checkout itself is kept, since an install rebuilds it.

#: Where turns' ad-hoc scratch lands: agents write `/tmp/<name>` and `mktemp -d`.
SCRATCH_ROOT = os.environ.get("SCRATCH_ROOT", tempfile.gettempdir())
#: Untouched this long (newest mtime anywhere inside) and it is abandoned.
SCRATCH_MAX_AGE_SECONDS = float(os.environ.get("SCRATCH_MAX_AGE_HOURS", "72")) * 3600
#: A chat's worktree is re-made on its next turn, so this only bounds how long an
#: idle conversation keeps a checkout; its transcript (the conversation) is kept.
SESSION_DIR_MAX_AGE_SECONDS = float(os.environ.get("SESSION_DIR_MAX_AGE_HOURS", "168")) * 3600
#: A checkout untouched (outside its dependency dirs) this long loses its
#: dependency dirs, even when the checkout is kept for its git work.
DEPS_MAX_AGE_SECONDS = float(os.environ.get("DEPS_MAX_AGE_HOURS", "48")) * 3600
#: A dependency dir, and the files beside it that show an install made it (so an
#: install remakes it). A `node_modules` with no package.json beside it is not ours
#: to judge, and is left.
_DEP_DIRS = {
    "node_modules": ("package.json",),
    ".venv": ("pyproject.toml", "uv.lock", "requirements.txt", "setup.py", "setup.cfg", "Pipfile"),
}
#: How deep a checkout is searched for dependency dirs (x/node_modules … x/a/b/c/node_modules).
_DEP_SEARCH_DEPTH = 4
#: WORK_DIR entries that are not themselves candidates: the runner's own layout
#: (sessions, repos, agents, attachments, retired-clones) and scratch/, whose
#: children are candidates one by one, as repos/<repo>/'s are.
_WORK_DIR_OWN = frozenset({"sessions", "repos", "agents", "attachments", "retired-clones", "scratch"})
#: Under pressure (disk at warn or worse) the idle ages above are not enough: a box
#: running many turns touches nearly every checkout within a week, so a fixed 7-day
#: rule clears nothing while the disk fills (cloud-ec2-live sat at 100% with 65 GB of
#: work dirs, almost none a week idle). So the sweep then steps its ages down these
#: rungs, oldest first, until the disk is back under warn. The rest of the rules hold
#: on every rung: git work that exists nowhere else, a dir a process stands in, a chat
#: whose transcript moved since the rung's cutoff are kept. The last rung is the floor.
SWEEP_PRESSURE_RUNGS_SECONDS = tuple(
    float(h) * 3600 for h in os.environ.get("SWEEP_PRESSURE_RUNG_HOURS", "72,24,12").split(","))
#: Beside running turns, below fail, nothing idle for less than this goes: the last rung
#: waits for an idle box or a disk at fail.
SWEEP_BUSY_FLOOR_SECONDS = float(os.environ.get("SWEEP_BUSY_FLOOR_HOURS", "24")) * 3600
SWEEP_INTERVAL_SECONDS = 6 * 3600
#: How soon after the last sweep a disk at warn sweeps again (and prunes caches).
SWEEP_PRESSURE_SECONDS = 1800
#: A sweep renames before it deletes; a crash in between leaves one of these.
_TOMBSTONE = ".canopy-reaped-"
#: Never scratch: hidden entries (.X11-unix, ...) and systemd's / snap's own.
_SCRATCH_SKIP_PREFIXES = (".", "systemd-private-", "snap-private-tmp")
#: Depth a scratch dir is searched for git repos (/tmp/x, /tmp/x/repo, /tmp/x/a/repo).
_GIT_SEARCH_DEPTH = 2

_SWEEP_STATE = {"at": 0.0, "thread": None}


#: Where the root turn broker keeps the folders it adopted (turn_broker.TURNS_ROOT); a link to each
#: stands in its place here.
TURN_USERS_ROOT = os.environ.get("CANOPY_TURNS_ROOT", "/var/lib/canopy-turns")


def _adopted_link(path: pathlib.Path) -> bool:
    """Is `path` the link the turn broker left where it adopted a folder of ours?"""
    try:
        return path.is_symlink() and os.path.normpath(os.readlink(path)).startswith(TURN_USERS_ROOT + os.sep)
    except OSError:
        return False


def _tree_of(path: pathlib.Path) -> pathlib.Path:
    """Where `path`'s files are: itself, or the adopted folder it links to. Any other link is
    returned as it is, and never followed by a sweep."""
    return pathlib.Path(os.readlink(path)) if _adopted_link(path) else path


def _swept_dir(path: pathlib.Path) -> bool:
    """A folder a sweep may consider: a real one, or one the turn broker adopted."""
    return path.is_dir() and (not path.is_symlink() or _adopted_link(path))


def _touched_since(path: pathlib.Path, cutoff: float, skip: frozenset[str] = frozenset()) -> bool:
    """Is the newest mtime anywhere under `path` at or after `cutoff`? A dir's own
    mtime moves only when an entry is added or removed, so the whole tree is
    asked; the walk stops at the first fresh entry. Directories named in `skip`
    are not entered (nor is their own mtime asked)."""
    path = _tree_of(path)
    try:
        if os.lstat(path).st_mtime >= cutoff:
            return True
    except OSError:
        return True  # cannot tell: treat as in use
    if not path.is_dir() or path.is_symlink():
        return False
    for root, dirs, files in os.walk(path, onerror=lambda e: None):
        if skip:
            dirs[:] = [d for d in dirs if d not in skip]
        for name in dirs + files:
            try:
                if os.lstat(os.path.join(root, name)).st_mtime >= cutoff:
                    return True
            except OSError:
                continue
    return False


def _git_repos_under(path: pathlib.Path, depth: int = _GIT_SEARCH_DEPTH) -> list[pathlib.Path]:
    """`path` and every git repo or worktree at most `depth` levels below it —
    including a clone nested inside another repo's tree (an agent's `hub/` inside
    its session worktree), which is judged on its own."""
    found: list[pathlib.Path] = []
    level = [path]
    for d in range(depth + 1):
        nxt = []
        for p in level:
            if (p / ".git").exists():
                found.append(p)
            if d < depth:
                try:
                    nxt.extend(c for c in p.iterdir() if c.is_dir() and not c.is_symlink()
                               and c.name != ".git" and c.name not in _DEP_DIRS)
                except OSError:
                    continue
        level = nxt
    return found


def _unsaved_git_work(path: pathlib.Path) -> str:
    """Why `path` holds git work that exists nowhere else, or "". Fails CLOSED: a
    repo git cannot read is unsaved. A worktree is judged by its own HEAD — it
    shares refs with its clone, whose other branches are not its work."""
    path = _tree_of(path)
    if not path.is_dir() or path.is_symlink():
        return ""
    repos = _git_repos_under(path)
    roots = {r.resolve() for r in repos}
    for repo in repos:
        status = _git_out("-C", str(repo), "status", "--porcelain")
        if status is None:
            return f"{repo}: git cannot read it"
        if _own_changes(repo, status, roots):
            return f"{repo}: uncommitted changes"
        tips = ["HEAD"]
        if not (repo / ".git").is_file():
            branches = _git_out("-C", str(repo), "for-each-ref", "--format=%(refname)", "refs/heads")
            if branches is None:
                return f"{repo}: git cannot read it"
            tips += branches.split()
        for tip in tips:
            sha = _git_out("-C", str(repo), "rev-list", "-n1", tip, "--not", "--remotes")
            if sha is None:
                return f"{repo}: git cannot read it"
            if sha.strip() and not _landed_upstream(repo, tip):
                subject = (_git_out("-C", str(repo), "log", "-1", "--format=%s", sha.strip()) or "").strip()
                return f"{repo}: commits on no remote ({subject[:120]})"
    return ""


def _own_changes(repo: pathlib.Path, status: str, roots: set[pathlib.Path]) -> bool:
    """Does `git status --porcelain` show changes of `repo`'s own? An untracked entry
    that is exactly another repo found under the swept dir (`?? hub/`) is that repo's
    business — judged on its own — not this one's uncommitted work. Anything else,
    including an untracked dir that merely CONTAINS a repo, counts."""
    me = repo.resolve()
    for line in status.splitlines():
        if not line.strip():
            continue
        if line.startswith("?? "):
            entry = line[3:].rstrip("/")
            with contextlib.suppress(OSError, ValueError):
                target = (repo / entry).resolve()
                if target != me and target in roots:
                    continue
        return True
    return False


_UPSTREAM_SCAN = 3000  # commits on the default branch searched for a squash of a tip


def _remote_default(repo: pathlib.Path) -> str | None:
    """The remote-tracking ref of origin's default branch, as this clone last fetched it."""
    head = (_git_out("-C", str(repo), "symbolic-ref", "-q", "refs/remotes/origin/HEAD") or "").strip()
    for ref in ([head] if head else []) + ["refs/remotes/origin/main", "refs/remotes/origin/master"]:
        if _git_out("-C", str(repo), "rev-parse", "-q", "--verify", ref):
            return ref
    return None


def _patch_ids(diff_text: str) -> set[str]:
    try:
        r = subprocess.run(["git", "patch-id", "--stable"], input=diff_text, capture_output=True,
                           text=True, timeout=60)
    except Exception:  # noqa: BLE001
        return set()
    return {line.split()[0] for line in r.stdout.splitlines() if line.strip()}


def _landed_upstream(repo: pathlib.Path, tip: str) -> bool:
    """True when the commits `tip` holds on no remote already reached origin's default
    branch as the same change: cherry-picked / rebase-merged (`git cherry` marks every
    one `-`), or squash-merged (the branch's whole diff has the patch-id of one commit
    there). A PR merged with "Squash and merge" leaves the session's local commit on no
    remote forever; counting that as unsaved keeps every such dir and fills the disk.
    Anything it cannot decide is NOT landed:
    a stale or missing origin ref, an unreadable repo, a diff that changed on the way."""
    default = _remote_default(repo)
    if not default:
        return False
    cherry = _git_out("-C", str(repo), "cherry", default, tip)
    if cherry is None:
        return False
    if cherry.strip() and not any(line.startswith("+") for line in cherry.splitlines()):
        return True
    base = (_git_out("-C", str(repo), "merge-base", default, tip) or "").strip()
    if not base:
        return False
    whole = _git_out("-C", str(repo), "diff", base, tip)
    if not whole or not whole.strip():
        return False
    mine = _patch_ids(whole)
    if len(mine) != 1:
        return False
    upstream = _git_out("-C", str(repo), "log", "-p", "--no-merges", f"--max-count={_UPSTREAM_SCAN}",
                        f"{base}..{default}", timeout=120)
    return bool(upstream) and bool(mine & _patch_ids(upstream))


def _entry_bytes(path: pathlib.Path) -> int:
    path = _tree_of(path)
    try:
        if path.is_symlink() or not path.is_dir():
            return os.lstat(path).st_size
    except OSError:
        return 0
    total = 0
    for root, _dirs, files in os.walk(path, onerror=lambda e: None):
        for f in files:
            with contextlib.suppress(OSError):
                total += os.lstat(os.path.join(root, f)).st_size
    return total


def _reap(path: pathlib.Path) -> bool:
    """Rename, then delete: a turn that looks for this path now finds it gone (and
    a session worktree is re-made) rather than half-deleted. For an adopted folder only
    the link goes: the turn broker removes the folder itself a day later, so its clock
    starts now."""
    if _adopted_link(path):
        _mark_used(path)
    tomb = path.with_name(f"{_TOMBSTONE}{path.name}-{int(time.time())}")
    try:
        os.rename(path, tomb)
    except OSError as exc:
        _log(f"disk sweep: could not move {path} aside ({exc}); left it")
        return False
    _remove_tree(tomb)
    return True


def _yield_to_turns() -> bool:
    """Must the sweep stop for a running turn? Yes, unless the disk is at warn: a box
    that always has a turn running would otherwise never be swept, and turns die on a
    full disk (cloud-ec2-live held 7 of 20 slots busy at 96% with no sweep at all; a fleet
    machine sat at 81% with 54 GB in its runners' homes, waiting for an idle moment). What
    it may then remove is no younger than `_busy_floor`, and nothing a turn has (`_in_use`).
    An agent's own user's sweep (`sweep_home_main`) stops for any process of that user's."""
    if _HOME_SWEEP["on"]:
        return _another_process_of_mine()
    return bool(_in_flight_ids()) and _disk_pct() < DISK_WARN_PCT


def _busy_floor() -> float:
    """The youngest idle age a sweep may act on now: SWEEP_BUSY_FLOOR beside running turns,
    until the disk is at fail; otherwise the rungs' own floor."""
    return SWEEP_BUSY_FLOOR_SECONDS if _in_flight_ids() and _disk_pct() < DISK_FAIL_PCT else 0.0


def _process_dirs() -> set[pathlib.Path] | None:
    """The working directory of every process this user runs; None if it cannot be read."""
    out: set[pathlib.Path] = set()
    try:
        pids = [d for d in pathlib.Path("/proc").iterdir() if d.name.isdigit()]
    except OSError:
        return None
    for pid in pids:
        with contextlib.suppress(OSError):           # gone, or another user's
            out.add(pathlib.Path(os.readlink(pid / "cwd")))
    return out or None


def _turn_dirs() -> set[pathlib.Path]:
    """The folder of every running turn, from its state file: a turn run as its agent's own
    user has processes whose folders this user cannot read (`_process_dirs`)."""
    out: set[pathlib.Path] = set()
    for turn_id in _in_flight_ids():
        cwd = (_read_json(TURN_STATE_ROOT / str(turn_id) / "turn.json") or {}).get("cwd")
        if cwd:
            with contextlib.suppress(OSError):
                out.add(pathlib.Path(str(cwd)).resolve())
    return out


def _in_use(path: pathlib.Path, cutoff: float) -> bool:
    """While a turn runs: is `path` a running turn's, does a process stand in it, or was it
    just handed to a turn (`_mark_used`)? True when that cannot be told. Always False with no turn running."""
    if _HOME_SWEEP["on"]:
        return _another_process_of_mine()
    if not _in_flight_ids():
        return False
    dirs = _process_dirs()
    if dirs is None:
        return True
    try:
        resolved = path.resolve()
        return (os.lstat(_tree_of(path)).st_mtime >= cutoff
                or any(d.is_relative_to(resolved) for d in dirs | _turn_dirs()))
    except OSError:
        return True


def _mark_used(path: pathlib.Path) -> None:
    """A turn is being given this directory: the sweep's clock starts again, so it is not
    removed in the moments before the turn's own process stands in it."""
    with contextlib.suppress(OSError):
        os.utime(path)


def _remove_tree(path: pathlib.Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path, ignore_errors=True)
    else:
        with contextlib.suppress(OSError):
            path.unlink()


#: On in `--sweep-home`: this process is an agent's own user, not the runner, and knows no turns.
_HOME_SWEEP = {"on": False}


def _another_process_of_mine(proc: pathlib.Path = pathlib.Path("/proc")) -> bool:
    """Does this user run anything but this process? True when that cannot be told."""
    me, uid = str(os.getpid()), os.getuid()
    try:
        pids = [p for p in os.listdir(proc) if p.isdigit()]
    except OSError:
        return True
    for pid in pids:
        with contextlib.suppress(OSError):
            if pid != me and os.stat(proc / pid).st_uid == uid:
                return True
    return me not in pids


def sweep_home_main() -> int:
    """`cloud_runner.py --sweep-home`: the scratch sweep over an agent's own home, run as that
    agent's user in a sandbox like its turns' (`turn_broker.sweep_home_argv`), between its turns.
    The same rules as the runner's sweep over WORK_DIR, so git work that exists nowhere else
    stays. Its chats' folders are the runner's to sweep, not looked at here. Prints one JSON line."""
    _HOME_SWEEP["on"] = True
    out = sweep_scratch()
    print(json.dumps({"freed": out["freed"], "kept": [k["reason"][:200] for k in out["kept"]][:20]}))
    return 0


def _protected_paths() -> set[pathlib.Path]:
    """What a scratch sweep must never remove, even when it sits in SCRATCH_ROOT:
    the runner's own work dir and clones (and anything containing them)."""
    out = set()
    for p in (WORK_DIR, AGENT_ROOT, RUNNER_SRC_DIR, str(pathlib.Path.home())):
        with contextlib.suppress(OSError, ValueError):
            out.add(pathlib.Path(p).resolve())
    return out


def _scratch_candidates(now: float) -> list[tuple[pathlib.Path, float]]:
    """(path, max age) for everything a sweep may consider."""
    out: list[tuple[pathlib.Path, float]] = []
    root = pathlib.Path(SCRATCH_ROOT)
    protected = _protected_paths()
    uid = os.getuid()
    with contextlib.suppress(OSError):
        for entry in sorted(root.iterdir()):
            if entry.name.startswith(_SCRATCH_SKIP_PREFIXES):
                continue
            try:
                st = os.lstat(entry)
                resolved = entry.resolve()
            except OSError:
                continue
            if st.st_uid != uid or not (entry.is_dir() or entry.is_file()):
                continue  # another user's, or a socket / fifo
            if any(resolved == p or p.is_relative_to(resolved) for p in protected):
                continue
            out.append((entry, SCRATCH_MAX_AGE_SECONDS))
    sessions = pathlib.Path(WORK_DIR) / "sessions"
    with contextlib.suppress(OSError):
        for entry in sorted(sessions.iterdir()) if not _HOME_SWEEP["on"] else []:
            if _swept_dir(entry) and not entry.name.startswith("."):
                out.append((entry, SESSION_DIR_MAX_AGE_SECONDS))
    for entry in _work_dir_entries(protected):
        out.append((entry, SESSION_DIR_MAX_AGE_SECONDS))
    for parent in _subagent_worktree_parents():
        with contextlib.suppress(OSError):
            for entry in sorted(parent.iterdir()):
                if entry.is_dir() and not entry.is_symlink() and not entry.name.startswith("."):
                    out.append((entry, SESSION_DIR_MAX_AGE_SECONDS))
    return out


def _subagent_worktree_parents() -> list[pathlib.Path]:
    """Where Claude Code puts a subagent's `isolation: "worktree"` checkout:
    <repo>/.claude/worktrees/agent-<id>, <repo> being the shared clone a session
    worktree came from (WORK_DIR/repos/.clones/<repo>.git) or an agent's clone
    (AGENT_ROOT/<slug>). It removes one only if the subagent changed nothing, and
    each carries its own install (0.4-0.9 GB) — on cloud-ec2-1, 35 of them held
    11 GB under .clones, which no sweep looked inside."""
    clones: list[pathlib.Path] = []
    with contextlib.suppress(OSError):
        clones += [c for c in (_repos_root() / ".clones").iterdir()
                   if c.is_dir() and c.name.endswith(".git")]
    with contextlib.suppress(OSError):
        clones += [c for c in pathlib.Path(AGENT_ROOT).iterdir() if _swept_dir(c)]
    return [c / ".claude" / "worktrees" for c in clones if (c / ".claude" / "worktrees").is_dir()]


def _work_dir_parents() -> list[pathlib.Path]:
    """The dirs whose children are WORK_DIR candidates: WORK_DIR itself (less its
    own layout), WORK_DIR/scratch, and each WORK_DIR/repos/<repo> (never .clones)."""
    work = pathlib.Path(WORK_DIR)
    parents = [work, work / "scratch"]
    with contextlib.suppress(OSError):
        parents += [d for d in sorted((work / "repos").iterdir())
                    if d.is_dir() and not d.is_symlink() and not d.name.startswith(".")]
    return parents


def _work_dir_entries(protected: set[pathlib.Path]) -> list[pathlib.Path]:
    """Checkouts and scratch agents leave inside WORK_DIR, outside sessions/."""
    work = pathlib.Path(WORK_DIR)
    out: list[pathlib.Path] = []
    for parent in _work_dir_parents():
        try:
            entries = sorted(parent.iterdir())
        except OSError:
            continue
        # A repos/<repo> (or scratch/) that is itself a git checkout — someone cloned
        # straight into it — holds the keyed worktrees beside its own tracked files.
        # Its src/, pyproject.toml, ... are not abandoned checkouts: judged one by one
        # they hold no repo, so each was reaped and the checkout gutted (seen on
        # cloud-ec2-1: repos/canopy, repos/ada-mail, repos/canopy-docs). Only a child
        # that is a repo of its own is a candidate there.
        checkout = parent != work and (parent / ".git").exists()
        for entry in entries:
            if entry.name.startswith(".") or entry.is_symlink():
                continue
            if parent == work and entry.name in _WORK_DIR_OWN:
                continue
            if not (entry.is_dir() or entry.is_file()):
                continue
            if checkout and not (entry / ".git").exists():
                continue  # the checkout's own file or dir, not a checkout of its own
            try:
                resolved = entry.resolve()
            except OSError:
                continue
            if any(resolved == p or p.is_relative_to(resolved) for p in protected):
                continue
            out.append(entry)
    return out


def _dependency_dirs(path: pathlib.Path, depth: int = _DEP_SEARCH_DEPTH) -> list[pathlib.Path]:
    """Every dependency dir at most `depth` levels under `path` with an install's
    manifest beside it. Not searched: .git, and inside a dependency dir."""
    found: list[pathlib.Path] = []
    level = [path]
    for _ in range(depth + 1):
        nxt = []
        for p in level:
            try:
                children = [c for c in p.iterdir() if c.is_dir() and not c.is_symlink()]
            except OSError:
                continue
            for c in children:
                if c.name in _DEP_DIRS:
                    if any((p / m).exists() for m in _DEP_DIRS[c.name]):
                        found.append(c)
                elif c.name != ".git":
                    nxt.append(c)
        level = nxt
    return found


def _dep_dir_fresh(dep: pathlib.Path, cutoff: float) -> bool:
    """Was this dependency dir (or anything directly in it) changed since `cutoff`?
    An install or a run that writes its cache moves these; a full walk of a
    node_modules is not worth it."""
    try:
        if os.lstat(dep).st_mtime >= cutoff:
            return True
        with os.scandir(dep) as it:
            return any(e.stat(follow_symlinks=False).st_mtime >= cutoff for e in it)
    except OSError:
        return True  # cannot tell: treat as in use


def _remove_dependency_dirs(path: pathlib.Path, now: float,
                            max_age: float | None = None) -> tuple[int, list[str]]:
    """Remove the dependency dirs of a checkout idle for `max_age` (DEPS_MAX_AGE by
    default). The parent's mtime is put back after: removing an entry moves it, and a
    moved mtime would restart the checkout's own idle clock."""
    cutoff = now - (DEPS_MAX_AGE_SECONDS if max_age is None else max_age)
    if not _swept_dir(path) or _session_transcript_fresh(path, cutoff):
        return 0, []
    path = _tree_of(path)
    # .git is skipped: this sweep's own `git status` has just refreshed the index.
    skip = frozenset(_DEP_DIRS) | {"__pycache__", ".git"}
    touched: dict[pathlib.Path, bool] = {}
    freed, removed = 0, []
    for dep in _dependency_dirs(path):
        if _yield_to_turns():
            break
        # Idle is asked of the checkout the dir belongs to, not all of `path`: a
        # scratch dir holding six checkouts kept every one's .venv (1.2 GB each)
        # while any one of them was in use.
        owner = _dep_owner(dep, path)
        if owner not in touched:
            touched[owner] = _touched_since(owner, cutoff, skip=skip)
        if touched[owner]:
            continue
        if _dep_dir_fresh(dep, cutoff):
            continue
        parent = dep.parent
        try:
            st = os.lstat(parent)
        except OSError:
            continue
        size = _entry_bytes(dep)
        if _in_use(owner, cutoff) or _in_use(path, cutoff):
            continue
        if _reap(dep):
            with contextlib.suppress(OSError):
                os.utime(parent, ns=(st.st_atime_ns, st.st_mtime_ns))
            freed += size
            removed.append(str(dep))
            _log(f"disk sweep: removed dependency dir {dep} ({size / 2**20:.0f} MB)")
    return freed, removed


def _dep_owner(dep: pathlib.Path, root: pathlib.Path) -> pathlib.Path:
    """The nearest repo at or above `dep`'s dir, within `root`; else `root` itself."""
    p = dep.parent
    while p != root and root in p.parents:
        if (p / ".git").exists():
            return p
        p = p.parent
    return root


def _session_transcript_fresh(path: pathlib.Path, cutoff: float) -> bool:
    """A chat's worktree can sit unchanged while the conversation goes on; its
    transcript, keyed by this path, moves every turn."""
    tdir = CLAUDE_PROJECTS_HOME / _encode_project_dir(path)
    try:
        return any(f.stat().st_mtime >= cutoff for f in tdir.iterdir())
    except OSError:
        return False


def _pressure_ages(max_age: float) -> list[float]:
    """The ages one candidate is judged by, in order: its own, then each pressure rung
    shorter than it."""
    return [max_age] + sorted((r for r in SWEEP_PRESSURE_RUNGS_SECONDS if r < max_age), reverse=True)


def _under_pressure() -> bool:
    return _disk_pct() >= DISK_WARN_PCT


def sweep_scratch(*, now: float | None = None) -> dict:
    """One pass: remove abandoned scratch and idle chat worktrees; keep — and report
    in the `scratch` check — any holding git work that exists nowhere else. Stops
    the moment a turn is running, unless the disk is at warn (`_yield_to_turns`).
    While the disk is at warn or worse it goes on down the pressure rungs
    (`SWEEP_PRESSURE_RUNGS_SECONDS`) until it is not. Never raises."""
    now = time.time() if now is None else now
    freed, removed, kept = 0, [], []
    deps_freed, deps_removed = 0, []
    sessions = pathlib.Path(WORK_DIR) / "sessions"
    try:
        for root in (pathlib.Path(SCRATCH_ROOT), sessions, *_work_dir_parents(),
                     *_subagent_worktree_parents()):
            with contextlib.suppress(OSError):
                for tomb in root.glob(f"{_TOMBSTONE}*"):
                    _remove_tree(tomb)
        pending = [(path, _pressure_ages(max_age)) for path, max_age in _scratch_candidates(now)]
        kept_paths: set[pathlib.Path] = set()
        stopped = False
        rungs = max((len(ages) for _, ages in pending), default=0)
        for rung in range(rungs):
            if stopped or (rung and not _under_pressure()):
                break
            survivors: list[tuple[pathlib.Path, list[float]]] = []
            relieved = False
            # One rung across every candidate before the next, so a dir idle 3 days
            # goes before one idle 13 hours.
            for path, ages in pending:
                if stopped or relieved or rung >= len(ages):
                    survivors.append((path, ages))
                    continue
                if _yield_to_turns():
                    _log("disk sweep: a turn started; stopping here")
                    stopped = True
                    survivors.append((path, ages))
                    continue
                if rung and not _under_pressure():
                    relieved = True
                    survivors.append((path, ages))
                    continue
                if ages[rung] < _busy_floor():
                    survivors.append((path, ages))
                    continue
                cutoff = now - ages[rung]
                if _touched_since(path, cutoff):
                    survivors.append((path, ages))
                    continue
                if path.parent == sessions and _session_transcript_fresh(path, cutoff):
                    survivors.append((path, ages))
                    continue
                why = _unsaved_git_work(path)
                if why:
                    kept.append({"path": str(path), "reason": why})
                    kept_paths.add(path)
                    continue
                size = _entry_bytes(path)
                if _in_use(path, cutoff):                # asked last, right before it goes
                    survivors.append((path, ages))
                    continue
                if _reap(path):
                    freed += size
                    removed.append(str(path))
                    where = f" under pressure, idle {ages[rung] / 3600:.0f}h" if rung else ""
                    _log(f"disk sweep: removed {path} ({size / 2**20:.0f} MB){where}")
            pending = survivors
        # What stays loses its installed dependencies once idle long enough — sooner
        # under pressure: an install remakes them.
        if not stopped:
            deps_age = min([DEPS_MAX_AGE_SECONDS, *SWEEP_PRESSURE_RUNGS_SECONDS]) \
                if _under_pressure() else DEPS_MAX_AGE_SECONDS
            for path in [p for p, _ in pending] + sorted(kept_paths):
                if _yield_to_turns():
                    _log("disk sweep: a turn started; stopping here")
                    break
                f, r = _remove_dependency_dirs(path, now, max(deps_age, _busy_floor()))
                deps_freed += f
                deps_removed += r
        if removed or deps_removed:
            # A worktree's admin entry in its clone outlives the dir.
            clones: list[pathlib.Path] = []
            with contextlib.suppress(OSError):
                clones += [c for c in pathlib.Path(AGENT_ROOT).iterdir() if (c / ".git").is_dir()]
            with contextlib.suppress(OSError):
                clones += [c for c in (_repos_root() / ".clones").iterdir()
                           if c.is_dir() and c.name.endswith(".git")]
            for clone in clones:
                _git_quiet("-C", str(clone), "worktree", "prune")
    except Exception as exc:  # noqa: BLE001 — a sweep must never cost the beat
        _log(f"disk sweep: failed ({exc}); continuing")
    total = freed + deps_freed
    of_deps = f" ({deps_freed / 2**20:.0f} MB of it dependency dirs)" if deps_freed else ""
    if kept:
        _set_check("scratch", "warn",
                   f"kept {len(kept)} old dir(s) holding git work that exists nowhere else — "
                   "push or discard it: " + "; ".join(k["reason"] for k in kept)
                   + f". Last sweep freed {total / 2**20:.0f} MB{of_deps}")
    else:
        _set_check("scratch", "ok", f"last sweep freed {total / 2**20:.0f} MB{of_deps}")
    return {"freed": total, "removed": removed, "kept": kept,
            "deps_freed": deps_freed, "deps_removed": deps_removed}


def _prune_caches(*, idle: bool = True) -> None:
    """bootstrap's step 4b (prune_caches.py), run from the runner's clone. `idle`
    (no turn running) lets it clear the uv cache outright; without it, it prunes
    only what nothing references, as bootstrap does beside running turns."""
    script = pathlib.Path(RUNNER_SRC_DIR) / "runner" / "ec2" / "prune_caches.py"
    if not script.is_file():
        _log(f"disk sweep: no {script}; caches left as they are")
        return
    try:
        # --idle: called only between turns, so the uv cache may be cleared outright.
        subprocess.run([sys.executable, str(script), *(["--idle"] if idle else [])],
                       capture_output=True, timeout=1800)
    except Exception as exc:  # noqa: BLE001
        _log(f"disk sweep: cache prune failed ({exc})")


def _start_hygiene(target) -> None:
    t = threading.Thread(target=target, name="disk-sweep", daemon=True)
    _SWEEP_STATE["thread"] = t
    t.start()


def maybe_sweep_disk(*, now: float | None = None) -> bool:
    """Start a disk sweep if one is due AND no turn is running (or the disk is at warn,
    when it runs beside them: `_yield_to_turns`): every
    SWEEP_INTERVAL_SECONDS, or SWEEP_PRESSURE_SECONDS after the last when the disk
    is at warn — and then the caches are pruned too. Called from the claiming
    thread after a heartbeat; the sweep itself runs on its own thread, re-checks
    for a running turn before each removal, and stops if one started. Beside turns
    the caches lose only what nothing references: a running one may be using them. True when a sweep was
    started. `DISK_SWEEP=0` turns it off."""
    if os.environ.get("DISK_SWEEP", "1") == "0":
        return False
    now = time.time() if now is None else now
    running = _SWEEP_STATE["thread"]
    if (running is not None and running.is_alive()) or _yield_to_turns() or bootstrap_running():
        return False
    full = _disk_pct() >= DISK_WARN_PCT
    last = _SWEEP_STATE["at"]
    if last and now - last < (SWEEP_PRESSURE_SECONDS if full else SWEEP_INTERVAL_SECONDS):
        return False
    _SWEEP_STATE["at"] = now

    def _pass() -> None:
        sweep_scratch()
        # A box that always has a turn running never reached the caches; it prunes
        # them anyway, the way bootstrap does beside running turns.
        if _disk_pct() >= DISK_WARN_PCT:
            _prune_caches(idle=not _in_flight_ids())

    _start_hygiene(_pass)
    return True


def _version_of(cmd: list[str]) -> str:
    try:
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=20)
    except Exception:  # noqa: BLE001
        return ""
    if out.returncode != 0:
        return ""
    # `claude --version` says "2.1.266 (Claude Code)", `canopy --version` says
    # "canopy 0.2.509": the version is the one dotted number in either.
    m = re.search(r"\d+\.\d+\.\d+", out.stdout or "")
    return m.group(0) if m else ""


def _marketplace_canopy_version() -> str:
    """The canopy plugin version the marketplace clone holds — what the CLI
    should match. Read from the plugin's own manifest, like bootstrap does."""
    root = pathlib.Path.home() / ".claude" / "plugins" / "marketplaces" / "canopy"
    for rel in ("plugins/canopy/.claude-plugin/plugin.json", ".claude-plugin/plugin.json"):
        try:
            v = json.loads((root / rel).read_text()).get("version")
        except Exception:  # noqa: BLE001
            continue
        if v:
            return str(v)
    return ""


#: The canopy CLI version the last slow check read ("" = it did not run), and the
#: canopy RELEASE canopy-web says this box should run (`expected_canopy_version`
#: on the heartbeat reply; "" = unknown). The clone on the box is not enough to
#: judge by: a box whose clone is as stale as its CLI reads self-consistent.
_CANOPY_CLI: dict = {"v": None}
#: The installed canopy plugin's version (`installed_plugins.json`, read by the plugins
#: check; "" = not read), reported beside the CLI's as `canopy_plugin_version`.
_CANOPY_PLUGIN: dict = {"v": ""}
_CANOPY_RELEASE: dict = {"v": ""}


def _version_tuple(v: str) -> tuple:
    try:
        return tuple(int(x) for x in v.split(".")) if v else ()
    except ValueError:
        return ()


def _canopy_cli_check() -> None:
    cli = _CANOPY_CLI["v"]
    if cli is None:
        return
    want = _marketplace_canopy_version()
    release = _CANOPY_RELEASE["v"]
    if not cli:
        _set_check("canopy.cli", "fail", "the canopy CLI did not run")
    elif release and () < _version_tuple(cli) < _version_tuple(release):
        _set_check("canopy.cli", "warn", f"canopy CLI {cli}, but canopy's release is {release}: "
                   "this runner refreshes when idle")
    elif want and cli != want:
        _set_check("canopy.cli", "warn", f"canopy CLI {cli}, but the plugin is {want}: refresh this runner")
    else:
        _set_check("canopy.cli", "ok", f"canopy {cli}")


#: Seconds a plugin may lag the clone it is installed from, counted from when the clone last
#: moved, before the `plugins` check goes amber. A claim pulls the clone and installs it at once
#: (`_refresh_agent_plugin`), so any lag past this means that install failed.
PLUGIN_REFRESH_GRACE_SECONDS = int(os.environ.get("PLUGIN_REFRESH_GRACE_SECONDS", "600"))
#: Seconds a claim waits for that install: canopy's updater waits up to two minutes for another
#: update of the same plugin, then copies the agent's files (about a second for ACE).
PLUGIN_REFRESH_TIMEOUT = int(os.environ.get("PLUGIN_REFRESH_TIMEOUT", "240"))


def _canopy_fleet_updater() -> pathlib.Path | None:
    """The installed canopy plugin's fleet updater, or None when it has no `--refresh`: an
    older one ignores the flag and runs a whole-fleet update, which would hold the claim."""
    root = _canopy_plugin_root()
    script = root / "hooks" / "fleet_session_start_update.py" if root else None
    try:
        return script if script and "def refresh_plugin(" in script.read_text() else None
    except OSError:
        return None


def _refresh_agent_plugin(slug: str, clone: pathlib.Path) -> None:
    """Install the agent's just-pulled clone as its plugin, before its turn starts.

    Turns load the plugin cache, never the clone, and canopy's session-start updater runs in
    the background, so without this a turn runs the version installed before it began. canopy's
    updater does the copy (`--refresh`): one `git rev-parse` when nothing changed, the agent's
    own files when something did (its node_modules is linked, not copied). A failure is logged
    and the turn runs what is installed; the `plugins` check turns amber."""
    updater = _canopy_fleet_updater()
    if updater is None:
        return
    try:
        r = subprocess.run(["python3", str(updater), "--refresh", slug, "--clone", str(clone)],
                           capture_output=True, text=True, timeout=PLUGIN_REFRESH_TIMEOUT)
    except (OSError, subprocess.SubprocessError) as exc:
        _log(f"warn: could not install {slug}'s pulled clone as its plugin ({exc}); "
             "the turn runs the version already installed")
        return
    said = " ".join((r.stdout or r.stderr or f"exit {r.returncode}").split())[-300:]
    if r.returncode != 0:
        _log(f"warn: could not install {slug}'s pulled clone as its plugin ({said}); "
             "the turn runs the version already installed")
    elif "up-to-date" not in said:
        _log(f"plugin: {said}")


def _clone_moved_at(loc: str) -> float:
    """When the clone's HEAD last moved (its reflog), else when it last fetched; 0 if neither."""
    for f in (pathlib.Path(loc) / ".git" / "logs" / "HEAD", pathlib.Path(loc) / ".git" / "FETCH_HEAD"):
        try:
            return f.stat().st_mtime
        except OSError:
            continue
    return 0.0


#: The longest the `plugins` check's list of what is installed may run (the check's detail is
#: cut at 2000 characters, and the list rides in front of any warning).
PLUGINS_SUMMARY_CHARS = 600


def _plugin_name(key: str) -> str:
    """`canopy@canopy` reads `canopy`: the marketplace half only matters when it differs."""
    name, _, market = key.partition("@")
    return name if not market or market == name else key


def _plugins_summary(versions: list[str], current: list[str], skipped: dict[str, list[str]],
                     installing: list[str]) -> str:
    """One line naming what is installed and how far each was compared, at most
    PLUGINS_SUMMARY_CHARS: "canopy 0.2.920 · bailey 0.3.41 (each current with its clone)"."""
    shown, more = [], 0
    for v in versions:
        if sum(len(x) + 3 for x in shown) + len(v) > PLUGINS_SUMMARY_CHARS // 2:
            more += 1
        else:
            shown.append(v)
    line = " · ".join(shown) + (f" · +{more} more" if more else "")
    notes = []
    if current:
        notes.append("the rest current with their clones" if (skipped or installing)
                     else "each current with its clone")
    if installing:
        notes.append(f"{', '.join(installing)} installing what {'its' if len(installing) == 1 else 'their'} "
                     "clone just pulled")
    for why, names in skipped.items():
        notes.append(f"{', '.join(names)} not compared: {why}")
    if notes:
        line += f" ({'; '.join(notes)})"
    return line if len(line) <= PLUGINS_SUMMARY_CHARS else line[:PLUGINS_SUMMARY_CHARS - 1] + "…"


def _plugins_check(now: float | None = None, home: pathlib.Path | None = None) -> None:
    """The `plugins` health check: names what is installed (version, and whether it was compared
    with its clone), and goes amber when an installed plugin still lags the clone it is installed
    from PLUGIN_REFRESH_GRACE_SECONDS after that clone last moved, or when the installed canopy
    plugin is older than canopy's release (`_CANOPY_RELEASE`, as `_canopy_cli_check` judges the CLI).

    Turns load the plugin CACHE (installed_plugins.json's installPath), never the clone. A claim
    pulls the agent's clone and installs it (`_refresh_agent_plugin`), and `canopy agent
    prepare` does the same for the plugins an agent requires, so a lag that outlives the grace
    is a failed install, whose reason canopy's updater writes to ~/.claude/canopy/fleet-update.log.
    A plugin whose installed sha is not in its clone's history (a marketplace that points at
    another repo, or one installed ahead of it) is not judged, nor one with no sha or no clone:
    there is nothing honest to compare. The detail says which, so none vanishes from it. A clone
    is only as fresh as its last pull, which is why canopy itself is also held to its release."""
    now = time.time() if now is None else now
    plugins = (pathlib.Path.home() if home is None else home) / ".claude" / "plugins"
    try:
        installed = json.loads((plugins / "installed_plugins.json").read_text()).get("plugins") or {}
        markets = json.loads((plugins / "known_marketplaces.json").read_text())
    except (OSError, ValueError, AttributeError):
        return

    def git(loc: str, *args: str) -> subprocess.CompletedProcess | None:
        try:
            return subprocess.run(["git", "-C", loc, *args], capture_output=True, text=True,
                                  timeout=20)
        except (OSError, subprocess.SubprocessError):
            return None

    behind, versions, current, installing = [], [], [], []
    skipped: dict[str, list[str]] = {}
    canopy_version = ""
    for key, entries in sorted(installed.items(), key=lambda kv: (kv[0] != "canopy@canopy", kv[0])):
        entry = entries[0] if isinstance(entries, list) and entries else {}
        if not isinstance(entry, dict):
            entry = {}
        name, version = _plugin_name(key), str(entry.get("version") or "?")
        versions.append(f"{name} {version}")
        if key == "canopy@canopy":
            canopy_version = str(entry.get("version") or "")
            _CANOPY_PLUGIN["v"] = canopy_version
        sha = str(entry.get("gitCommitSha") or "")
        loc = str((markets.get(key.rpartition("@")[2]) or {}).get("installLocation") or "")
        if not sha:
            skipped.setdefault("no installed sha", []).append(name)
            continue
        if not loc or not (pathlib.Path(loc) / ".git").exists():
            skipped.setdefault("no clone", []).append(name)
            continue
        if _is_stored_clone(pathlib.Path(loc)):
            # A stored agent's clone is reset to the live revision, and one materialized
            # from an archive holds a single orphan commit, so ancestry says nothing:
            # behind means "not HEAD".
            head = git(loc, "rev-parse", "HEAD")
            if head is None or head.returncode != 0:
                skipped.setdefault("its clone did not read", []).append(name)
                continue
            if head.stdout.strip() == sha:
                current.append(name)
                continue
            waited = now - _clone_moved_at(loc)
            if waited > PLUGIN_REFRESH_GRACE_SECONDS:
                behind.append(f"{key} {version} is not the revision synced to "
                              f"{loc}, which moved {_ago(waited)} ago")
            else:
                installing.append(name)
            continue
        anc = git(loc, "merge-base", "--is-ancestor", sha, "HEAD")
        if anc is None or anc.returncode != 0:
            # unknown here, or installed ahead of the clone
            skipped.setdefault("its sha is not in its clone's history", []).append(name)
            continue
        missing = git(loc, "rev-list", "--count", f"{sha}..HEAD")
        n = int(missing.stdout.strip() or 0) if missing and missing.returncode == 0 \
            and missing.stdout.strip().isdigit() else 0
        if not n:
            current.append(name)
            continue
        waited = now - _clone_moved_at(loc)
        if waited > PLUGIN_REFRESH_GRACE_SECONDS:
            behind.append(f"{key} {version} is {n} commit{'s' if n != 1 else ''} "
                          f"behind {loc}, which moved {_ago(waited)} ago")
        else:
            installing.append(name)
    summary = _plugins_summary(versions, current, skipped, installing)
    warnings = []
    release = _CANOPY_RELEASE["v"]
    if release and () < _version_tuple(canopy_version) < _version_tuple(release):
        warnings.append(f"canopy plugin {canopy_version}, but canopy's release is {release}: "
                        "this runner refreshes when idle")
    if behind:
        warnings.append("turns load the installed plugin, not the clone, so they run old skills and "
                        "rails — " + "; ".join(behind) + ". Why the install failed is in "
                        "~/.claude/canopy/fleet-update.log and this runner's log")
    if warnings:
        _set_check("plugins", "warn", ". ".join(warnings) + f". Installed: {summary}")
    else:
        _set_check("plugins", "ok", summary)


def _ago(seconds: float) -> str:
    if seconds >= 2 * 86400:
        return f"{int(seconds // 86400)} days"
    if seconds >= 7200:
        return f"{int(seconds // 3600)} hours"
    return f"{max(1, int(seconds // 60))} minutes"


#: Where root's self check (turn_broker.py --self-check-due) leaves what it found, per runner.
TURN_SELF_CHECK_DIR = pathlib.Path(os.environ.get("CANOPY_TURN_SELF_CHECK_DIR", "/opt/canopy-runner/turn-self-check"))


def _box_feature_checks() -> None:
    """What the box's root found for this runner, as checks canopy-web shows: the shared
    toolchain's last build (`shared_env`) and the turn users' self check (`turn_users`). Only
    when this runner has them on; root writes both files world-readable, holding no secret.
    A runner on the shared toolchain is told so by `CANOPY_SHARED_TOOLS` (`runner_env`), never
    by `RUNNER_SHARED_ENV`, which is the box's word and stays in root's env."""
    if shared_env_on(os.environ) or os.environ.get("CANOPY_SHARED_TOOLS", "").strip():
        st = _read_json(SHARED_ENV_PREFIX / "status.json")
        if not st:
            _set_check("shared_env", "warn", "no build of the shared toolchain yet")
        else:
            detail = f"current {st.get('current') or 'none'}; browsers {', '.join(st.get('browsers') or []) or 'none'}"
            if st.get("errors"):
                detail += "; " + "; ".join(str(e) for e in st["errors"])[:400]
            _set_check("shared_env", "ok" if st.get("ok") else ("warn" if st.get("current") else "fail"), detail)
    if TURN_USERS:
        rep = _read_json(TURN_SELF_CHECK_DIR / f"{RUNNER_INSTANCE or 'default'}.json")
        if not rep:
            _set_check("turn_users", "warn", "no self check of turn users on this box yet")
        else:
            failed = rep.get("failed") or []
            detail = (f"{rep.get('passed', 0)} passed, {len(failed)} failed"
                      + (": " + "; ".join(str(f) for f in failed)[:600] if failed else "")
                      + f" (checked {_ago(time.time() - float(rep.get('at') or 0))} ago)")
            tally = _turn_user_tally()
            detail += f". Turns {tally}" if tally else ""
            detail += _home_sweeps_note()
            fell_back = _turn_user_fallback_note()
            _set_check("turn_users", "fail" if not rep.get("ok") else "warn" if fell_back else "ok",
                       detail + (f". {fell_back}" if fell_back else ""))


def _slow_checks() -> None:
    _box_feature_checks()
    _plugins_check()
    claude = _version_of([CLAUDE_BIN, "--version"])
    _set_check("claude.version", *(("ok", f"Claude Code {claude}") if claude
                                   else ("fail", f"`{CLAUDE_BIN} --version` did not run")))
    _CANOPY_CLI["v"] = _version_of(["canopy", "--version"])
    _canopy_cli_check()


def health_report() -> dict:
    """The `health` block for a heartbeat. Never raises: health is decoration on
    a liveness call, and a check that throws must not cost the beat."""
    global _HEALTH_SLOW_AT
    try:
        _credential_check()
        _disk_check()
        _egress_check()
        _data_mode_check()
        _claim_check()
        _update_check()
        _box_check()
        _clones_check()
        if _BOOTSTRAPPED_AT:
            # Before bootstrap the packages are not exposed yet; reporting them
            # as failed would be a false alarm on every start.
            _package_checks()
        now = time.time()
        if now - _HEALTH_SLOW_AT >= HEALTH_SLOW_SECONDS:
            _HEALTH_SLOW_AT = now
            _slow_checks()
        # Every beat, not only on the slow cadence: the release can move between
        # two version reads, and comparing is free.
        _canopy_cli_check()
    except Exception as exc:  # noqa: BLE001
        _log(f"health: a check raised ({exc}); reporting what completed")
    with _HEALTH_LOCK:
        checks = list(_HEALTH.values())
    # `canopy_version`: what canopy-web compares with the release to ask this box
    # for a refresh (canopy_release.refresh_owed). "" = unknown.
    return {"checks": checks, "checked_at": time.time(), "bootstrapped_at": _BOOTSTRAPPED_AT,
            "canopy_version": _CANOPY_CLI["v"] or "",
            "canopy_plugin_version": _CANOPY_PLUGIN["v"] or "",
            "refresh_floor_until": _refresh_floor_until(),
            # Why this box is not asking for work for the moment ("" = it is); what a
            # queued turn's status says instead of "picking this up".
            "setting_up": setting_up()}


# ── self-refresh ─────────────────────────────────────────────────────────────
# A refresh is a restart: bootstrap runs once per service start (see
# bootstrap_agent_fleet), and it is what updates the canopy plugin + CLI, Claude
# Code and each agent's provisioning — so re-running it IS restarting. A box of
# ONE runner restarts its unit through the scoped sudoers rule the auto-updater
# uses. A runner sharing its machine (`RUNNER_INSTANCE`, `canopy-runner@<id>`)
# has no sudo and cannot write /opt/canopy-runner: it exits non-zero instead and
# its unit's `Restart=on-failure` starts it again. (The sudo path would fail to
# write its marker, leaving a requested refresh pending on an idle box with nothing
# on the runner page saying why.)
#
# Two triggers: an operator's request (Runner.refresh_pending, read off the
# heartbeat reply — durable, so a dropped socket costs a beat, not the request),
# and age, because without it a box's plugins only moved when its RUNNER code
# changed, which is how hal's cloud drill came to fail on a stale canopy CLI.
#
# A supervised daemon whose turns can all be adopted refreshes MID-TURN: it asks
# the supervisor for a handoff (SIGHUP), exactly as an update does, and the new
# daemon re-runs bootstrap and adopts every running turn. Waiting for an idle box
# means a busy one never refreshes: it would sit for days "waiting on busy"
# behind chats and turns parked on unanswered questions.
# Only a box with a pinned turn (one a handoff cannot carry) still waits for it.

REFRESH_MAX_AGE_SECONDS = int(os.environ.get("REFRESH_MAX_AGE_SECONDS", str(24 * 3600)))
#: Floor between self-restarts, persisted across them, so a bootstrap that
#: cannot complete can never become a restart loop.
REFRESH_MIN_INTERVAL_SECONDS = int(os.environ.get("REFRESH_MIN_INTERVAL_SECONDS", "1800"))


#: The exit status a runner sharing its machine leaves with to be restarted by
#: its unit (`Restart=on-failure`); EX_TEMPFAIL, so journald reads as intended.
REFRESH_EXIT_CODE = 75
#: Set when this process is stopping so its unit restarts it (see `_exit_for_refresh`).
_EXIT_FOR_REFRESH = False


def _refresh_marker() -> pathlib.Path:
    # The runner's own state dir: RUNNER_HOME on a box of one runner, the
    # runner's home on a machine of several (where /opt/canopy-runner is root's).
    return pathlib.Path(IN_FLIGHT_FILE).parent / "last-self-refresh"


def _last_self_refresh() -> float:
    try:
        return float(_refresh_marker().read_text().strip() or 0)
    except Exception:  # noqa: BLE001
        return 0.0


def _refresh_floor_until() -> float:
    """The earliest this box will restart itself again (0: no floor on record),
    reported in health so a person sees why a requested refresh is waiting."""
    last = _last_self_refresh()
    return last + REFRESH_MIN_INTERVAL_SECONDS if last else 0.0


def _refresh_reason(pending: bool, now: float) -> str:
    if pending:
        # An operator's Refresh, or canopy-web seeing this box's canopy CLI behind
        # the release (`canopy.cli` says which).
        return "canopy-web asked for a refresh"
    if _BOOTSTRAPPED_AT and now - _BOOTSTRAPPED_AT >= REFRESH_MAX_AGE_SECONDS:
        return f"last bootstrap was {int((now - _BOOTSTRAPPED_AT) // 3600)}h ago"
    return ""


def maybe_self_refresh(pending: bool, *, now: float | None = None) -> bool:
    """Restart this service to re-run bootstrap, if asked or overdue AND idle.

    Called only from the thread that CLAIMS turns, right after a heartbeat, so
    "idle" cannot change between the check and the restart: nothing else here
    claims. Returns True when a restart was started."""
    now = time.time() if now is None else now
    reason = _refresh_reason(pending, now)
    if not reason or bootstrap_running():
        # Mid-pass, a refresh would only start the pass again; finishing is what
        # discharges the request.
        return False
    handoff = _refresh_can_hand_off()
    if _in_flight_ids() and not handoff:
        return False
    last = _last_self_refresh()
    if now - last < REFRESH_MIN_INTERVAL_SECONDS:
        return False
    try:
        _refresh_marker().parent.mkdir(parents=True, exist_ok=True)
        _refresh_marker().write_text(str(now))
    except Exception as exc:  # noqa: BLE001
        return _refresh_blocked(f"cannot write {_refresh_marker()} ({exc}); "
                                "not restarting without the loop guard")
    if handoff:
        _log(f"self-refresh: {reason}; handing off to a new daemon to re-run bootstrap "
             f"({len(_in_flight_ids())} turn(s) carried over)")
        try:
            os.kill(os.getppid(), signal.SIGHUP)
        except OSError as exc:
            return _refresh_blocked(f"could not signal the supervisor ({exc})")
        return True
    _log(f"self-refresh: {reason}; restarting to re-run bootstrap")
    if RUNNER_INSTANCE:
        # A bootstrap does not change the runner code, and this runner cannot run the updater
        # itself: ask root's to bring the machine onto the deployed code too (it does nothing
        # when it already is).
        try:
            _request_update()
        except Exception as exc:  # noqa: BLE001 — the refresh itself still happens
            _log(f"self-refresh: could not ask for a code update ({exc})")
        _exit_for_refresh()
        return True
    try:
        subprocess.run(["sudo", "-n", "systemctl", "restart", "canopy-runner.service"],
                       capture_output=True, timeout=30, check=True)
    except Exception as exc:  # noqa: BLE001
        return _refresh_blocked(f"restart failed ({exc})")
    return True


def _refresh_can_hand_off() -> bool:
    """Can a refresh carry every running turn to the next daemon (`supervise_main`'s
    handoff), so it need not wait for an idle box?"""
    if not (_supervised() and ADOPT_TURNS):
        return False
    try:
        return _adoptable_in_flight()[1] == 0
    except Exception:  # noqa: BLE001 — unknown: wait for idle, as before
        return False


def _refresh_blocked(why: str) -> bool:
    """A due refresh this box could not start: journald AND the `refresh` check,
    which canopy-web shows on a pending refresh — never only a log line."""
    _log(f"self-refresh: {why}")
    _set_check("refresh", "fail", f"could not restart to refresh: {why}")
    return False


def _exit_for_refresh() -> None:
    """Stop the claim loops; the process then exits REFRESH_EXIT_CODE and its
    unit starts it again. Only ever called from the claiming thread while idle."""
    global _stop, _EXIT_FOR_REFRESH
    _EXIT_FOR_REFRESH = True
    _stop = True


#: Addresses canopy has left (it lives at canopy.dimagi.com).
FORMER_BASES = frozenset({"https://labs.connect.dimagi.com/canopy"})


def _chunk_transcript_lines(
    lines: list[str], max_bytes: int = TRANSCRIPT_APPEND_MAX_BYTES
) -> list[list[str]]:
    """Split raw JSONL lines into batches whose UTF-8-encoded total stays at or
    under `max_bytes` — the server enforces a hard per-request byte cap, not a
    line count, so a single giant tool-result line would blow past a count-based
    batch.

    A single line that itself exceeds `max_bytes` can never fit even alone: the
    server 422s the WHOLE request when total_bytes > its cap
    (apps/harness/api.py), before `append_transcript`'s separate 100MB per-turn
    ceiling is ever consulted — that ceiling is a different mechanism and is not
    a backstop for this case. Shipping it "alone" would still fail, silently
    dropping the line with no record. Instead it is replaced with a synthetic
    `canopy_runner_line_dropped` marker line, so a cost/structure aggregator
    reading the transcript can at least SEE the gap instead of it vanishing."""
    batches: list[list[str]] = []
    current: list[str] = []
    current_bytes = 0
    for line in lines:
        n = len(line.encode("utf-8"))
        if n > max_bytes:
            if current:
                batches.append(current)
                current = []
                current_bytes = 0
            marker = json.dumps({
                "type": "canopy_runner_line_dropped",
                "reason": "line exceeds the per-request transcript byte cap",
                "bytes": n,
            })
            batches.append([marker])
            continue
        if current and current_bytes + n > max_bytes:
            batches.append(current)
            current = []
            current_bytes = 0
        current.append(line)
        current_bytes += n
    if current:
        batches.append(current)
    return batches


def _claude_cmd(prompt: str, resume_session_id: str | None = None) -> list[str]:
    """The `claude -p` argv for one invocation. Split out from `run_claude` so the
    `--resume` wiring is unit-testable without touching subprocess.

    A FRESH turn names its session id explicitly, and that is a safety property
    rather than tidiness. canopy's duplicate/sibling check (`live-turns.sh`)
    enumerates live sessions out of argv — `--session-id|--resume <uuid>` — which
    is the only handle a process has on which session it is. A bare `claude -p`
    matches neither, so the check would find NO sessions, could not even
    see itself, and exit 2 ("could not enumerate") on every single turn.

    That is the check behaving correctly — it must never render "I could not
    look" as "nobody is there" — but it would leave the fleet's protection against two
    turns working the same thread absent on a cloud runner. The
    fix belongs here, not in the check: make the box visible, rather than teach
    the check to guess.

    Not set when resuming: `--resume` already names the session, and passing
    both asks the CLI to be two sessions at once.
    """
    cmd = [
        CLAUDE_BIN, "-p", prompt,
        "--output-format", "stream-json", "--verbose",
    ]
    # Sensitive-data mode (see SENSITIVE_DATA_MODE): never bypass. dontAsk refuses an
    # unlisted tool rather than asking a person who is not there, and the settings
    # disable bypass anyway.
    cmd += ["--permission-mode", "dontAsk"] if SENSITIVE_DATA_MODE else ["--dangerously-skip-permissions"]
    # The model the turn starts on, when its agent names one (`_turn_model`).
    if model := getattr(_TURN_ENV, "model", None):
        cmd += ["--model", model]
    if resume_session_id:
        cmd += ["--resume", resume_session_id]
        session_id = resume_session_id
    else:
        session_id = str(uuid.uuid4())
        cmd += ["--session-id", session_id]
        # Every session a turn opens, not only the one it ends on: a credential
        # failover (`execute_prompt`) or a resume fallback (`run_claude`) starts
        # another, and a sensitive-data turn deletes each one's transcript
        # (`_sensitive_data_forget_turn`).
        opened = getattr(_TURN_ENV, "session_ids", None)
        if opened is not None:
            opened.append(session_id)
    rebuild = getattr(_TURN_ENV, "read_settings", None)
    if rebuild is not None:
        # A sensitive-data turn's reads reach its OWN sessions' tool output and no
        # other's: the settings are rewritten with this one added before it starts.
        # Raises ConfineError, and the session does not start.
        sessions = _TURN_ENV.read_sessions
        if session_id not in sessions:
            sessions.append(session_id)
        _TURN_ENV.settings = rebuild(sessions=list(sessions))
    # A confined turn's native permission layer (see `_native_settings`). Deny rules
    # hold under --dangerously-skip-permissions; the flag above stays because this
    # box has no human to answer a prompt.
    settings = getattr(_TURN_ENV, "settings", None)
    if settings:
        cmd += ["--settings", str(settings)]
    connection_mcp = getattr(_TURN_ENV, "connection_mcp", None)
    if connection_mcp and not SENSITIVE_DATA_MODE:
        # The provider MCP servers this turn's agent is given with its connections
        # (`_connection_mcp`), beside the plugins' own; their refused tools by name.
        cmd += ["--mcp-config", connection_mcp[0]]
        if connection_mcp[1]:
            cmd += ["--disallowedTools", ",".join(connection_mcp[1])]
    if SENSITIVE_DATA_MODE:
        # canopy-web's MCP and nothing else (`_sensitive_data_mcp_config`): no
        # plugin's, project's or user's server is loaded. With no config written,
        # the turn has no MCP server at all.
        mcp_config = getattr(_TURN_ENV, "mcp_config", None)
        if mcp_config:
            cmd += ["--mcp-config", str(mcp_config)]
        cmd += ["--strict-mcp-config"]
    return cmd


def _start_lease_renewal(runner_id: str, turn_id: str) -> threading.Event:
    """Renew this turn's claim lease for the duration of execution.

    Both `_claim_and_run_once` (WS) and `run_over_rest`'s turn body block inside
    `run_claude()` for the entire turn — no heartbeat happens while that call
    is running, and the idle heartbeats both loops send elsewhere carry
    `active_turn_ids: []`, which renews nothing (apps/harness/services.py::
    heartbeat only renews leases for ids in that list). Without this, any
    turn running longer than DEFAULT_LEASE_SECONDS (900s) gets swept LOST
    out from under a runner that is still actively working it.

    Runs on its own daemon thread and heartbeats over plain REST via `_api`,
    which opens a fresh HTTPS connection per call — deliberately, so this is
    safe to run concurrently with the WS loop's own socket use. The thread
    must NEVER touch `ws` (send/recv/close): the websocket-client `WebSocket`
    object is not safe to share across threads, and the caller's loop is
    already reading/writing it. Caller stops the thread (`.set()`) in a
    `finally` once the turn ends, whether it succeeded, failed, or raised.
    """
    stop = threading.Event()

    def _loop() -> None:
        failing = 0
        restaging = None
        while not stop.wait(LEASE_HEARTBEAT_SECONDS):
            status, reply = _api("POST", f"/runners/{runner_id}/heartbeat", _heartbeat_body([turn_id]))
            if status != 200:
                failing += 1
                # Every failure in the journal; the turn's ledger hears of the first of
                # a streak (it may not be reachable either) and of the recovery.
                _lifecycle(turn_id, "lease_renew_failed", post=failing == 1, http=status,
                           streak=failing, lease_heartbeat_s=LEASE_HEARTBEAT_SECONDS)
            elif failing:
                _lifecycle(turn_id, "lease_renewed", after_failures=failing)
                failing = 0
            # The reply names this turn if a person asked to stop it — the
            # durable copy of the `cancel` frame, heard even with no socket.
            honour_stops(reply)
            _restage_delegated_google()
            # Its own thread: a stage can take minutes, and this thread's beat is the
            # turn's lease and how it hears a stop.
            if restaging is None or not restaging.is_alive():
                restaging = threading.Thread(target=_restage_connections, args=(turn_id,), daemon=True,
                                             name=f"restage-{turn_id[:8]}")
                try:
                    restaging.start()
                except RuntimeError as exc:  # no thread to be had: the next beat tries again
                    _log(f"warn: could not start a re-stage for turn {turn_id}: {exc}")

    threading.Thread(target=_loop, daemon=True, name=f"lease-{turn_id[:8]}").start()
    return stop


def pair_or_load() -> str:
    _apply_job_cap()
    if RUNNER_INSTANCE and not STATE_FILE.exists():
        # A runner sharing its machine never pairs itself: root's canopy-pair pairs
        # every runner on the machine at once.
        if not _wait_for_runner_state():
            sys.exit(0)
    if STATE_FILE.exists():
        rid = json.loads(STATE_FILE.read_text()).get("runner_id")
        if rid:
            # Known before the first call, so that call can already sign in as
            # this box (`_bearer`) rather than needing a PAT.
            global _RUNNER_ID
            _RUNNER_ID = rid
            # Confirm it still exists (a heartbeat 404 means it was retired).
            # `projects` rides the heartbeat, not the PATCH below: the server
            # treats that key as REPORTED and 422s a hand-written
            # one. This box has no emdash to observe, so its configured list IS the
            # observation — but it still has to be reported, or a redeploy that
            # changes RUNNER_PROJECTS would never take effect. Safe to send [] here
            # where a laptop must not: this comes from env, so there is no read to
            # fail and no way to mistake "cannot tell" for "have none".
            status, _ = _api("POST", f"/runners/{rid}/heartbeat",
                             _heartbeat_body([], projects=list(RUNNER_CAPS.get("projects") or [])))
            if status == 200:
                _log(f"reusing runner {rid}")
                # Capabilities were historically fixed at pairing time; re-pairing
                # to pick up a changed env var (e.g. RUNNER_SESSIONS flipped on for
                # a box paired before this feature existed) would mint a NEW runner
                # id and orphan this one's RunnerBindings. PATCH in place instead
                # (apps/harness/api.py::update_runner_capabilities) so a redeploy
                # with a new env always reflects the CURRENT declared capabilities.
                #
                # MINUS `projects`, which the heartbeat above just reported: that
                # route 422s a hand-written `projects` now, and the failure would
                # take the agents/sessions sync down with it — they share one call.
                _api("PATCH", f"/runners/{rid}",
                     {"capabilities": {k: v for k, v in RUNNER_CAPS.items() if k != "projects"}})
                return rid
            if status == 404:
                # Retired: what this box kept for that runner's sensitive conversations
                # belongs to nobody now, whatever this box pairs as next.
                forget_all_kept_conversations("this runner was retired")
    if RUNNER_INSTANCE:
        _log(f"FATAL: runner {RUNNER_INSTANCE} is gone from canopy-web (retired?) — re-run "
             "canopy-pair (`sudo systemctl restart canopy-pair`) after a new invitation")
        sys.exit(1)
    if not TOKEN:
        # A new box holds no PAT: it pairs by the invitation up.sh made for its
        # instance role, once the operator approves it with a passkey.
        rid = pair_by_role()
        if not rid:
            _log("FATAL: could not pair by invitation (no EC2 instance role, or stopped).")
            sys.exit(1)
        return rid
    # An old stack (CANOPY_TOKEN set, no state yet) pairs with its PAT, as before.
    body = {"name": RUNNER_NAME, "kind": "cloud", "capabilities": RUNNER_CAPS, "host": RUNNER_HOST}
    if RUNNER_WORKSPACE:
        body["workspace"] = RUNNER_WORKSPACE
    status, payload = _api("POST", "/runners/", body)
    if status != 201 or not payload:
        _log(f"FATAL: could not pair runner (status={status}). Check CANOPY_BASE_URL/CANOPY_TOKEN.")
        sys.exit(1)
    rid = payload["id"]
    STATE_FILE.write_text(json.dumps({"runner_id": rid}))
    _log(f"paired new runner {rid} ({RUNNER_NAME}, caps={RUNNER_CAPS})")
    return rid


PAIR_BY_ROLE_PATH = "/api/harness/runners/pair-by-role"


def _post_unauthenticated(url: str, body: dict) -> tuple[int, dict | None]:
    """POST JSON with NO Authorization header: pair-by-role takes no token, and an
    empty `Bearer` would be read as a bad credential."""
    req = urllib.request.Request(url, data=json.dumps(body).encode(), method="POST")
    req.add_header("Content-Type", "application/json")
    req.add_header("X-Canopy-Client", "canopy-cloud-runner")
    req.add_header("User-Agent", f"canopy-cloud-runner host={socket.gethostname()}")
    try:
        with urllib.request.urlopen(req, timeout=60) as resp:
            raw = resp.read()
            return resp.status, (json.loads(raw) if raw else None)
    except urllib.error.HTTPError as exc:
        raw = exc.read()
        try:
            return exc.code, (json.loads(raw) if raw else None)
        except ValueError:
            return exc.code, None
    except (urllib.error.URLError, OSError) as exc:
        _log(f"pair-by-role: could not reach canopy-web ({exc})")
        return 0, None


def pair_by_role() -> str | None:
    """Pair this box by its EC2 instance role and the invitation `up.sh` made for
    it — no PAT. Asks until a person approves the
    invitation: 202 means waiting, 401 means no approved invitation matches this
    role and name (yet). 201 paired / 200 reattached (a replaced instance of an
    approved role) → the state file is written and the runner id returned. None
    when the box has no instance role to prove, or it is stopping."""
    url = BASE_URL + PAIR_BY_ROLE_PATH
    ecdh: dict | None = None
    role = ""
    while not _stop:
        creds = _aws_instance_credentials()
        if not creds:
            _log("pair-by-role: no EC2 instance role here — this box cannot pair without a token")
            return None
        if ecdh is None:
            ecdh = _ecdh_public_key()
        body = {"name": RUNNER_NAME, "kind": "cloud", "capabilities": RUNNER_CAPS, "host": RUNNER_HOST,
                "proof": aws_proof(url, creds=creds)}
        if ecdh:
            body["ecdh_public_jwk"] = ecdh["jwk"]
            body["ecdh_store"] = ecdh.get("kind", "")
        status, reply = _post_unauthenticated(url, body)
        rid = (reply or {}).get("runner_id") if isinstance(reply, dict) else None
        if status in (200, 201) and rid:
            # `paired_by`: this box holds no PAT by design, so `_bearer` never falls
            # back to one (docs/architecture/runners.md § Several runners on one machine).
            STATE_FILE.write_text(json.dumps({"runner_id": rid, "paired_by": "invitation"}))
            _PAIRED_BY["v"] = "invitation"
            how = "re-attached to" if status == 200 else "paired as new"
            _log(f"pair-by-role: {how} runner {rid} ({RUNNER_NAME}, caps={RUNNER_CAPS})")
            return rid
        if status == 202:
            _log(f"pair-by-role: waiting for the pairing invitation to be approved ({RUNNER_NAME})")
        elif status == 401:
            if not role:
                try:
                    role = _aws_role_arn(creds)
                except Exception:  # noqa: BLE001 — only for the log line
                    role = "this box's instance role"
            _log(f"pair-by-role: no approved pairing invitation for {role} / {RUNNER_NAME} — run up.sh "
                 f"(it creates one and prints its approve link); asking again in {POLL_SECONDS}s")
        else:
            _log(f"pair-by-role: HTTP {status}; asking again in {POLL_SECONDS}s")
        time.sleep(POLL_SECONDS)
    return None


# Session-identity markers Claude Code exports into its own child processes.
# They must NOT reach a `claude` this runner spawns.
#
# A `claude` spawned from inside a Claude Code session comes up in the
# PARENT'S permission mode (`auto`, self-approving) and
# announces "Transcript saving is off — inherited CLAUDE_CODE_CHILD_SESSION
# marker". Transcript saving being off is the serious half — the transcript is
# canopy's DURABLE RECORD, so a turn would run, finish, report success, and
# leave nothing to persist or reset from.
#
# Normally the runner is a service and has none of these. It inherits them the
# moment someone starts it from inside an agent session — exactly the debugging
# situation where you would least suspect the record.
#
# CLAUDE_CODE_OAUTH_TOKEN IS DELIBERATELY NOT HERE: it is how the box
# authenticates (see the module docstring). A blanket CLAUDE_CODE* strip is the
# obvious-looking version of this fix and it silently breaks every turn.
INHERITED_SESSION_MARKERS = (
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "CLAUDE_CODE_EXECPATH",
    "CLAUDE_CODE_SESSION_ID",
    "CLAUDE_CODE_CHILD_SESSION",
    "CLAUDE_PID",
    "CLAUDE_EFFORT",
)


def _cli_base_env() -> dict:
    """Where a canopy CLI this runner starts must call: this box's canopy-web. Each name
    is read by different CLI code, and with `CANOPY_WEB_API_URL` unset the CLI's default
    is production, so a box elsewhere would send production its runner token and proofs."""
    return {"CANOPY_BASE_URL": BASE_URL, "CANOPY_WEB_API_URL": BASE_URL}


def _child_safe_env() -> dict:
    """`os.environ` with the parent's Claude session identity removed.

    Credentials are preserved; only the markers that make a spawned agent behave
    as a CHILD of this process are dropped.

    Sessions share one Playwright browser folder, and a `playwright install` in any of
    them removes the browsers IT thinks unused, from under the others. Off here;
    `prune_caches.py` removes the ones nobody has used for two weeks.
    """
    env = os.environ.copy()
    for marker in INHERITED_SESSION_MARKERS:
        env.pop(marker, None)
    env.setdefault("PLAYWRIGHT_SKIP_BROWSER_GC", "1")
    return env


#: Per-turn environment the worker thread adds on top of `_agent_env` — today only
#: CANOPY_PROFILE for a confined turn (see `_confine`). Thread-local because every
#: turn runs on its own thread, so this cannot leak from one turn into another.
_TURN_ENV = threading.local()


#: When each agent's vault was last probed (`_probe_agent_vault`). The cache keeps a
#: turn from re-probing canopy-web on every claim; the short TTL keeps a vault grant
#: (or its loss) from going unseen for more than a few minutes.
_VAULT_PROBE_AT: dict[str, float] = {}
_VAULT_PROBE_TTL_SECONDS = float(os.environ.get("AGENT_VAULT_PROBE_TTL_SECONDS", "300"))


#: The vault value an agent's chrome-sales Salesforce credential (`.sf-creds.json`) comes
#: from: a workspace vault holding Eva's Salesforce login, attached to each agent that
#: uses it, so it arrives among the agent's resolved values under this name.
SALESFORCE_VALUE = "salesforce"

#: Credentials people delegated to each agent (their own account, given for the agent
#: to use): {slug: {name: plaintext}}. Opened by the canopy CLI with this box's own key
#: from its resolve (`delegated`), held in memory only, and put into a turn's env only
#: by `_github_turn_env` — never into an agent's rendered `.env`.
_AGENT_DELEGATED: dict[str, dict] = {}


def _delegated_chrome_sales_home(slug: str) -> pathlib.Path:
    """Where chrome-sales reads Salesforce creds in THIS agent's turns — the same
    path the canopy plugin uses on a laptop, so chrome-sales has one rule."""
    return pathlib.Path.home() / ".canopy" / "delegated" / slug / "chrome-sales"


def _salesforce_value(slug: str) -> str:
    """The agent's `salesforce` vault value (a vault attached to it holds it), or ""."""
    if secrets_off_disk():
        return str((_turn_values(slug) or {}).get(SALESFORCE_VALUE) or "")
    try:
        lines = (pathlib.Path.home() / f".{slug}" / ".env").read_text().splitlines()
    except OSError:
        return ""
    for line in lines:
        name, sep, value = line.partition("=")
        if sep and name.strip() == SALESFORCE_VALUE:
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
                value = value[1:-1]
            return value
    return ""


def _stage_salesforce(slug: str) -> pathlib.Path | None:
    """Write this agent's `.sf-creds.json` (0600) from its `salesforce` vault value, or
    REMOVE a stale one when it has none — a vault detached from the agent must stop on
    the box, not linger in a file. Returns the dir to point CHROME_SALES_HOME at."""
    home = _delegated_chrome_sales_home(slug)
    target = home / ".sf-creds.json"
    creds = _salesforce_value(slug)
    _note_salesforce(slug, creds)
    try:
        if not creds:
            target.unlink(missing_ok=True)
            return None
        home.mkdir(parents=True, exist_ok=True, mode=0o700)
        tmp = target.with_suffix(".tmp")
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(creds)
        os.replace(tmp, target)
        _open_staged(slug)
        return home
    except OSError as exc:
        _log(f"warn: could not stage {slug}'s Salesforce credential ({exc})")
        return None


def _note_salesforce(slug: str, creds: str) -> None:
    """The `salesforce.<slug>` check: whether a Salesforce login was staged for this
    agent's turns and whether chrome-sales can use it as it stands. Key NAMES only.

    chrome-sales answers "Not authenticated" both when no file is staged and when the file
    has no `accessToken` / `instanceUrl` (it refreshes only after a 401, never a token
    that is missing), so the alert alone cannot tell the two apart. An agent with no
    `salesforce` value and no gap that mentions it gets no check: it does not use one."""
    name = f"salesforce.{slug}"
    if not creds:
        gaps = _TURN_VALUE_GAPS.get(slug, "")
        if gaps and ("salesforce" in gaps.lower()):
            _set_check(name, "warn", f"no Salesforce login staged: its vault value did not arrive — {gaps}")
        else:
            with _HEALTH_LOCK:
                _HEALTH.pop(name, None)
        return
    try:
        data = json.loads(creds)
    except ValueError:
        _set_check(name, "warn", "staged, but the `salesforce` value is not JSON: chrome-sales will "
                                 "answer 'Not authenticated'")
        return
    keys = sorted(data) if isinstance(data, dict) else []
    if not keys:
        _set_check(name, "warn", "staged, but the `salesforce` value is not a JSON object")
        return
    missing = [k for k in ("accessToken", "instanceUrl") if not data.get(k)]
    if not missing:
        _set_check(name, "ok", f"staged (keys: {', '.join(keys)})")
        return
    can_refresh = bool(data.get("refreshToken") and data.get("clientId"))
    _set_check(name, "warn", f"staged, but it has no {' or '.join(missing)} (keys: {', '.join(keys)}), so "
               "chrome-sales answers 'Not authenticated'"
               + (" before it ever tries its refresh token" if can_refresh else ""))
    _log(f"warn: {slug}: staged Salesforce login lacks {', '.join(missing)} (keys: {', '.join(keys)})")


#: A delegated Google account's vault entry name (canopy-web `google_mint.DELEGATED_PREFIX`):
#: a person's OWN Google account, lent to the agent (`/agents/<slug>/connect/google`).
DELEGATED_GOOGLE_PREFIX = "google-delegated-"
#: A staged access token with less life left than this is minted again — before a turn,
#: and on the lease heartbeat while one runs, so a turn never reads one about to lapse.
DELEGATED_GOOGLE_MIN_LIFE = 900


def _delegated_google_home(slug: str) -> pathlib.Path:
    """Where a turn of `slug` finds the access tokens of the Google accounts people
    delegated to it — the path `canopy cred google-token --delegated` reads."""
    return pathlib.Path.home() / ".canopy" / "delegated" / slug / "google"


def _delegated_google_accounts(slug: str) -> list[str]:
    return sorted(n[len(DELEGATED_GOOGLE_PREFIX):] for n in _AGENT_DELEGATED.get(slug, {})
                  if n.startswith(DELEGATED_GOOGLE_PREFIX))


def _stage_delegated_google(slug: str, *, now: float | None = None) -> list[str]:
    """Stage a short-lived ACCESS token for each Google account a person delegated to
    `slug` that this box opened (`_AGENT_DELEGATED`), and REMOVE the file of one no
    longer delegated. The refresh token stays in this process and the canopy CLI's: the
    CLI (`cred google-token --runner --delegated`, this box's own token and device proof)
    refreshes it at Google and writes only the access token (0600). Returns the accounts."""
    # Only what this box already opened (its resolve, `_turn_values`): staging never
    # makes a resolve of its own.
    now = time.time() if now is None else now
    accounts = _delegated_google_accounts(slug)
    home = _delegated_google_home(slug)
    try:
        for f in home.glob("*.json") if home.is_dir() else []:
            if f.stem not in accounts:
                f.unlink(missing_ok=True)
    except OSError as exc:
        _log(f"warn: {slug}: could not clear withdrawn Google accounts ({exc})")
    for account in accounts:
        target = home / f"{account}.json"
        try:
            if float(json.loads(target.read_text()).get("expires_at") or 0) - now > DELEGATED_GOOGLE_MIN_LIFE:
                continue
        except (OSError, ValueError, AttributeError):
            pass
        env = _child_safe_env()
        env.update(CANOPY_TOKEN=_bearer(min_life=300), **_cli_base_env(), AGENT_ROOT=AGENT_ROOT)
        try:
            res = subprocess.run([_canopy_cli(), "cred", "google-token", "--runner", "--agent", slug,
                                  "--delegated", account], env=env, capture_output=True, text=True,
                                 timeout=120)
            if res.returncode != 0:
                raise _cli_failure(res)
        except Exception as exc:  # noqa: BLE001 — the turn runs; it is told by the CLI's refusal
            _log(f"warn: {slug}: could not stage the Google account {account} delegated to it ({exc})")
    _open_staged(slug)
    return accounts


def _restage_delegated_google() -> None:
    """The lease heartbeat's half: keep every staged delegated Google token fresh while a
    turn runs (an access token lives an hour; a turn may run longer)."""
    for slug in [s for s, names in list(_AGENT_DELEGATED.items())
                 if any(n.startswith(DELEGATED_GOOGLE_PREFIX) for n in names)]:
        try:
            _stage_delegated_google(slug)
        except Exception as exc:  # noqa: BLE001 — never cost the lease its heartbeat
            _log(f"warn: {slug}: re-staging delegated Google tokens failed ({exc})")


# ── Connections: the agent's provider tokens (Salesforce, …), staged per TURN ──
#
# canopy-web stores each connection (the agent's own, or one lent to it) sealed, and can
# read none of it: the refresh token opens only on a machine it is sealed to. At turn
# start the runner asks canopy-web which providers the turn's agent can use
# (`GET …/turns/{tid}/connections` — for most agents none, and nothing else runs), and for
# each one the canopy CLI (`cred connection-token <provider> --runner`, this box's bearer +
# device proof + the turn id) opens the sealed token HERE, refreshes it under a lease when
# it has to, and writes a short-lived ACCESS token 0600 to
# ~/.canopy/connections/<slug>/<provider>.json. Each file is re-staged on the lease
# heartbeat near expiry and removed when the turn ends. The runner never sees a token and
# there is no server fallback: a stage that cannot succeed leaves the turn without one.
#
# Log lines use the connections vocabulary: `warn: connections.stage_failed agent=
# provider= turn= reason="…"` when a token could not be staged (the turn still runs;
# `provider=*` when the listing itself failed, or the CLI is too old to open a sealed
# connection), and one `connections.waiting agent= provider= turn=` when no copy has
# reached this box yet. An agent with no connection is silent, and so is a canopy-web too
# old to have the listing route (404).
#: Seconds a staged token must still live; also given to the CLI (`--min-life`), so it
#: refreshes rather than reuse an access token that lapses before the next re-stage.
CONNECTION_TOKEN_MIN_LIFE = 900
#: CLI exit code for "nothing to stage for this box": not connected, or being revoked. One line per turn.
CONNECTION_NOT_CONNECTED_EXIT = 3
#: CLI exit code for "no copy has reached this box yet": a keeper seals one to it within
#: minutes, so the turn keeps its hold and the heartbeat tries again.
CONNECTION_WAITING_EXIT = 4
#: How long one stage may run. Holding a just-rotated refresh token, the CLI retries its
#: write-back for up to 90 s, on top of its per-call timeouts; a kill there loses the
#: token, and the person has to reconnect, so this is generous on purpose.
CONNECTION_STAGE_TIMEOUT_SECONDS = 300
#: The CLI that opens sealed connections (`cred connection-token --runner` through the
#: material route). An older one knows only a route canopy-web no longer has.
CONNECTIONS_ZK_MIN_CLI = (0, 2, 838)
#: A provider key canopy-web may name; anything else never becomes a path or an argv.
_PROVIDER_KEY = re.compile(r"[a-z][a-z0-9_-]{0,39}")
#: (turn_id, provider) staged from a person's short-lived access, not a sealed connection. It
#: cannot be renewed, so no heartbeat re-stages it through the CLI. Under _CONN_LOCK.
_CONN_TEMPORARY: set = set()
#: Turns holding staged files: {turn_id: (slug, runner_id, providers)}.
_CONN_HOLDS: dict = {}
_CONN_LOCK = threading.Lock()
#: (turn_id, provider) that has said it is waiting, so it says so once. Under _CONN_LOCK.
_CONN_WAITING: set = set()
#: (turn, provider) already logged as listed for this box's turn yet not for this box.
_CONN_NOT_FOR_BOX: set = set()
#: CLI stages running now: {(slug, provider): how many}. A heartbeat does not start one
#: over a file already being staged. Its own lock: nothing here touches a hold or a file.
_CONN_STAGING: dict = {}
_CONN_STAGING_LOCK = threading.Lock()


def _connection_token_path(slug: str, provider: str) -> pathlib.Path:
    return pathlib.Path.home() / ".canopy" / "connections" / slug / f"{provider}.json"


def _held_elsewhere(slug: str, provider: str, turn_id: str) -> bool:
    """Whether another turn holds `slug`'s `provider` file. Call with _CONN_LOCK held."""
    return any(s == slug and provider in ps for t, (s, _, ps) in _CONN_HOLDS.items() if t != turn_id)


def _release(turn_id: str, provider: str) -> None:
    """Drop one provider from this turn's hold (the turn's entry goes with its last).
    Call with _CONN_LOCK held."""
    held = _CONN_HOLDS.get(turn_id)
    if held is None:
        return
    rest = held[2] - {provider}
    if rest:
        _CONN_HOLDS[turn_id] = (held[0], held[1], rest)
    else:
        _CONN_HOLDS.pop(turn_id, None)


def _unlink_quietly(path: pathlib.Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass


def _stage_failed_line(slug: str, provider: str, turn_id: str, reason: str) -> None:
    _log(f"warn: connections.stage_failed agent={slug} provider={provider or '*'} turn={turn_id} "
         f"reason={json.dumps(' '.join(str(reason).split())[-300:], ensure_ascii=False)}")


def _cli_too_old_for_connections() -> bool:
    """Known to be older than `CONNECTIONS_ZK_MIN_CLI`. A CLI that cannot say is run, and
    its own failure is the line, rather than a guess costing the turn its token."""
    v = _canopy_cli_version()
    return v is not None and v < CONNECTIONS_ZK_MIN_CLI


def _stage_connections(runner_id: str, turn_id: str, slug: str) -> frozenset:
    """Turn start: stage a token for each provider the turn's agent can use. One
    canopy-web call for an agent with none; a failure to list is a warn line and the
    turn runs without. A 404 is a canopy-web without the listing route: silent. A CLI
    too old for connections is one warn line and is not run.
    Returns the providers being staged (none when the listing failed or the CLI is too
    old). Runs before the turn's CLI starts, so a slow stage delays the turn's start, by
    up to CONNECTION_STAGE_TIMEOUT_SECONDS per provider."""
    if not slug:
        return frozenset()
    try:
        # Quiet: the stage_failed line below is the one line for a failure, and a
        # 404 (a canopy-web without this route) writes nothing at all.
        status, body = _api("GET", f"/runners/{runner_id}/turns/{turn_id}/connections", quiet=True)
    except Exception as exc:  # noqa: BLE001 — never cost the turn its start
        status, body = -1, None
        _stage_failed_line(slug, "", turn_id, f"listing failed: {exc}")
    if status == 200 and isinstance(body, dict):
        listed = []
        for provider in body.get("providers") or []:
            if isinstance(provider, str) and _PROVIDER_KEY.fullmatch(provider):
                listed.append(provider)
            else:
                _stage_failed_line(slug, "", turn_id, "unusable provider key")
        if [p for p in listed if p not in (body.get("temporary") or [])] and _cli_too_old_for_connections():
            _stage_failed_line(slug, "", turn_id, "canopy CLI too old for connections")
            return frozenset()
        temporary = [p for p in body.get("temporary") or [] if isinstance(p, str) and _PROVIDER_KEY.fullmatch(p)]
        for provider in listed:
            if provider not in temporary:
                _stage_connection_token(runner_id, turn_id, slug, provider)
        staged = {p for p in listed if p not in temporary}
        for provider in temporary:
            if _stage_temporary_token(runner_id, turn_id, slug, provider):
                staged.add(provider)
        return frozenset(staged)
    if status == 0:
        _stage_failed_line(slug, "", turn_id, "listing: canopy-web unreachable")
    elif status not in (-1, 404):
        _stage_failed_line(slug, "", turn_id, f"listing -> {status}")
    return frozenset()


def _stage_temporary_token(runner_id: str, turn_id: str, slug: str, provider: str) -> bool:
    """Stage the short-lived token of the person who started this turn, at the path and in the
    format the CLI's stage writes, so whatever reads a staged token reads this one the same way.
    Whether it staged. The turn holds the file like any other, so it goes when the turn ends. No
    token is ever logged, and a failure costs the turn its token, not its start."""
    target = _connection_token_path(slug, provider)
    with _CONN_LOCK:
        held = _CONN_HOLDS.get(turn_id)
        _CONN_HOLDS[turn_id] = (slug, runner_id, (held[2] if held else frozenset()) | {provider})
        _CONN_TEMPORARY.add((turn_id, provider))
    try:
        status, body = _api("GET", f"/runners/{runner_id}/turns/{turn_id}/connections/{provider}/temporary", quiet=True)
        if status != 200 or not isinstance(body, dict) or not body.get("access_token"):
            raise ValueError(f"temporary -> {status}")
        expires = datetime.datetime.fromisoformat(str(body["expires_at"]).replace("Z", "+00:00")).timestamp()
        target.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(target.parent, 0o700)
        _write_private_text(target, json.dumps({"access_token": body["access_token"], "instance_url": "",
                                                "expires_at": expires,
                                                "account_label": body.get("account_label") or "",
                                                # MCP servers never use a turn's temporary token
                                                # (`canopy cred connection-token --mcp-headers` refuses it).
                                                "temporary": True}))
        return True
    except Exception as exc:  # noqa: BLE001 — never cost the turn its start
        _stage_failed_line(slug, provider, turn_id, f"temporary: {type(exc).__name__}: {exc}"[:200])
        with _CONN_LOCK:
            _CONN_TEMPORARY.discard((turn_id, provider))
        _stage_failed(turn_id, provider, False)
        return False


def _stage_connection_token(runner_id: str, turn_id: str, slug: str, provider: str, *,
                            now: float | None = None, refresh: bool = False) -> None:
    """Stage `slug`'s `provider` access token for this turn.
    The turn registers as a holder BEFORE the CLI runs (so a sibling turn ending cannot
    delete the file out from under it) and drops out again when nothing was staged.
    `refresh` (the heartbeat) never ADDS a holder: it only refreshes for a turn still
    holding that file, and discards its work if the turn ended meanwhile. Only `refresh`
    may keep a file that is still fresh: a turn's FIRST stage always asks canopy-web, so
    the turn is checked (runner holds it, agent still connected) and its token issue
    recorded, never inherited from a file another turn left. For the same reason only
    `refresh` stands aside for a stage already running for this file, which may take
    minutes; two first stages settle it in the CLI (one takes the refresh lease, the
    other waits for its result). Exit 3 from the CLI clears a stale file and says so once
    per turn and provider, since canopy-web listed the provider and this box then got
    nothing; exit 4 keeps the hold, so the heartbeat retries (a held file that is missing
    always counts as needing a stage), and says so once; any other failure is a warn line
    and the turn still runs. No token is ever logged."""
    if not slug:
        return
    now = time.time() if now is None else now
    target = _connection_token_path(slug, provider)
    with _CONN_LOCK:
        held = _CONN_HOLDS.get(turn_id)
        if refresh and (held is None or provider not in held[2]):
            return
        _CONN_HOLDS[turn_id] = (slug, runner_id, (held[2] if held else frozenset()) | {provider})
    key = (slug, provider)
    with _CONN_STAGING_LOCK:
        if refresh and _CONN_STAGING.get(key):
            return
        _CONN_STAGING[key] = _CONN_STAGING.get(key, 0) + 1
    try:
        if refresh:
            try:
                if float(json.loads(target.read_text()).get("expires_at") or 0) - now > CONNECTION_TOKEN_MIN_LIFE:
                    return
            except (OSError, ValueError, AttributeError):
                pass
        env = _child_safe_env()
        # The CLI cannot renew this bearer, so it must outlive the whole stage: a 401 in
        # the middle of a write-back would lose a rotated token.
        env.update(CANOPY_TOKEN=_bearer(min_life=CONNECTION_STAGE_TIMEOUT_SECONDS + 60),
                   **_cli_base_env(), AGENT_ROOT=AGENT_ROOT)
        res = subprocess.run([_canopy_cli(), "cred", "connection-token", provider, "--runner", "--agent", slug,
                              "--runner-id", runner_id, "--turn", turn_id,
                              "--min-life", str(CONNECTION_TOKEN_MIN_LIFE)],
                             env=env, capture_output=True, text=True, timeout=CONNECTION_STAGE_TIMEOUT_SECONDS)
    except BaseException as exc:
        if isinstance(exc, Exception):
            _stage_failed_line(slug, provider, turn_id, str(exc))
            _stage_failed(turn_id, provider, refresh)
            return
        _drop_holds(turn_id)   # an interrupt: nothing may stay held
        raise
    finally:
        with _CONN_STAGING_LOCK:
            if _CONN_STAGING.get(key, 0) > 1:
                _CONN_STAGING[key] -= 1
            else:
                _CONN_STAGING.pop(key, None)
    if res.returncode == CONNECTION_NOT_CONNECTED_EXIT:
        # One lock section: a first stage lets go of its hold; a heartbeat keeps the
        # turn's (it is still running, just without a connection). Either way the
        # stale file goes unless ANOTHER turn of the agent holds it. Never a moment
        # where this turn's hold is dropped and re-added, which a sibling's unstage
        # could fall into.
        with _CONN_LOCK:
            first = (provider in _CONN_HOLDS.get(turn_id, ("", "", frozenset()))[2]
                     and (turn_id, provider) not in _CONN_NOT_FOR_BOX)
            if first:
                _CONN_NOT_FOR_BOX.add((turn_id, provider))
            if not refresh:
                _release(turn_id, provider)
            if not _held_elsewhere(slug, provider, turn_id):
                _unlink_quietly(target)
        if first:
            _log(f"connections.not_for_this_box agent={slug} provider={provider} turn={turn_id}")
        return
    if res.returncode == CONNECTION_WAITING_EXIT:
        with _CONN_LOCK:
            first = (provider in _CONN_HOLDS.get(turn_id, ("", "", frozenset()))[2]
                     and (turn_id, provider) not in _CONN_WAITING)
            if first:
                _CONN_WAITING.add((turn_id, provider))
            if not _held_elsewhere(slug, provider, turn_id):
                _unlink_quietly(target)
        if first:
            _log(f"connections.waiting agent={slug} provider={provider} turn={turn_id}")
        return
    if res.returncode != 0:
        _stage_failed_line(slug, provider, turn_id, (res.stderr or "").strip() or f"exit {res.returncode}")
        _stage_failed(turn_id, provider, refresh)
        return
    if refresh:
        with _CONN_LOCK:
            # The turn ended while the CLI ran: the file it wrote is nobody's.
            if provider not in _CONN_HOLDS.get(turn_id, ("", "", frozenset()))[2] \
                    and not _held_elsewhere(slug, provider, turn_id):
                _unlink_quietly(target)


def _stage_failed(turn_id: str, provider: str, refresh: bool) -> None:
    """A first stage that staged nothing lets go of its hold, and of the file unless
    another turn of the agent holds it (a sibling that ended while this stage ran saw
    this turn's hold and left the file to it); a heartbeat keeps both."""
    if not refresh:
        with _CONN_LOCK:
            held = _CONN_HOLDS.get(turn_id)
            _release(turn_id, provider)
            if held and not _held_elsewhere(held[0], provider, turn_id):
                _unlink_quietly(_connection_token_path(held[0], provider))


def _drop_holds(turn_id: str) -> None:
    """Release every hold of this turn, deleting (inside the lock) each file no other
    running turn of the same agent holds."""
    with _CONN_LOCK:
        _CONN_WAITING.difference_update({w for w in _CONN_WAITING if w[0] == turn_id})
        _CONN_NOT_FOR_BOX.difference_update({w for w in _CONN_NOT_FOR_BOX if w[0] == turn_id})
        _CONN_TEMPORARY.difference_update({w for w in _CONN_TEMPORARY if w[0] == turn_id})
        held = _CONN_HOLDS.pop(turn_id, None)
        if not held:
            return
        slug, _, staged = held
        for provider in staged:
            if not _held_elsewhere(slug, provider, turn_id):
                _unlink_quietly(_connection_token_path(slug, provider))


def _restage_connections(turn_id: str, *, now: float | None = None) -> None:
    """The lease heartbeat's half: refresh each of this turn's staged tokens near expiry."""
    with _CONN_LOCK:
        held = _CONN_HOLDS.get(turn_id)
    if not held:
        return
    slug, runner_id, staged = held
    for provider in sorted(staged):
        with _CONN_LOCK:
            if (turn_id, provider) in _CONN_TEMPORARY:
                continue  # it cannot be renewed: the tool says so when it runs out
        try:
            _stage_connection_token(runner_id, turn_id, slug, provider, now=now, refresh=True)
        except Exception as exc:  # noqa: BLE001 — never cost the lease its heartbeat
            _stage_failed_line(slug, provider, turn_id, f"re-stage: {exc}")
    _open_staged(slug)


# ── connections as MCP servers (docs/architecture/vault-connections.md) ──
#
# After staging, the turn's harness is told which provider MCP servers its agent is given:
# canopy-web generates the list from its one model, the CLI renders it into Claude Code's
# `--mcp-config` (each server's bearer read from the staged token by a headers helper), and
# `_claude_cmd` passes it with the tools to refuse. No server, nothing added.

#: The CLI that renders a turn's connection MCP servers (`cred mcp-config`).
MCP_CONFIG_MIN_CLI = (0, 2, 1009)
CONNECTION_MCP_TIMEOUT_SECONDS = 60
#: An MCP tool name the runner passes to `--disallowedTools`: `mcp__<server>__<tool>`.
_MCP_TOOL_NAME = re.compile(r"mcp__[a-z][a-z0-9_-]{0,63}__[A-Za-z][A-Za-z0-9_-]{0,127}")
#: A server name the CLI reports: `<provider>-<server>`.
_MCP_SERVER_NAME = re.compile(r"[a-z][a-z0-9_-]{0,63}")


def _connection_mcp(runner_id: str, turn_id: str, slug: str, staged) -> tuple[str, list[str]] | None:
    """(config path, tools to refuse) for this turn's connection MCP servers, from the CLI
    (`canopy cred mcp-config`), for the providers whose token file is on this box now; None
    for none, an old CLI, or any failure (one warn line, and the turn runs without them)."""
    present = sorted(p for p in staged or () if _PROVIDER_KEY.fullmatch(p)
                     and _connection_token_path(slug, p).exists())
    if not slug or not present:
        return None
    v = _canopy_cli_version()
    if v is not None and v < MCP_CONFIG_MIN_CLI:
        return None
    argv = [_canopy_cli(), "cred", "mcp-config", "--runner", "--agent", slug, "--runner-id", runner_id,
            "--turn", turn_id]
    for provider in present:
        argv += ["--staged", provider]
    try:
        env = _child_safe_env()
        env.update(CANOPY_TOKEN=_bearer(min_life=CONNECTION_MCP_TIMEOUT_SECONDS + 60), **_cli_base_env(),
                   AGENT_ROOT=AGENT_ROOT)
        res = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=CONNECTION_MCP_TIMEOUT_SECONDS)
        if res.returncode != 0:
            raise _cli_failure(res)
        body = json.loads((res.stdout or "").strip().splitlines()[-1])
    except Exception as exc:  # noqa: BLE001 — never cost the turn its start
        reason = " ".join(str(exc).split())[-300:]
        _log(f"warn: connections.mcp_failed agent={slug} turn={turn_id} "
             f"reason={json.dumps(reason, ensure_ascii=False)}")
        return None
    config = body.get("config") if isinstance(body, dict) else ""
    if not isinstance(config, str) or not config:
        return None
    disallowed = [t for t in body.get("disallowed") or [] if isinstance(t, str) and _MCP_TOOL_NAME.fullmatch(t)]
    servers = [n for n in body.get("servers") or [] if isinstance(n, str) and _MCP_SERVER_NAME.fullmatch(n)]
    _log(f"connections.mcp agent={slug} turn={turn_id} servers={','.join(servers)} refused={len(disallowed)}")
    return config, disallowed


def _with_connection_mcp(meta: dict | None, connection_mcp) -> dict | None:
    """`meta` (a session's `_meta`, or None) with the connection MCP servers of
    `connection_mcp` ((config path, tools to refuse), from `_connection_mcp`) added to
    `claudeCode.options`: their servers beside any already there, their refused tools
    beside any already refused. None when the config cannot be read (one warn line; the
    turn runs without them, as under `claude -p` when the CLI fails)."""
    path, refused = connection_mcp
    try:
        servers = json.loads(pathlib.Path(path).read_text()).get("mcpServers")
    except (OSError, ValueError, AttributeError) as exc:
        _log(f"warn: connections.mcp_unreadable config={path} reason={type(exc).__name__}")
        return None
    if not isinstance(servers, dict) or not servers:
        return None
    out = copy.deepcopy(meta) if meta else {}
    options = out.setdefault("claudeCode", {}).setdefault("options", {})
    options["mcpServers"] = {**(options.get("mcpServers") or {}), **servers}
    if refused:
        options["disallowedTools"] = sorted({*(options.get("disallowedTools") or ()), *refused})
    return out


def _drop_connection_mcp() -> None:
    """Turn end: the rendered config goes with the turn (it holds no token, only the helper's command)."""
    held = getattr(_TURN_ENV, "connection_mcp", None)
    _TURN_ENV.connection_mcp = None
    if held:
        _unlink_quietly(pathlib.Path(held[0]))


def _unstage_connections(turn_id: str) -> None:
    """Turn end: delete this turn's files unless another running turn of the same agent holds them."""
    _drop_holds(turn_id)


def _held_connections(turn_id: str) -> list[str]:
    """The providers this turn holds a staged file of: what its state file records
    (`connections`), so a new daemon that adopts the turn knows them. Names only."""
    with _CONN_LOCK:
        held = _CONN_HOLDS.get(turn_id)
    return sorted(held[2]) if held else []


def _reserve_adopted_connections(runner_id: str, turn_id: str, slug: str, providers) -> None:
    """Adoption, before the start clear: the adopted turn holds the files its state
    file names, so the clear spares them and no sibling's end deletes them. No call is
    made here; `_adopt_connections` (on the turn's worker) stages them as a turn's start."""
    keep = frozenset(p for p in providers or () if isinstance(p, str) and _PROVIDER_KEY.fullmatch(p))
    if not slug or not keep:
        return
    with _CONN_LOCK:
        held = _CONN_HOLDS.get(turn_id)
        _CONN_HOLDS[turn_id] = (slug, runner_id, (held[2] if held else frozenset()) | keep)


def _adopt_connections(runner_id: str, turn_id: str, slug: str) -> None:
    """An adopted turn's start: stage exactly as a new turn's (`_stage_connections`:
    the same listing, the same CLI, a first stage that always asks canopy-web), then
    let go of every file reserved at adoption that was not staged again: a provider
    canopy-web no longer lists, or one whose stage failed."""
    with _CONN_LOCK:
        held = _CONN_HOLDS.get(turn_id)
        reserved = held[2] if held else frozenset()
    listed = _stage_connections(runner_id, turn_id, slug) if slug else frozenset()
    with _CONN_LOCK:
        for provider in reserved - listed:
            _release(turn_id, provider)
        now_held = (_CONN_HOLDS.get(turn_id) or ("", "", frozenset()))[2]
        for provider in reserved - now_held:
            if not _held_elsewhere(slug, provider, turn_id):
                _unlink_quietly(_connection_token_path(slug, provider))


def _clear_stale_connection_tokens() -> None:
    """Runner start: a leftover file of a previous process is nobody's, but one an
    adopted turn holds (`_reserve_adopted_connections`, which runs first)."""
    root = pathlib.Path.home() / ".canopy" / "connections"
    try:
        with _CONN_LOCK:
            held = {(s, p) for s, _, ps in _CONN_HOLDS.values() for p in ps}
            for f in root.glob("*/*.json"):
                if (f.parent.name, f.stem) in held:
                    continue  # an adopted turn's: still in use (`adopt_turns`)
                _unlink_quietly(f)
    except OSError:
        pass


# ── Canopy Vault device proof: this box's IAM role ──
#
# An EC2 box has no Secure Enclave; the strongest identity it has is its instance
# role. As in HashiCorp Vault's AWS auth, it proves the role by SigV4-signing — and
# NOT sending — an `sts:GetCallerIdentity`, and hands canopy-web the signed request in
# `X-Canopy-Aws-Proof`: standard base64 of compact JSON {method, url, headers, body}.
# canopy-web replays it to its own pinned https://sts.amazonaws.com/ and accepts the
# proof when the ARN AWS answers with is an ACTIVE aws-iam RunnerDeviceKey of a runner
# the agent routes to. `X-Canopy-Proof-Htu` (the URL being called, no query) and
# `X-Canopy-Proof-Iat` (unix seconds) are SIGNED headers, so a captured proof works
# against no other endpoint and goes stale.
#
# The signer is the stdlib's hmac/hashlib, not botocore: this file runs on the box's
# system python3 and must stay stdlib-only (tests/test_stdlib_only.py). It is pinned
# byte-for-byte to botocore's SigV4Auth by tests/test_aws_device_proof.py, and canopy's
# `device_key_aws.py` carries the same signer for the canopy CLI's resolves on this box
# (`canopy agent prepare --runner`, `cred sync`) — which is why enrollment also writes
# canopy's status cache below. Credentials come from IMDSv2, live only in memory, and
# are never logged. Every step fails OPEN: no proof is a header not sent, never a turn
# that cannot run (canopy-web decides whether a proof is required).
AWS_PROOF_HEADER = "X-Canopy-Aws-Proof"
_STS_URL = "https://sts.amazonaws.com/"
_STS_HOST = "sts.amazonaws.com"
_STS_BODY = "Action=GetCallerIdentity&Version=2011-06-15"
_STS_CONTENT_TYPE = "application/x-www-form-urlencoded; charset=utf-8"
_IMDS_TIMEOUT = 2.0
_AWS_CREDS: dict = {}
_AWS_CREDS_LOCK = threading.Lock()


def _imds_base() -> str:
    return (os.environ.get("CANOPY_AWS_IMDS_URL", "").strip()
            or "http://169.254.169.254").rstrip("/")


def _imds(path: str, *, token: str = "", put: bool = False, headers: dict | None = None) -> str:
    req = urllib.request.Request(_imds_base() + path, method="PUT" if put else "GET",
                                 data=b"" if put else None)
    for name, value in (headers or {}).items():
        req.add_header(name, value)
    if token:
        req.add_header("X-aws-ec2-metadata-token", token)
    with urllib.request.urlopen(req, timeout=_IMDS_TIMEOUT) as resp:
        return resp.read().decode("utf-8")


def _aws_instance_credentials() -> dict | None:
    """The instance role's temporary credentials (IMDSv2) as {access_key, secret_key,
    token, expires_at}, or None off EC2 / with no role. Cached until 5 min before expiry."""
    now = time.time()
    with _AWS_CREDS_LOCK:
        hit = _AWS_CREDS.get(_imds_base())
        if hit and (not hit["expires_at"] or hit["expires_at"] - 300 > now):
            return hit
    try:
        token = _imds("/latest/api/token", put=True,
                      headers={"X-aws-ec2-metadata-token-ttl-seconds": "21600"})
        roles = _imds("/latest/meta-data/iam/security-credentials/", token=token).split()
        if not roles:
            return None
        doc = json.loads(_imds(f"/latest/meta-data/iam/security-credentials/{roles[0]}",
                               token=token))
        if doc.get("Code", "Success") != "Success" or not doc.get("AccessKeyId"):
            return None
        try:
            expires = datetime.datetime.strptime(
                str(doc.get("Expiration")), "%Y-%m-%dT%H:%M:%SZ").replace(
                tzinfo=datetime.UTC).timestamp()
        except ValueError:
            expires = 0.0
        creds = {"access_key": str(doc["AccessKeyId"]), "secret_key": str(doc["SecretAccessKey"]),
                 "token": str(doc.get("Token") or ""), "expires_at": expires}
    except Exception:  # noqa: BLE001 — not EC2, IMDS off, no role: all mean "no identity"
        return None
    with _AWS_CREDS_LOCK:
        _AWS_CREDS[_imds_base()] = creds
    return creds


def _sigv4(creds: dict, headers: dict, amz_date: str) -> dict:
    """`headers` + X-Amz-Date, X-Amz-Security-Token and Authorization for a POST of
    _STS_BODY to https://sts.amazonaws.com/ — every given header signed."""
    out = dict(headers)
    out["X-Amz-Date"] = amz_date
    if creds.get("token"):
        out["X-Amz-Security-Token"] = creds["token"]
    canon = {name.lower().strip(): " ".join(str(v).split()) for name, v in out.items()}
    canon.setdefault("host", _STS_HOST)
    signed = ";".join(sorted(canon))
    canonical = "\n".join(["POST", "/", "", "".join(f"{k}:{canon[k]}\n" for k in sorted(canon)),
                           signed, hashlib.sha256(_STS_BODY.encode()).hexdigest()])
    scope = f"{amz_date[:8]}/us-east-1/sts/aws4_request"
    to_sign = "\n".join(["AWS4-HMAC-SHA256", amz_date, scope,
                         hashlib.sha256(canonical.encode()).hexdigest()])
    key = ("AWS4" + creds["secret_key"]).encode()
    for part in (amz_date[:8], "us-east-1", "sts", "aws4_request"):
        key = hmac.new(key, part.encode(), hashlib.sha256).digest()
    sig = hmac.new(key, to_sign.encode(), hashlib.sha256).hexdigest()
    out["Authorization"] = (f"AWS4-HMAC-SHA256 Credential={creds['access_key']}/{scope}, "
                            f"SignedHeaders={signed}, Signature={sig}")
    return out


def _signed_get_caller_identity(creds: dict, htu: str = "", *, now: float | None = None,
                                iat: int | None = None, jti: str | None = None) -> dict:
    """The unsent STS request. With `htu`, the binding headers are signed, plus a fresh
    random X-Canopy-Proof-Jti (``jti=""`` omits it): canopy-web keeps each proof single-
    use, and without a nonce two proofs for one htu in the same second are identical —
    the second refused as a replay (canopy's device_key_aws.JTI_HEADER)."""
    t = time.time() if now is None else now
    headers = {"Content-Type": _STS_CONTENT_TYPE, "Host": _STS_HOST}
    if htu:
        headers["X-Canopy-Proof-Htu"] = htu
        headers["X-Canopy-Proof-Iat"] = str(int(t if iat is None else iat))
        nonce = secrets.token_hex(16) if jti is None else jti
        if nonce:
            headers["X-Canopy-Proof-Jti"] = nonce
    amz_date = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(t))
    return {"method": "POST", "url": _STS_URL, "headers": _sigv4(creds, headers, amz_date),
            "body": _STS_BODY}


def _htu(url: str) -> str:
    """scheme://host/path — no query, no fragment (the contract's htu)."""
    parts = urllib.parse.urlsplit(url)
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))


def aws_proof(url: str, *, creds: dict | None = None, now: float | None = None) -> str:
    """The X-Canopy-Aws-Proof value for a request to `url`, or "" when this box has no
    instance role to prove."""
    creds = creds or _aws_instance_credentials()
    if not creds:
        return ""
    req = _signed_get_caller_identity(creds, _htu(url), now=now)
    return base64.b64encode(json.dumps(req, separators=(",", ":")).encode()).decode("ascii")


def _aws_proof_headers(url: str) -> dict:
    """{X-Canopy-Aws-Proof: …} for every resolve this box makes, or {} — never raises.
    A runner sharing its machine has no instance role to prove (IMDS is root's): {}."""
    if os.environ.get("CANOPY_DEVICE_KEY", "1") == "0" or RUNNER_INSTANCE:
        return {}
    try:
        proof = aws_proof(url)
    except Exception as exc:  # noqa: BLE001 — a proof is an addition, never a new failure
        _log(f"warn: could not build the aws-iam device proof ({exc.__class__.__name__})")
        return {}
    return {AWS_PROOF_HEADER: proof} if proof else {}


def normalize_role_arn(arn: str) -> str:
    """arn:aws:sts::1:assumed-role/ROLE/i-… → arn:aws:iam::1:role/ROLE (canopy-web
    normalises what STS answers the same way)."""
    m = re.fullmatch(r"arn:([\w-]+):sts::(\d+):assumed-role/([^/]+)/.+", arn.strip())
    return f"arn:{m.group(1)}:iam::{m.group(2)}:role/{m.group(3)}" if m else arn.strip()


def _aws_role_arn(creds: dict) -> str:
    """SEND one GetCallerIdentity (needs no IAM permission) and return the role ARN."""
    doc = _signed_get_caller_identity(creds)
    req = urllib.request.Request(doc["url"], data=doc["body"].encode(), method="POST")
    for name, value in doc["headers"].items():
        req.add_header(name, value)
    with urllib.request.urlopen(req, timeout=15) as resp:
        text = resp.read().decode("utf-8")
    m = re.search(r"<Arn>([^<]+)</Arn>", text)
    if not m:
        raise RuntimeError("STS answered without an Arn")
    return normalize_role_arn(m.group(1))


def _device_key_dir() -> pathlib.Path:
    override = os.environ.get("CANOPY_DEVICE_KEY_DIR", "").strip()
    return pathlib.Path(override).expanduser() if override else (
        pathlib.Path.home() / ".canopy" / "device-key")


def _write_device_key_cache(role_arn: str, status: dict) -> None:
    """canopy's own cache files (device_key.aws_path / status_path), so the canopy CLI's
    resolves on this box — `canopy agent prepare --runner`, `cred sync` — attach the same
    proof. Not secrets: a role ARN and a key's id/status."""
    d = _device_key_dir()
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    _write_private_text(d / "aws-iam.json", json.dumps({"role_arn": role_arn}, indent=1))
    _write_private_text(d / "status.json", json.dumps(status, indent=1, sort_keys=True))


def _ecdh_public_key() -> dict:
    """This box's ECDH key for the zero-knowledge vault, made by the
    canopy CLI — this file stays stdlib-only, and making a P-256 key needs a crypto
    library. The private half is in AWS KMS when the box's `<stack>-ecdh` stack made
    it one (canopy's device_key_kms; kind "aws-kms"), else canopy's 0600
    `~/.canopy/device-key/ecdh.pem`; only
    `{kind, jkt, jwk}` (public) comes back. {} when canopy cannot (older CLI, no CLI) —
    the role is then enrolled exactly as before. Never raises."""
    try:
        res = subprocess.run([_canopy_cli(), "vault", "device", "--ecdh-jwk", "--kind",
                              "aws-iam"], capture_output=True, text=True, timeout=60,
                             env=_child_safe_env())
        if res.returncode != 0:
            why = " ".join((res.stderr or res.stdout or "").split())[-200:]
            _log(f"device key: no ECDH key for the zero-knowledge vault ({why or res.returncode})")
            return {}
        out = json.loads((res.stdout or "").strip().splitlines()[-1])
        jwk = out.get("jwk") if isinstance(out, dict) else None
        if not isinstance(jwk, dict) or set(jwk) != {"kty", "crv", "x", "y"}:
            _log("device key: canopy printed no public ECDH JWK")
            return {}
        return {"jwk": jwk, "jkt": str(out.get("jkt") or ""),
                "kind": str(out.get("kind") or "software")}
    except Exception as exc:  # noqa: BLE001 — an ECDH key is an addition, never a failure
        _log(f"device key: no ECDH key ({exc.__class__.__name__}: {exc})")
        return {}


#: rsaEncryption (1.2.840.113549.1.1.1), as DER: the RSA SubjectPublicKeyInfo KMS gives.
_RSA_OID = bytes.fromhex("06092a864886f70d010101")


def _der(data: bytes, at: int, tag: int) -> tuple[bytes, int]:
    """The value of the DER element of `tag` at `at`, and where the next one starts."""
    if at + 2 > len(data) or data[at] != tag:
        raise ValueError("not the DER this key should be")
    n, at = data[at + 1], at + 2
    if n & 0x80:
        size, n = n & 0x7F, 0
        if not 1 <= size <= 4 or at + size > len(data):
            raise ValueError("a DER length is malformed")
        for b in data[at:at + size]:
            n = n << 8 | b
        at += size
    if at + n > len(data):
        raise ValueError("a DER element runs past the end")
    return data[at:at + n], at + n


def rsa_spki_to_jwk(der: bytes) -> dict:
    """An RSA SubjectPublicKeyInfo (what KMS GetPublicKey answers) as the public JWK canopy
    registers, `{kty: RSA, n: 512 bytes, e: AQAB}`; ValueError for anything but RSA-4096 with
    e = 65537. The same parse as kms_broker.rsa_spki_to_jwk (pinned equal by the tests)."""
    spki, end = _der(der, 0, 0x30)
    if end != len(der):
        raise ValueError("trailing bytes after the public key")
    alg, at = _der(spki, 0, 0x30)
    if not alg.startswith(_RSA_OID):
        raise ValueError("not an RSA public key")
    bits, _ = _der(spki, at, 0x03)
    if not bits or bits[0] != 0:
        raise ValueError("the RSA public key's bit string is malformed")
    seq, _ = _der(bits[1:], 0, 0x30)
    n_raw, at = _der(seq, 0, 0x02)
    e_raw, _ = _der(seq, at, 0x02)
    n, e = int.from_bytes(n_raw, "big"), int.from_bytes(e_raw, "big")
    if n.bit_length() != 4096 or e != 65537:
        raise ValueError("not an RSA-4096 (e = 65537) key")
    b64u = lambda b: base64.urlsafe_b64encode(b).rstrip(b"=").decode()  # noqa: E731
    return {"kty": "RSA", "n": b64u(n.to_bytes(512, "big")), "e": b64u(e.to_bytes(3, "big"))}


def rsa_kid(jwk: dict) -> str:
    """RFC 7638 thumbprint of an RSA public JWK: the `kid` canopy-web registers it under."""
    canon = json.dumps({"e": jwk["e"], "kty": "RSA", "n": jwk["n"]}, separators=(",", ":"), sort_keys=True)
    return base64.urlsafe_b64encode(hashlib.sha256(canon.encode()).digest()).rstrip(b"=").decode()


def _kms_rsa_public_key() -> dict:
    """This box's KMS RSA-4096 key, as the canopy CLI pinned it in `kms-rsa.json` when it
    adopted the key its `<stack>-ecdh` stack made (`alias/canopy-runner-rsa/<role>`, its
    keeper pass: `canopy vault zk keep` registers it the first time). `{jwk, kid, store}`
    (public only), or {} when the box has none yet — its stack made none, or the CLI has not
    adopted it — and the role is enrolled with its ECDH key only, exactly as before. Read,
    never written here: the marker is the CLI's. Never raises."""
    path = _device_key_dir() / "kms-rsa.json"
    try:
        marker = json.loads(path.read_text())
        if not isinstance(marker, dict) or marker.get("provider") != "aws-kms":
            return {}
        jwk = rsa_spki_to_jwk(base64.b64decode(str(marker.get("public_der") or ""), validate=True))
    except FileNotFoundError:
        return {}
    except Exception as exc:  # noqa: BLE001 — an RSA key is an addition, never a failure
        _log(f"device key: {path} names no usable RSA-4096 key ({exc.__class__.__name__}: {exc})")
        return {}
    return {"jwk": jwk, "kid": rsa_kid(jwk), "store": "aws-kms"}


def enroll_aws_device_key(runner_id: str) -> dict:
    """Register this box's instance role as its device key: `POST /api/runner-device-keys/`
    {runner, kind: "aws-iam", role_arn, label, proof, ecdh_public_jwk}. Idempotent on the
    server. Logs the approve URL while pending. Returns the status, or {"error": …}; never
    raises."""
    if os.environ.get("CANOPY_DEVICE_KEY", "1") == "0":
        return {"skipped": "CANOPY_DEVICE_KEY=0"}
    try:
        creds = _aws_instance_credentials()
        if not creds:
            _log("device key: no EC2 instance role here — aws-iam device key not enrolled")
            return {"error": "no instance role"}
        role_arn = _aws_role_arn(creds)
        path = "/api/runner-device-keys/"
        ecdh = _ecdh_public_key()
        payload = {"runner": runner_id, "kind": "aws-iam", "role_arn": role_arn,
                   "label": f"{RUNNER_NAME} (EC2 instance role)",
                   "proof": aws_proof(BASE_URL + path, creds=creds)}
        rsa: dict = {}
        if ecdh:
            payload["ecdh_public_jwk"] = ecdh["jwk"]
            # Where its private half lives ("aws-kms" or "software"), so Settings
            # can say "key held by AWS". Display only.
            payload["ecdh_store"] = ecdh.get("kind", "")
            # The RSA-4096 key every stored wrap ends up on, beside the ECDH key, as the
            # canopy CLI's own enrollment sends it: on an approved key it waits for one
            # approval ("adding an RSA key"); absent, the role enrolls as before.
            if ecdh.get("kind") == "aws-kms":
                rsa = _kms_rsa_public_key()
            if rsa:
                payload["rsa_public_jwk"], payload["rsa_store"] = rsa["jwk"], rsa["store"]
        status, body = _api("POST", "/", payload, prefix="/api/runner-device-keys")
    except Exception as exc:  # noqa: BLE001 — never take the runner down over its key
        _log(f"device key: aws-iam enrollment failed ({exc.__class__.__name__}: {exc})")
        return {"error": str(exc)}
    if status not in (200, 201) or not isinstance(body, dict):
        _log(f"device key: canopy-web did not register the aws-iam key (HTTP {status}) — "
             "an older canopy-web, or the role is not this runner's")
        return {"error": f"HTTP {status}"}
    st = {"id": body.get("id"), "jkt": str(body.get("jkt") or ""),
          "status": str(body.get("status") or "pending"),
          "approve_url": str(body.get("approve_url") or ""), "kind": "aws-iam",
          "runner": runner_id, "role_arn": role_arn, "checked_at": time.time()}
    if ecdh:
        # canopy's cache fields, so `canopy vault zk` and a ZK resolve on this box know
        # which ECDH key is enrolled.
        st.update(ecdh_jkt=ecdh["jkt"], ecdh_kind=ecdh.get("kind") or "software")
    if rsa:
        # canopy's own fields (device_key.enroll), so its keeper's `add_rsa` makes no call
        # once canopy-web holds this exact key, and offers it again when it does not.
        registered = str(body.get("rsa_kid") or "")
        st.update(rsa_kid=rsa["kid"], rsa_store=rsa["store"], rsa_registered=registered == rsa["kid"])
        if registered != rsa["kid"]:
            _log(f"device key: canopy-web did not register this box's RSA key {rsa['kid'][:12]}… "
                 f"(it registered {registered[:12] or 'none'}) — the keeper offers it again")
    try:
        _write_device_key_cache(role_arn, st)
    except OSError as exc:
        _log(f"warn: device key: could not write canopy's status cache ({exc})")
    _log(f"device key: aws-iam {role_arn} for runner {runner_id} — {st['status']}")
    if st["status"] == "pending" and st["approve_url"]:
        _log(f"device key: PENDING — approve this box's instance role in canopy-web "
             f"(passkey step-up): {st['approve_url']}")
    return st


def start_aws_device_key_enrollment(runner_id: str) -> threading.Thread:
    """Enroll in the background so a slow STS/canopy-web never delays the first claim."""
    t = threading.Thread(target=enroll_aws_device_key, args=(runner_id,), daemon=True,
                         name="aws-device-key-enroll")
    t.start()
    return t


# ── Several runners on one machine (docs/architecture/runners.md) ──
#
# A machine may run several runners — each serving a workspace TREE, or a single
# AGENT — each its own Unix user (`cu-<id>`), home, runner process
# (`canopy-runner@<id>.service`), `Runner` row and device identity. The instance
# role is root's: an iptables rule rejects IMDS for every other uid, so a runner can
# neither sign as the machine nor call KMS. A runner therefore holds:
#
# * a SOFTWARE signing key in its home (`~/.canopy/device-key/sw.pem`), made by the
#   canopy CLI (`canopy vault device --public-jwk --kind software`) — this file has
#   no EC crypto (stdlib-only), so the CLI also signs its DPoP proofs
#   (`canopy vault runner-session`);
# * an ECDH key in KMS, one per runner, which only the root-owned broker
#   (`kms_broker.py`, a Unix socket checked by SO_PEERCRED) derives with on its
#   behalf (`CANOPY_ECDH_BROKER`);
# * its own gog secret (`/etc/canopy-runner/<id>.gog-secret`), from which each
#   agent's keyring password is derived (`gog_env`).
#
# Root does the box-wide parts from this same file: `--setup-runners` (users, files,
# the IMDS rule; every start) and `--pair-runners` (one `pair-by-role` call for every
# runner, under ONE approval). A box with no `CANOPY_RUNNER_INSTANCE` in its environment — a
# laptop-shaped single box, or a box built before several runners — behaves exactly
# as before.

RUNNER_INSTANCE = os.environ.get("CANOPY_RUNNER_INSTANCE", "").strip()
SERVES_KIND = os.environ.get("CANOPY_SERVES_KIND", "").strip()
SERVES_AGENT = os.environ.get("CANOPY_SERVES_AGENT", "").strip()
if RUNNER_INSTANCE and SERVES_KIND == "agent" and SERVES_AGENT:
    # A self-restriction canopy-web also records from the approved invitation:
    # this runner runs only its agent (`routing.serves_refusal`).
    RUNNER_CAPS["serves"] = {"kind": "agent", "slug": SERVES_AGENT}
RUNNER_ETC = pathlib.Path(os.environ.get("CANOPY_RUNNER_ETC", "/etc/canopy-runner"))
RUNNERS_FILE = RUNNER_ETC / "runners.json"
BOX_ENV_FILE = RUNNER_ETC / "box.env"
KMS_BROKER_SOCKET = os.environ.get("CANOPY_KMS_BROKER_SOCKET", "/run/canopy-kms/sock")
TURN_ENV_BASE = pathlib.Path(os.environ.get("CANOPY_TURN_ENV_BASE", "/run/canopy"))
RUNNER_HOME_ROOT = os.environ.get("CANOPY_RUNNER_HOME_ROOT", "/home")
IMDS_V4, IMDS_V6 = "169.254.169.254", "fd00:ec2::254"
#: `cu-<id>` must fit Linux's 32-character user names.
_INSTANCE_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,27}$")
_RUNNER_NAME = re.compile(r"^[a-z]([a-z0-9-]{0,61}[a-z0-9])?$")
#: The KMS alias the `<stack>-ecdh` stack gives a runner's key. The runner that keeps
#: the box's name keeps the box's ORIGINAL key (`alias/canopy-runner-ecdh/<role>`),
#: so a box moved to several runners loses no wrap; every other runner's has its id
#: appended.
KMS_ALIAS_PREFIX = "alias/canopy-runner-ecdh/"
#: The same, for the RSA-4096 key the stack makes beside each ECDH key (crypto agility):
#: the canopy CLI finds a single box's by `alias/canopy-runner-rsa/<role>`
#: (device_key_kms.RSA_ALIAS_PREFIX), the broker a runner's by `rsa_kms_key`.
RSA_KMS_ALIAS_PREFIX = "alias/canopy-runner-rsa/"


def parse_runners(spec: str, *, workspace: str, box: str) -> list[dict]:
    """`Runners` (`tree:dimagi,tree:marshellis,agent:eva`) as runner records.

    Empty means ONE runner, `tree:<workspace>`, so a single-tree box keeps its shape.
    `agent:<slug>[@<workspace>]` is an agent's runner (its workspace defaults to the
    box's). The runner for the box's own workspace tree keeps the BOX's name — the
    live box keeps its runner (and its id) when it moves to several runners; every
    other runner is `<box>-<id>`. Raises ValueError on anything it cannot make a
    runner of."""
    items = [x.strip() for x in (spec or "").split(",") if x.strip()]
    if not items:
        if not workspace:
            raise ValueError("no Runners and no RunnerWorkspace: nothing to make a runner of")
        items = [f"tree:{workspace}"]
    out: list[dict] = []
    for item in items:
        kind, sep, rest = item.partition(":")
        if not sep or kind not in ("tree", "agent") or not rest:
            raise ValueError(f"runner '{item}': expected tree:<workspace> or agent:<slug>[@<workspace>]")
        if kind == "tree":
            ws, slug, uid = rest, "", rest
        else:
            slug, _, ws = rest.partition("@")
            ws = ws or workspace
            uid = f"agent-{slug}"
        if not _INSTANCE_ID.match(uid) or not ws:
            raise ValueError(f"runner '{item}': '{uid}' is not a usable runner id (lowercase, digits, '-')")
        name = box if kind == "tree" and ws == workspace else f"{box}-{uid}"
        if not _RUNNER_NAME.match(name):
            raise ValueError(f"runner '{item}': runner name '{name}' is not a valid runner name")
        out.append({"id": uid, "kind": kind, "workspace": ws, "slug": slug, "name": name,
                    "user": f"cu-{uid}", "home": f"{RUNNER_HOME_ROOT}/cu-{uid}"})
    for field in ("id", "name"):
        seen = [u[field] for u in out]
        if len(set(seen)) != len(seen):
            raise ValueError(f"Runners names a runner twice ({field})")
    trees = [u["workspace"] for u in out if u["kind"] == "tree"]
    if len(set(trees)) != len(trees):
        raise ValueError("Runners names one workspace tree twice")
    return out


def runner_kms_key(runner: dict, box: str, role_name: str, *, prefix: str = KMS_ALIAS_PREFIX) -> str:
    """The KMS key id (an alias) of the runner `runner`'s ECDH key (or, with
    `prefix=RSA_KMS_ALIAS_PREFIX`, its RSA-4096 key: `runner_rsa_kms_key`)."""
    suffix = "" if runner["name"] == box else f"/{runner['id']}"
    return f"{prefix}{role_name}{suffix}"


def runner_rsa_kms_key(runner: dict, box: str, role_name: str) -> str:
    """The KMS key id (an alias) of the runner `runner`'s RSA-4096 key, named as its ECDH
    key is. The alias may not exist yet (a stack made before RSA keys): the broker then
    answers its RSA ops "no RSA key", and the runner enrolls with its ECDH key only."""
    return runner_kms_key(runner, box, role_name, prefix=RSA_KMS_ALIAS_PREFIX)


def _csv_minus(value: str, drop: set) -> str:
    return ",".join(x for x in (x.strip() for x in (value or "").split(",")) if x and x not in drop)


def runner_env(runner: dict, runners: list[dict], box: dict, *, uid: int, locked: bool | None = None) -> dict:
    """The environment `canopy-runner@<id>` runs with (`/etc/canopy-runner/<id>.env`).

    Deliberately WITHOUT `CANOPY_TOKEN` (no PAT on a runner), `CLAUDE_CODE_OAUTH_TOKEN`
    (the Claude bundle comes from canopy-web per runner) and `GOG_KEYRING_PASSWORD`
    (each agent's is derived from the runner's own secret). An agent's runner runs only
    its agent; the runner for the box's own tree runs the box's agents and repos minus
    every agent that has a runner of its own; another tree's runner starts with neither
    and takes what canopy-web routes to it."""
    if locked is None:
        # What the box alone says (`apply_egress` passes canopy-web's answer too).
        locked = egress_locked(box) or bool(str(box.get("RUNNER_DATA_MODE", "")).strip())
    own_runner_agents = {u["slug"] for u in runners if u["kind"] == "agent"}
    home = runner["home"]
    if runner["kind"] == "agent":
        agents = slugs = runner["slug"]
        projects = ""
    elif runner["name"] == box.get("RUNNER_NAME"):
        agents = _csv_minus(box.get("RUNNER_AGENTS", ""), own_runner_agents)
        slugs = _csv_minus(box.get("AGENT_SLUGS", ""), own_runner_agents)
        projects = box.get("RUNNER_PROJECTS", "")
    else:
        agents = slugs = projects = ""
    env = {
        "CANOPY_BASE_URL": box.get("CANOPY_BASE_URL", ""),
        "CANOPY_RUNNER_INSTANCE": runner["id"], "CANOPY_SERVES_KIND": runner["kind"],
        "CANOPY_SERVES_AGENT": runner["slug"],
        "RUNNER_NAME": runner["name"], "RUNNER_HOST": runner["name"],
        "RUNNER_WORKSPACE": runner["workspace"],
        "RUNNER_AGENTS": agents, "AGENT_SLUGS": slugs, "RUNNER_PROJECTS": projects,
        "RUNNER_SESSIONS": box.get("RUNNER_SESSIONS", "1"),
        "RUNNER_EXECUTOR": box.get("RUNNER_EXECUTOR", "acp"),
        # A box in sensitive-data mode runs every runner on it (one key, the locked profile).
        "RUNNER_DATA_MODE": box.get("RUNNER_DATA_MODE", ""),
        "RUNNER_EGRESS": "locked" if locked else "",
        "HOME": home, "USER": runner["user"], "LOGNAME": runner["user"],
        "PATH": f"{home}/.local/bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
        "WORK_DIR": f"{home}/work", "AGENT_ROOT": f"{home}/agents",
        "STATE_FILE": f"{home}/.canopy-cloud-runner.json",
        "RUNNER_TOKEN_FILE": f"{home}/.canopy-runner/runner-token.json",
        "IN_FLIGHT_FILE": f"{home}/.canopy-runner/in-flight",
        "RUNNER_SRC_DIR": f"{home}/.canopy-runner/src",
        "CANOPY_WEB_REPO_DIR": f"{home}/canopy-web",
        "CANOPY_BASE_URL_OVERRIDE_FILE": f"{home}/.canopy-runner/base_url.override",
        "CANOPY_DEVICE_KEY_KIND": "software",
        "CANOPY_ECDH_BROKER": KMS_BROKER_SOCKET,
        "CANOPY_GOG_SECRET_FILE": str(RUNNER_ETC / f"{runner['id']}.gog-secret"),
        "CANOPY_TURN_ENV_ROOT": str(TURN_ENV_BASE / str(uid)),
    }
    env["CANOPY_EGRESS_PORT"] = str(egress_port(uid))
    # Turn users (turn_broker.py): the box's word, and which agents ("" = all).
    for key in ("RUNNER_TURN_USERS", "RUNNER_TURN_USERS_AGENTS"):
        if str(box.get(key) or "").strip():
            env[key] = str(box[key]).strip()
    if shared_env_on(box):
        # The box's root-owned toolchain (`shared_env.py`) goes before ~/.local/bin, for
        # what it holds (`tools/`: Claude Code, the ACP adapter, tsx, uv, gog), so this
        # runner stops keeping copies of its own; `bootstrap_agents.sh` stops updating them.
        # Its canopy CLI is not on this PATH: a runner's CLI tracks its own plugin.
        env["PATH"] = f"{SHARED_ENV_PREFIX}/current/tools:{env['PATH']}"
        env["CANOPY_SHARED_TOOLS"] = f"{SHARED_ENV_PREFIX}/current/tools"
        # And the updater's clone is root's (`--install-runners` makes it readable), not a
        # copy in every home that only this runner fetches (`ensure_updater_clone`).
        env["CANOPY_WEB_REPO_DIR"] = CANOPY_WEB_REPO_DIR   # root's own, as root computes this
    if locked:
        # Every tool the runner runs reads these (urllib, git, node, websocket-client);
        # one that ignores them is rejected by CANOPY-EGRESS rather than let out.
        for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy"):
            env[name] = f"http://127.0.0.1:{egress_port(uid)}"
        env["NO_PROXY"] = env["no_proxy"] = "localhost,127.0.0.1,::1"
    return env


def _env_text(env: dict) -> str:
    return "".join(f"{k}={v}\n" for k, v in env.items())


def read_env_file(path: pathlib.Path) -> dict:
    """KEY=value lines (systemd EnvironmentFile shape); {} when unreadable."""
    out: dict = {}
    try:
        text = path.read_text()
    except OSError:
        return out
    for line in text.splitlines():
        line = line.strip()
        if line and not line.startswith("#") and "=" in line:
            k, _, v = line.partition("=")
            out[k.strip()] = v.strip()
    return out


def _write_owned(path: pathlib.Path, data: bytes, *, uid: int, gid: int, mode: int, chown) -> None:
    """Write `data` atomically at `mode`, owned by uid:gid (root writes for a runner)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    with os.fdopen(fd, "wb") as fh:
        fh.write(data)
    os.chmod(tmp, mode)
    chown(str(tmp), uid, gid)
    os.replace(tmp, path)


def _mkdir_owned(path: pathlib.Path, *, uid: int, gid: int, mode: int, chown) -> None:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, mode)
    chown(str(path), uid, gid)


def imds_rules(run=subprocess.run) -> list[str]:
    """Reject IMDS for every uid but root's (spec §2): no runner's process can fetch the
    instance role's credentials. Idempotent (`-C` before `-I`). IPv6 only where the
    tool exists. Returns what it changed."""
    changed = []
    for tool, dest in (("iptables", IMDS_V4), ("ip6tables", IMDS_V6)):
        rule = ["OUTPUT", "-d", dest, "-m", "owner", "!", "--uid-owner", "0", "-j", "REJECT"]
        if tool == "ip6tables" and not shutil.which(tool):
            continue
        try:
            if run([tool, "-C", *rule], capture_output=True).returncode == 0:
                continue
            res = run([tool, "-I", *rule[:1], "1", *rule[1:]], capture_output=True)
        except OSError as exc:
            if tool == "iptables":
                raise RuntimeError(f"cannot install the IMDS rule: {exc}") from exc
            continue
        if res.returncode != 0 and tool == "iptables":
            raise RuntimeError(f"iptables refused the IMDS rule: {res.stderr!r}")
        changed.append(tool)
    return changed


# ── Egress lock ("Egress locked" sensitive-data agents) ──
#
# A locked runner's processes — the runner itself, Claude, every tool — reach the
# network only through the box's CONNECT proxy, on that runner's own loopback port,
# which admits that runner's allowlist of hostnames on 443. Root's chain CANOPY-EGRESS
# rejects everything else the runner's uid sends, including DNS on loopback (a lookup
# is itself a way out) and the other runners' proxy ports. Root and the proxy's own
# user are not in the chain: runners cannot become either (no sudo, NoNewPrivileges).
#
# Who decides a runner is locked, and what it admits — it only ever ratchets up:
#
# * the box's floor, `RUNNER_EGRESS` in box.env (the stack parameter): locks every runner;
# * Sensitive-data mode (`RUNNER_DATA_MODE`): locks every runner, whatever else says;
# * canopy-web: a person sets each runner's lock and extra hosts on its runner page
#   or by MCP (`PUT /api/harness/runners/{id}/egress`). Root reads it every minute by
#   the box's instance role (`--egress-sync`, `POST …/box-egress`) — never relayed by
#   a runner, which could otherwise loosen its own lock. On a failed read root keeps
#   the last answer it had: an outage never opens a box.
#
# A lock turning on or off rewrites the runner's env (the proxy variables) and restarts
# it, so it waits until the runner carries no turn. Allowlist changes apply at
# once (the proxy re-reads per connection). The proxy narrows HOSTS, not paths:
# GitHub stays reachable for the runner's own code and clones; a sensitive-data turn cannot use
# it (no shell, no GitHub token).

EGRESS_CHAIN = "CANOPY-EGRESS"
EGRESS_USER = "canopy-egress"
#: A runner's proxy port: stable per uid, so adding a runner moves no one's port.
EGRESS_PORT_BASE = 20000
#: This runner's port (its env file names it); 3128 outside a machine of several runners.
EGRESS_PORT = int(os.environ.get("CANOPY_EGRESS_PORT", "3128"))
EGRESS_PROXY_URL = f"http://127.0.0.1:{EGRESS_PORT}"
#: Root's: each runner's port and allowlist file, for the proxy.
EGRESS_CONFIG_FILE = RUNNER_ETC / "egress.json"
#: Root's: the last canopy-web answer, and which runners are locked now.
EGRESS_STATE_FILE = RUNNER_ETC / "egress.state.json"
BOX_EGRESS_PATH = "/api/harness/runners/box-egress"
#: The only port the proxy tunnels to.
EGRESS_UPSTREAM_PORT = 443
#: Always allowed when locked: the model, and GitHub for the runner's own code, the
#: canopy plugin and agent clones. canopy-web's host comes from CANOPY_BASE_URL.
EGRESS_BASE_HOSTS = ("api.anthropic.com", "github.com", "api.github.com", "codeload.github.com",
                     "objects.githubusercontent.com", "release-assets.githubusercontent.com")
_HOSTNAME = re.compile(r"^\.?(?=.{1,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)(\.[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?)*$")


def egress_locked(env: dict) -> bool:
    """Any non-empty RUNNER_EGRESS locks: a typo fails closed, never open."""
    return bool(str(env.get("RUNNER_EGRESS", "")).strip())


def egress_port(uid: int) -> int:
    return EGRESS_PORT_BASE + int(uid) % 10000


def egress_allow_file(instance: str, etc: pathlib.Path | None = None) -> pathlib.Path:
    return (etc or RUNNER_ETC) / f"{instance}.egress.allow"


def _hosts(items, *, strict: bool, what: str) -> set[str]:
    out = set()
    for item in items or []:
        item = str(item).strip().lower().rstrip(".")
        if not item:
            continue
        if not _HOSTNAME.match(item):
            if strict:
                raise ValueError(f"{what}: {item!r} is not a hostname (or .suffix)")
            _log(f"egress: ignoring {what} entry {item!r}: not a hostname")
            continue
        out.add(item)
    return out


def egress_allowlist(box: dict, extra=()) -> list[str]:
    """The hostnames a locked runner admits: the base set, canopy-web's host, the box's
    own `RUNNER_EGRESS_ALLOW` (comma-separated; `.example.com` admits every subdomain)
    and `extra` (canopy-web's hosts for that runner). Raises ValueError on a box.env
    entry that is not a hostname; a bad `extra` entry is skipped."""
    hosts = set(EGRESS_BASE_HOSTS)
    canopy = urllib.parse.urlparse(box.get("CANOPY_BASE_URL", "")).hostname
    if canopy:
        hosts.add(canopy.lower())
    hosts |= _hosts(str(box.get("RUNNER_EGRESS_ALLOW", "")).split(","), strict=True,
                    what="RUNNER_EGRESS_ALLOW")
    hosts |= _hosts(extra, strict=False, what="canopy-web allow")
    return sorted(hosts)


def egress_host_allowed(host: str, allow) -> bool:
    host = host.strip().lower().rstrip(".")
    return any(host == a or (a.startswith(".") and host.endswith(a)) for a in allow)


def egress_plan(box: dict, runners: list[dict], server: dict) -> dict:
    """{runner id: {"locked", "allow"}} — the box's floor and sensitive-data mode lock every runner;
    canopy-web's answer (`server`, by runner name) can lock more and add hosts, never
    unlock what the box locks."""
    floor = egress_locked(box) or bool(str(box.get("RUNNER_DATA_MODE", "")).strip())
    plan = {}
    for runner in runners:
        said = server.get(runner["name"]) or {}
        plan[runner["id"]] = {"locked": floor or bool(said.get("locked")),
                            "allow": egress_allowlist(box, said.get("allow") or ())}
    return plan


def egress_rules(runners: list[dict], *, locked: bool | set = False, run=subprocess.run) -> list[str]:
    """ROOT: rebuild CANOPY-EGRESS. Each locked runner (`locked`: True for all, or a
    set of runner ids) may send only on loopback — not to port 53 there, nor to another
    runner's proxy port; everything else it sends is rejected. Nothing locked: the chain
    is emptied, which lets everything through. Returns the tools it wrote. Raises if
    iptables refuses a locked runner's rules: a runner asked to be locked does not come
    up open."""
    lock_ids = {u["id"] for u in runners} if locked is True else set(locked or ())
    any_locked = bool(lock_ids)
    ports = {u["id"]: egress_port(u["uid"]) for u in runners}
    done = []
    for tool in ("iptables", "ip6tables"):
        if tool == "ip6tables" and not shutil.which(tool):
            continue

        def ipt(*args, _tool=tool):
            return run([_tool, *args], capture_output=True)

        try:
            ipt("-N", EGRESS_CHAIN)          # exists already: harmless
            res = ipt("-F", EGRESS_CHAIN)
            if res.returncode != 0:
                raise RuntimeError(f"{tool} -F {EGRESS_CHAIN}: {res.stderr!r}")
            if ipt("-C", "OUTPUT", "-j", EGRESS_CHAIN).returncode != 0:
                res = ipt("-I", "OUTPUT", "1", "-j", EGRESS_CHAIN)
                if res.returncode != 0:
                    raise RuntimeError(f"{tool} could not jump OUTPUT to {EGRESS_CHAIN}: {res.stderr!r}")
            for runner in runners:
                if runner["id"] not in lock_ids:
                    continue
                own = ["-m", "owner", "--uid-owner", str(runner["uid"])]
                rules = [[*own, "-o", "lo", "-p", "udp", "--dport", "53", "-j", "REJECT"],
                         [*own, "-o", "lo", "-p", "tcp", "--dport", "53", "-j", "REJECT"]]
                rules += [[*own, "-o", "lo", "-p", "tcp", "--dport", str(port), "-j", "REJECT"]
                          for uid_, port in sorted(ports.items()) if uid_ != runner["id"]]
                rules += [[*own, "-o", "lo", "-j", "RETURN"], [*own, "-j", "REJECT"]]
                for rule in rules:
                    res = ipt("-A", EGRESS_CHAIN, *rule)
                    if res.returncode != 0:
                        raise RuntimeError(f"{tool} refused an egress rule: {res.stderr!r}")
        except (OSError, RuntimeError) as exc:
            if tool == "iptables" or any_locked:
                raise RuntimeError(f"cannot install the egress rules: {exc}") from exc
            continue
        done.append(tool)
    return done


def fetch_box_egress(base_url: str, *, post=None, proof=None) -> dict | None:
    """ROOT: canopy-web's egress settings for this box's runners, by name — read by
    the box's instance role (its runners cannot make that proof). None when it cannot be
    read (no role, unreachable, refused): the caller keeps what it had."""
    url = base_url.rstrip("/") + BOX_EGRESS_PATH
    signed = (proof or aws_proof)(url)
    if not signed:
        return None
    status, body = (post or _post_unauthenticated)(url, {"proof": signed})
    if status != 200 or not isinstance(body, dict):
        _log(f"egress-sync: canopy-web answered {status}; keeping the last settings")
        return None
    return {r["name"]: {"locked": bool(r.get("locked")), "allow": list(r.get("allow") or []),
                        "features": r.get("features") if isinstance(r.get("features"), dict) else {}}
            for r in body.get("runners") or [] if r.get("name")}


def _read_json(path: pathlib.Path) -> dict:
    try:
        doc = json.loads(path.read_text())
        return doc if isinstance(doc, dict) else {}
    except (OSError, ValueError):
        return {}


def runner_has_relays(runner: dict, *, proc: pathlib.Path = pathlib.Path("/proc")) -> bool:
    """Is any turn's relay (`--turn-host <attempt>`) of this runner alive, whatever its marker
    says? These live in the runner's own unit, so restarting it kills their turns. A turn run as
    its agent's own user has a unit of its own (and its attempt elsewhere) and is not counted."""
    turns = str(pathlib.Path(runner["home"]) / ".canopy-runner" / "turns") + "/"
    try:
        pids = [d for d in proc.iterdir() if d.name.isdigit()]
    except OSError:
        return False
    for d in pids:
        try:
            argv = (d / "cmdline").read_bytes().decode("utf-8", "replace").split("\0")
        except OSError:
            continue  # it ended between the listing and the read
        if "--turn-host" in argv and any(a.startswith(turns) for a in argv):
            return True
    return False


def runner_idle(runner: dict, *, now=time.time, proc: pathlib.Path = pathlib.Path("/proc")) -> bool:
    """No turn in flight on this runner: its in-flight marker says 0, or is stale
    (older than 120 s: its runner is not running its loop), AND no turn's relay is alive
    in its unit: an idle runner is restarted outright, which would kill it. A fresh marker
    that cannot be read is not idle: the next look, a minute later, decides."""
    if runner_has_relays(runner, proc=proc):
        return False
    marker = pathlib.Path(runner["home"]) / ".canopy-runner" / "in-flight"
    try:
        written = marker.stat().st_mtime
    except OSError:
        return True
    doc = _read_json(marker)
    try:
        return int(doc["count"]) == 0 or now() - float(doc["at"]) > 120
    except (KeyError, TypeError, ValueError):
        return now() - written > 120


def runner_hands_off(runner: dict, *, now=time.time, proc: pathlib.Path = pathlib.Path("/proc")) -> int:
    """The supervisor pid of a busy runner whose every turn a handoff carries (its daemon is
    supervised and pins none), or 0. Such a runner takes a box feature at once, the way it takes
    new code (`update_runner.sh`'s `hands_off`, which reads the same two files): its turns keep
    running and the next daemon starts with the rewritten env. A busy fleet member is idle
    rarely, so "only while idle" let a switch wait for hours. Anything unknown is 0: wait."""
    state = pathlib.Path(runner["home"]) / ".canopy-runner"
    doc = _read_json(state / "in-flight")
    sup = _read_json(state / SUPERVISOR_FILE.name)
    try:
        if (not doc or now() - float(doc.get("at") or 0) > 120 or not doc.get("handoff")
                or int(doc.get("pinned") or 0) != 0 or not sup.get("handoff")):
            return 0
        pid = int(sup.get("pid") or 0)
        if pid <= 0 or b"cloud_runner.py" not in (proc / str(pid) / "cmdline").read_bytes():
            return 0
        return pid
    except (OSError, ValueError, TypeError):
        return 0


def _install_unit_file(name: str, *, run, systemd: pathlib.Path | None = None) -> bool:
    """Write one of SYSTEMD_UNITS if it differs; True when it changed."""
    path = (systemd or SYSTEMD_DIR) / name
    text = SYSTEMD_UNITS[name]
    try:
        current = path.read_text()
    except OSError:
        current = ""
    if current == text:
        return False
    path.write_text(text)
    return True


def apply_egress(box: dict, runners: list[dict], *, boot: bool, run=subprocess.run, chown=os.chown,
                 etc: pathlib.Path | None = None, systemd: pathlib.Path | None = None,
                 fetch=None, idle=None, hand_off=None, kill=os.kill, broker_stale=None,
                 shared_stale=None, aws_stale=None) -> dict:
    """ROOT: bring the box to its egress plan (`--setup-runners` at boot, `--egress-sync`
    every minute). Allowlists apply at once; a runner's lock turning on or off rewrites
    its env and restarts it, only while it carries no turn (at boot nothing is
    running yet). A change of its box features alone also reaches a BUSY runner whose
    turns a handoff carries (`runner_hands_off`): its env is rewritten and its supervisor
    hands off, the turns running on. Returns {runner id: locked} as applied."""
    etc = etc or RUNNER_ETC
    state = _read_json(etc / EGRESS_STATE_FILE.name)
    said = (fetch or (lambda: fetch_box_egress(box.get("CANOPY_BASE_URL", ""))))()
    server = said if said is not None else (state.get("server") or {})
    plan = egress_plan(box, runners, server)
    applied = dict(state.get("applied") or {})
    # What canopy-web switched on for each runner (`box_for_runner`), as applied: a change is
    # applied like a lock change, only while the runner carries no turn.
    boxes = {r["id"]: box_for_runner(box, server.get(r["name"])) for r in runners}
    features = dict(state.get("features") or {})
    restart = []
    handoffs: list[tuple[dict, int]] = []
    for runner in runners:
        want = plan[runner["id"]]["locked"]
        feat = runner_feature_env(boxes[runner["id"]])
        if boot or runner["id"] not in applied:
            applied[runner["id"]] = want
            features[runner["id"]] = feat
        elif applied[runner["id"]] != want or features.get(runner["id"]) != feat:
            if (idle or runner_idle)(runner):
                applied[runner["id"]] = want
                features[runner["id"]] = feat
                restart.append(runner)
            elif applied[runner["id"]] == want and (pid := (hand_off or runner_hands_off)(runner)):
                # Only its features changed: they decide what NEW turns run with, so the
                # running ones are carried over unchanged. A lock change still waits for
                # idle: its rules would cut a running turn off.
                features[runner["id"]] = feat
                handoffs.append((runner, pid))
        _write_owned(egress_allow_file(runner["id"], etc), ("\n".join(plan[runner["id"]]["allow"]) + "\n").encode(),
                     uid=0, gid=0, mode=0o644, chown=chown)
    for runner in (runners if boot else restart + [r for r, _ in handoffs]):
        mine = {**box, **(features.get(runner["id"]) or {})}
        env = runner_env(runner, runners, mine, uid=runner["uid"], locked=applied[runner["id"]])
        _write_owned(etc / f"{runner['id']}.env", _env_text(env).encode(), uid=runner["uid"], gid=runner["gid"],
                     mode=0o600, chown=chown)
    config = {"runners": [{"id": u["id"], "port": egress_port(u["uid"]),
                         "allow_file": str(egress_allow_file(u["id"], etc))} for u in runners]}
    old_config = _read_json(etc / EGRESS_CONFIG_FILE.name)
    _write_owned(etc / EGRESS_CONFIG_FILE.name, json.dumps(config, indent=1).encode(), uid=0, gid=0,
                 mode=0o644, chown=chown)
    locked_ids = {uid for uid, on in applied.items() if on and uid in plan}
    if locked_ids:
        if run(["id", "-u", EGRESS_USER], capture_output=True).returncode != 0:
            res = run(["useradd", "--system", "--no-create-home", "--shell", "/usr/sbin/nologin",
                       "--comment", "canopy egress proxy", EGRESS_USER], capture_output=True)
            if res.returncode != 0:
                raise RuntimeError(f"useradd {EGRESS_USER} failed: {res.stderr!r}")
        if _install_unit_file("canopy-egress.service", run=run, systemd=systemd):
            run(["systemctl", "daemon-reload"], capture_output=True)
        run(["systemctl", "enable", "--now", "--no-block", "canopy-egress.service"], capture_output=True)
        if old_config.get("runners") != config["runners"]:
            run(["systemctl", "restart", "--no-block", "canopy-egress.service"], capture_output=True)
    # Rules after the proxy is asked up, and before any restarted runner starts
    # sending: a runner just locked never has a moment open.
    egress_rules(runners, locked=locked_ids, run=run)
    _sync_job_rules(bool(locked_ids), run)
    if not locked_ids:
        run(["systemctl", "disable", "--now", "canopy-egress.service"], capture_output=True)
    # The box-wide pieces a runner's features need, before a restarted runner looks for them.
    wide = dict(box)
    for feat in features.values():
        for flag in BOX_FEATURE_FLAGS.values():
            if str((feat or {}).get(flag) or "").strip():
                wide[flag] = "1"
    installed = {flag: str(wide.get(flag) or "") for flag in BOX_FEATURE_FLAGS.values()}
    if not boot and installed != (state.get("installed") or {}):
        install_shared_env(wide, run=run)
        install_turn_broker(wide, run=run)
    elif (not boot and str(wide.get("RUNNER_TURN_USERS") or "").strip()
          and (broker_stale or (lambda: turn_broker_stale(run=run)))()):
        # The box took new code without root's setup (a busy runner hands off): the broker
        # follows it now. Safe under running turns: each runs in a unit of its own, which a
        # broker restart does not touch, and a spawn it refuses meanwhile runs as the runner.
        _log("egress-sync: the turn broker is older than this box's code; reinstalling it")
        install_turn_broker(wide, run=run)
    if not boot and (aws_stale or (lambda: aws_broker_stale(run=run)))():
        # The same for the AWS broker, on every box. A restart costs only the request it interrupts.
        _log("egress-sync: the AWS broker is older than this box's code; reinstalling it")
        install_aws_broker(run=run)
    if (not boot and installed == (state.get("installed") or {}) and shared_env_on(wide)
            and (shared_stale or (lambda: shared_env_stale(run=run)))()):
        # The same for the shared toolchain. It builds a new generation beside the current one,
        # so a running turn keeps the tools it started with.
        _log("egress-sync: the shared toolchain's pins are older than this box's code; rebuilding it")
        install_shared_env(wide, run=run)
    if str(wide.get("RUNNER_TURN_USERS") or "").strip():
        # The box checks itself (turn_broker.py --self-check-due, a no-op unless due) and its
        # runners report what it found (`_turn_users_check`).
        run(["systemctl", "start", "--no-block", "canopy-turn-self-check.service"], capture_output=True)
    for runner in restart:
        _log(f"egress-sync: {runner['id']} {'locked' if applied[runner['id']] else 'unlocked'}, "
             f"features {features.get(runner['id'])}; idle, restarting it (in-flight marker: "
             f"{_read_json(pathlib.Path(runner['home']) / '.canopy-runner' / 'in-flight') or 'none'})")
        run(["systemctl", "restart", "--no-block", f"canopy-runner@{runner['id']}.service"], capture_output=True)
    for runner, pid in handoffs:
        _log(f"egress-sync: {runner['id']} busy, features {features.get(runner['id'])}; handing it off "
             f"(supervisor pid {pid}; its turns keep running)")
        try:
            kill(pid, signal.SIGHUP)
        except OSError as exc:
            # Gone between the read and now: its unit restarts it onto the rewritten env anyway.
            _log(f"egress-sync: {runner['id']}: could not signal its supervisor ({exc})")
    _write_owned(etc / EGRESS_STATE_FILE.name,
                 json.dumps({"server": server, "applied": applied, "features": features,
                             "installed": installed}, indent=1).encode(),
                 uid=0, gid=0, mode=0o600, chown=chown)
    return applied


def egress_sync_main() -> int:
    """`cloud_runner.py --egress-sync` (root, canopy-egress-sync.timer, every minute)."""
    box = read_env_file(BOX_ENV_FILE)
    runners = load_runners().get("runners") or []
    if not runners:
        return 0
    try:
        apply_egress(box, runners, boot=False)
    finally:
        heal_box()
    return 0


def _egress_refuse(writer, status: str) -> None:
    writer.write(f"HTTP/1.1 {status}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode())


async def _egress_pipe(reader, writer) -> None:
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except (OSError, ConnectionError):
        pass
    finally:
        with contextlib.suppress(Exception):
            writer.close()


def _egress_public(addr: str) -> bool:
    import ipaddress

    ip = ipaddress.ip_address(addr)
    return ip.is_global and not ip.is_multicast


async def _egress_handle(reader, writer, allow_file: pathlib.Path) -> None:
    """One client: `CONNECT host:443` to an allowed host that resolves to a public
    address is tunnelled; anything else gets a 4xx and is closed. Logs the host of
    a refusal, never content."""
    import asyncio

    try:
        line = await asyncio.wait_for(reader.readline(), 30)
        for _ in range(100):                       # headers: read and drop
            h = await asyncio.wait_for(reader.readline(), 30)
            if h in (b"\r\n", b"\n", b""):
                break
        parts = line.decode("latin-1").split()
        if len(parts) < 2 or parts[0].upper() != "CONNECT":
            _egress_refuse(writer, "405 Method Not Allowed")
            return
        host, _, port = parts[1].rpartition(":")
        host = host.strip("[]").lower()
        try:
            allow = [a for a in allow_file.read_text().split() if a]
        except OSError:
            allow = []
        if port != str(EGRESS_UPSTREAM_PORT) or not egress_host_allowed(host, allow):
            _log(f"egress: refused {host}:{port}")
            _egress_refuse(writer, "403 Forbidden")
            return
        loop = asyncio.get_running_loop()
        infos = await loop.getaddrinfo(host, EGRESS_UPSTREAM_PORT, type=socket.SOCK_STREAM)
        addrs = [i[4][0] for i in infos if _egress_public(i[4][0])]
        if not addrs:
            _log(f"egress: refused {host} (no public address)")
            _egress_refuse(writer, "403 Forbidden")
            return
        up_r, up_w = await asyncio.wait_for(
            asyncio.open_connection(addrs[0], EGRESS_UPSTREAM_PORT), 15)
        writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        await writer.drain()
        await asyncio.gather(_egress_pipe(reader, up_w), _egress_pipe(up_r, writer))
    except Exception:  # noqa: BLE001 — one client's failure is that client's
        with contextlib.suppress(Exception):
            _egress_refuse(writer, "502 Bad Gateway")
    finally:
        with contextlib.suppress(Exception):
            writer.close()


def egress_proxy_main(config_file: pathlib.Path | None = None) -> int:
    """`cloud_runner.py --egress-proxy`, as EGRESS_USER: one loopback listener per
    runner (`egress.json`: its port and allowlist file) until stopped. An allowlist is
    re-read per connection, so a change needs no restart; a runner added or removed
    restarts the proxy (`apply_egress`)."""
    import asyncio

    doc = _read_json(config_file or EGRESS_CONFIG_FILE)

    async def serve():
        servers = []
        for runner in doc.get("runners") or []:
            allow = pathlib.Path(runner["allow_file"])
            servers.append(await asyncio.start_server(
                lambda r, w, _allow=allow: _egress_handle(r, w, _allow), "127.0.0.1", int(runner["port"])))
            _log(f"egress proxy: {runner['id']} on 127.0.0.1:{runner['port']}, allowlist {allow}")
        if not servers:
            _log("egress proxy: no runners in egress.json; nothing to serve")
            return
        await asyncio.gather(*(srv.serve_forever() for srv in servers))

    asyncio.run(serve())
    return 0


def setup_runners(box: dict, *, run=subprocess.run, chown=os.chown, uid_of=None,
                etc: pathlib.Path | None = None, role_name: str = "") -> list[dict]:
    """ROOT, on every start (`cloud_runner.py --setup-runners`): make each runner's user,
    home, env file, gog secret and tmpfs root; write `runners.json` for the broker and
    `canopy-pair`; install the IMDS rule. Idempotent. Returns the runners, with uids."""
    import pwd

    etc = etc or RUNNER_ETC
    uid_of = uid_of or (lambda user: pwd.getpwnam(user))
    runners = parse_runners(box.get("RUNNERS", ""), workspace=box.get("RUNNER_WORKSPACE", ""),
                            box=box.get("RUNNER_NAME", ""))
    _mkdir_owned(etc, uid=0, gid=0, mode=0o755, chown=chown)
    for runner in runners:
        if run(["id", "-u", runner["user"]], capture_output=True).returncode != 0:
            res = run(["useradd", "--create-home", "--home-dir", runner["home"], "--shell", "/bin/bash",
                       "--comment", f"canopy runner {runner['id']}", runner["user"]],
                      capture_output=True)
            if res.returncode != 0:
                raise RuntimeError(f"useradd {runner['user']} failed: {res.stderr!r}")
        pw = uid_of(runner["user"])
        uid, gid = pw.pw_uid, pw.pw_gid
        runner["uid"], runner["gid"] = uid, gid
        home = pathlib.Path(runner["home"])
        _mkdir_owned(home, uid=uid, gid=gid, mode=0o700, chown=chown)
        for sub in ("work", "agents", ".canopy-runner"):
            _mkdir_owned(home / sub, uid=uid, gid=gid, mode=0o700, chown=chown)
        env = runner_env(runner, runners, box, uid=uid)
        _write_owned(etc / f"{runner['id']}.env", _env_text(env).encode(), uid=uid, gid=gid, mode=0o600,
                     chown=chown)
        secret = etc / f"{runner['id']}.gog-secret"
        if not secret.exists():
            # 32 random bytes, never rotated by a restart: every agent's gog keyring
            # password on this runner is derived from it (`gog_env`).
            _write_owned(secret, secrets.token_bytes(32), uid=uid, gid=gid, mode=0o400, chown=chown)
        else:
            os.chmod(secret, 0o400)
            chown(str(secret), uid, gid)
        root = pathlib.Path(env["CANOPY_TURN_ENV_ROOT"])
        _mkdir_owned(root.parent, uid=0, gid=0, mode=0o755, chown=chown)
        _mkdir_owned(root, uid=uid, gid=gid, mode=0o700, chown=chown)
        runner["kms_key"] = runner_kms_key(runner, box.get("RUNNER_NAME", ""), role_name) if role_name else ""
        runner["rsa_kms_key"] = (runner_rsa_kms_key(runner, box.get("RUNNER_NAME", ""), role_name)
                                 if role_name else "")
    doc = {"box": box.get("RUNNER_NAME", ""), "role_name": role_name, "runners": runners}
    _write_owned(etc / "runners.json", json.dumps(doc, indent=1).encode(), uid=0, gid=0, mode=0o644,
                 chown=chown)
    return runners


# ── The box's half of a plain job (Part 3): the user, its root, the network ──
#
# `canopy-job` runs a job's code, code that any repo's `main` may hold: it must not reach
# another agent's secrets. It is a system user with no login. Almost all of what keeps a job
# in is the sandboxed unit `job_broker.py` starts. What's here: the user, its root, the lock,
# and the rules below, in their own chain, by uid, for what the unit's IPAddressDeny can't say:
# the stub's other ports, the box's own addresses, and a lock arriving while a job runs. And if
# cgroup BPF ever isn't there, IPAddressDeny doesn't apply, and these still do.
JOB_CHAIN = "CANOPY-JOB"
#: systemd-resolved's stub, which is what /etc/resolv.conf names on the box's Ubuntu: a
#: lookup is a loopback connection, and a job's only one.
JOB_DNS_STUB = "127.0.0.53"


def job_rules(uid: int, *, locked: bool, run=subprocess.run) -> list[str]:
    """ROOT: the job user is refused the metadata address and all of loopback (the egress
    proxy's ports, anything a turn listens on, and the box's own addresses, which route over
    `lo`), bar the DNS stub. `locked`, because a runner on this box is locked: refused
    everything, DNS too, as `egress_rules` does for a runner: that chain names runners' uids
    and this user is not one, so without this a job would walk past the lock.

    Never flushed, since this runs every minute beside a running job: each rule is checked
    (`-C`) and added if missing, and the lock's rule goes first or comes out on its own.
    Raises when a rule can't go in. Returns the tools it wrote."""
    own = ["-m", "owner", "--uid-owner", str(uid)]
    done = []
    for tool, metadata in (("iptables", IMDS_V4), ("ip6tables", IMDS_V6)):
        if tool == "ip6tables" and not shutil.which(tool):
            continue

        def ipt(*args, _tool=tool):
            return run([_tool, *args], capture_output=True)

        def must(*args, _tool=tool):
            res = ipt(*args)
            if res.returncode != 0:
                raise RuntimeError(f"{_tool} {args[0]}: {res.stderr!r}")

        try:
            ipt("-N", JOB_CHAIN)      # exists already: harmless
            if ipt("-C", "OUTPUT", "-j", JOB_CHAIN).returncode != 0:
                must("-I", "OUTPUT", "1", "-j", JOB_CHAIN)
            lock = [JOB_CHAIN, *own, "-j", "REJECT"]
            has_lock = ipt("-C", *lock).returncode == 0
            if locked and not has_lock:
                must("-I", JOB_CHAIN, "1", *own, "-j", "REJECT")
            rules = [[*own, "-d", metadata, "-j", "REJECT"]]
            if tool == "iptables":
                rules += [[*own, "-o", "lo", "-d", JOB_DNS_STUB, "-p", proto, "--dport", "53", "-j", "RETURN"]
                          for proto in ("udp", "tcp")]
            rules += [[*own, "-o", "lo", "-j", "REJECT"]]
            for rule in rules:
                if ipt("-C", JOB_CHAIN, *rule).returncode != 0:
                    must("-A", JOB_CHAIN, *rule)
            if has_lock and not locked:
                must("-D", *lock)
        except OSError as exc:
            raise RuntimeError(f"cannot install the job rules: {exc}") from exc
        done.append(tool)
    return done


def setup_jobs(box: dict, *, locked: bool, run=subprocess.run, chown=os.chown, uid_of=None,
               root: pathlib.Path | None = None, lock: pathlib.Path | None = None) -> bool:
    """ROOT, on every start (`--setup-runners`): the job user, its jobs root (0700), the lock
    and the network rules. A sensitive-data box gets none of it, and a False here means the
    caller doesn't start the broker, so a box that isn't closed can't run a job. Idempotent.
    Never raises: a box that can't run jobs still runs turns."""
    import pwd  # noqa: PLC0415

    root = root or JOBS_ROOT
    lock = lock or JOB_LOCK_FILE
    if str(box.get("RUNNER_DATA_MODE", "")).strip():
        return False
    try:
        if run(["id", "-u", JOB_USER], capture_output=True).returncode != 0:
            # No home: a jobs-root home would let a planted user-site run in the next helper.
            res = run(["useradd", "--system", "--no-create-home", "--home-dir", "/nonexistent",
                       "--shell", "/usr/sbin/nologin", "--comment", "canopy plain jobs", JOB_USER],
                      capture_output=True)
            if res.returncode != 0:
                raise RuntimeError(f"useradd {JOB_USER} failed: {res.stderr!r}")
        pw = (uid_of or pwd.getpwnam)(JOB_USER)
        if getattr(pw, "pw_dir", "/nonexistent") != "/nonexistent":
            res = run(["usermod", "--home", "/nonexistent", JOB_USER], capture_output=True)
            if res.returncode != 0:
                raise RuntimeError(f"usermod {JOB_USER} failed: {res.stderr!r}")
        # Root's, not the job user's: a unit is only ever given its own folder inside it.
        _mkdir_owned(root, uid=0, gid=0, mode=0o700, chown=chown)
        if not lock.exists():   # never replaced: a held flock is on the inode
            _write_owned(lock, b"", uid=0, gid=0, mode=0o644, chown=chown)
        job_rules(pw.pw_uid, locked=locked, run=run)
    except Exception as exc:  # noqa: BLE001
        _log(f"setup-runners: this box won't run jobs: {exc}")
        return False
    return True


def _sync_job_rules(locked: bool, run=subprocess.run) -> None:
    """ROOT, every minute (`apply_egress`): carry a lock to the job user the moment it is
    applied to a runner. On a box without that user, nothing."""
    import pwd  # noqa: PLC0415

    try:
        uid = pwd.getpwnam(JOB_USER).pw_uid
    except KeyError:
        return
    try:
        job_rules(uid, locked=locked, run=run)
    except RuntimeError as exc:
        _log(f"egress-sync: could not apply the job rules: {exc}")


def load_runners(path: pathlib.Path | None = None) -> dict:
    return _read_json(path or RUNNERS_FILE)


def _role_name() -> str:
    """The instance role's NAME (root only: IMDS is closed to runners)."""
    try:
        token = _imds("/latest/api/token", put=True, headers={"X-aws-ec2-metadata-token-ttl-seconds": "300"})
        names = _imds("/latest/meta-data/iam/security-credentials/", token=token).split()
        return names[0] if names else ""
    except Exception:  # noqa: BLE001
        return ""


def _as_runner(runner: dict, argv: list[str], *, run=subprocess.run, env: dict | None = None,
             timeout: float = 300) -> subprocess.CompletedProcess:
    """Run `argv` AS the runner's user, in its environment (`runuser`, root only)."""
    base = read_env_file(RUNNER_ETC / f"{runner['id']}.env")
    pairs = [f"{k}={v}" for k, v in {**base, **(env or {})}.items()]
    return run(["runuser", "-u", runner["user"], "--", "env", "-i", *pairs, *argv],
               capture_output=True, text=True, timeout=timeout)


#: How a runner gets the canopy CLI before it is paired. canopy is a public repo, so
#: this needs no token — which is what lets a fresh box make its keys at all.
CANOPY_CLI_URL = os.environ.get("CANOPY_PLUGIN_URL", "https://github.com/dimagi-internal/canopy.git")
_ENSURE_CLI = (
    'command -v uv >/dev/null 2>&1 || curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null 2>&1; '
    'command -v canopy >/dev/null 2>&1 || "$HOME/.local/bin/uv" tool install --force "git+$CANOPY_CLI_URL" '
    '>/dev/null 2>&1; command -v canopy')


def _runner_keys(runner: dict, *, run=subprocess.run) -> dict:
    """The runner's PUBLIC keys, made by the canopy CLI as the runner's user: its software signing
    key (`--public-jwk --kind software`) and its broker-held ECDH key (`--ecdh-jwk`).
    `{public_jwk, jkt, ecdh_public_jwk?}`; raises RuntimeError without a signing key."""
    res = _as_runner(runner, ["bash", "-c", _ENSURE_CLI], run=run, env={"CANOPY_CLI_URL": CANOPY_CLI_URL},
                   timeout=900)
    if res.returncode != 0:
        raise RuntimeError(f"{runner['id']}: no canopy CLI ({(res.stderr or '').strip()[-200:]})")
    out: dict = {}
    res = _as_runner(runner, ["canopy", "vault", "device", "--public-jwk", "--kind", "software"], run=run)
    try:
        doc = json.loads((res.stdout or "").strip().splitlines()[-1])
        out["public_jwk"], out["jkt"] = doc["jwk"], str(doc.get("jkt") or "")
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"{runner['id']}: canopy made no signing key "
                           f"({(res.stderr or res.stdout or '').strip()[-200:]})") from exc
    res = _as_runner(runner, ["canopy", "vault", "device", "--ecdh-jwk", "--kind", "software"], run=run)
    try:
        doc = json.loads((res.stdout or "").strip().splitlines()[-1])
        if set(doc["jwk"]) == {"kty", "crv", "x", "y"}:
            out["ecdh_public_jwk"] = doc["jwk"]
    except Exception:  # noqa: BLE001 — no ECDH key yet (no KMS key for this runner): it waits
        _log(f"pair-runners: {runner['id']} has no ECDH key from the broker yet — its zero-knowledge "
             "agents wait until its <stack>-ecdh key exists")
    return out


def _runner_state(runner: dict) -> dict:
    try:
        return json.loads((pathlib.Path(runner["home"]) / ".canopy-cloud-runner.json").read_text())
    except (OSError, ValueError):
        return {}


def pair_runners_payload(box: str, runners: list[dict], keys: dict, proof: str,
                       runner_envs: dict | None = None) -> dict:
    """The ONE pair-by-role body for every runner (spec §2): the box's name, one role
    proof, and each runner's name, public keys and declared capabilities."""
    out = []
    for runner in runners:
        k = keys[runner["id"]]
        renv = (runner_envs or {}).get(runner["id"]) or read_env_file(RUNNER_ETC / f"{runner['id']}.env")
        caps: dict = {}
        if renv.get("RUNNER_SESSIONS", "1").strip().lower() not in ("0", "false", "no", ""):
            caps["sessions"] = True
        if runner["kind"] == "agent":
            caps["serves"] = {"kind": "agent", "slug": runner["slug"]}
        entry = {"name": runner["name"], "public_jwk": k["public_jwk"], "host": runner["name"],
                 "capabilities": caps}
        if k.get("ecdh_public_jwk"):
            entry["ecdh_public_jwk"], entry["ecdh_store"] = k["ecdh_public_jwk"], "kms-broker"
        out.append(entry)
    return {"name": box, "kind": "cloud", "proof": proof, "runners": out}


def write_runner_states(runners: list[dict], reply: dict, keys: dict, *, run=subprocess.run,
                      chown=os.chown) -> None:
    """Each runner's state file (owned by its user), and canopy's record that its key is
    registered (`canopy vault device --registered`), so its DPoP proofs are sent."""
    ids, key_ids = reply.get("runners") or {}, reply.get("device_keys") or {}
    for runner in runners:
        rid = ids.get(runner["name"])
        if not rid:
            continue
        state = {"runner_id": rid, "paired_by": "invitation", "instance": runner["id"],
                 "jkt": keys[runner["id"]].get("jkt", "")}
        _write_owned(pathlib.Path(runner["home"]) / ".canopy-cloud-runner.json",
                     json.dumps(state).encode(), uid=runner.get("uid", 0), gid=runner.get("gid", 0),
                     mode=0o600, chown=chown)
        if key_ids.get(runner["name"]):
            _as_runner(runner, ["canopy", "vault", "device", "--registered", str(key_ids[runner["name"]]),
                            "--runner", str(rid), "--status", "active"], run=run)


#: How often a fleet member asks again for its runners whose workspace tree is not
#: approved yet (`waiting` in the pair-by-role reply). Approval is a person's act, so
#: minutes, not the claim's seconds.
TREE_WAIT_SECONDS = int(os.environ.get("CANOPY_TREE_WAIT_SECONDS", "300"))


def pair_runners_main(*, run=subprocess.run, post=None, sleep=time.sleep, chown=os.chown) -> int:
    """ROOT (`canopy-pair.service`, `cloud_runner.py --pair-runners`): one `pair-by-role`
    call for every runner on the box, under the box's ONE approved invitation. Runners
    already paired with the keys they hold are left alone; a replaced instance (new
    keys, same role and names) re-attaches and keeps its runner ids.

    A fleet member's runner for a workspace tree a person of that tree has not approved
    yet comes back `waiting`: the others are paired (and run), and it is asked for
    again every TREE_WAIT_SECONDS until it is."""
    doc = load_runners()
    runners = doc.get("runners") or []
    box = doc.get("box") or RUNNER_NAME
    if not runners:
        _log("pair-runners: no runners.json — run --setup-runners first")
        return 1
    keys = {u["id"]: _runner_keys(u, run=run) for u in runners}
    if all(_runner_state(u).get("runner_id") and _runner_state(u).get("jkt") == keys[u["id"]]["jkt"]
           for u in runners):
        _log("pair-runners: every runner is paired with the key it holds — nothing to do")
        return 0
    url = BASE_URL + PAIR_BY_ROLE_PATH
    post = post or _post_unauthenticated
    while not _stop:
        creds = _aws_instance_credentials()
        if not creds:
            _log("pair-runners: no instance role (this must run as root on the EC2 box)")
            return 1
        status, reply = post(url, pair_runners_payload(box, runners, keys, aws_proof(url, creds=creds)))
        if status in (200, 201) and isinstance(reply, dict) and reply.get("runners"):
            write_runner_states(runners, reply, keys, run=run, chown=chown)
            _log(f"pair-runners: {'paired' if status == 201 else 're-attached'} "
                 + ", ".join(f"{n}={r}" for n, r in reply["runners"].items()))
            waiting = [str(n) for n in (reply.get("waiting") or []) if n]
            if not waiting:
                return 0
            _log(f"pair-runners: {', '.join(waiting)} wait for their workspace tree's approval; "
                 f"asking again in {TREE_WAIT_SECONDS}s")
            sleep(TREE_WAIT_SECONDS)
            continue
        if status == 202:
            _log(f"pair-runners: waiting for the invitation for {box} to be approved")
        else:
            _log(f"pair-runners: HTTP {status} — no approved invitation lists these runners yet "
                 f"(./up.sh --runners …); asking again in {POLL_SECONDS}s")
        sleep(POLL_SECONDS)
    return 1


# ── systemd for a machine running several runners (`cloud_runner.py --install-runners`, root) ─────
#
# The runner files live HERE, not in runner.cfn.yaml's UserData: UserData is capped at
# 16 KB, and cloud-init writes it only on an instance's first boot — so a box built
# before several runners could never be moved in place. `--install-runners` is the one
# path for both: cloud-init runs it on a new box, and an operator runs it (with
# Jonathan's approval) to move a live box to several runners (runner/ec2/README.md
# "Moving a machine to several runners").
SYSTEMD_DIR = pathlib.Path(os.environ.get("CANOPY_SYSTEMD_DIR", "/etc/systemd/system"))
RUNNER_PY = "/opt/canopy-runner/cloud_runner.py"

SYSTEMD_UNITS = {
    # Every start: re-read the stack's parameters, then (re)make every runner's user,
    # files and secrets and the IMDS rule — iptables does not survive a reboot.
    "canopy-runners.service": f"""[Unit]
Description=Canopy runners: users, env files, secrets, the IMDS and egress rules
After=network-online.target
Wants=network-online.target
[Service]
Type=oneshot
RemainAfterExit=yes
ExecStart=/usr/local/bin/canopy-fetch-env
ExecStart=/usr/bin/python3 {RUNNER_PY} --setup-runners
[Install]
WantedBy=multi-user.target
""",
    "canopy-kms-broker.service": """[Unit]
Description=Canopy KMS broker: each runner's zero-knowledge ECDH key, for that runner only
After=canopy-runners.service
Requires=canopy-runners.service
[Service]
Type=simple
ExecStart=/usr/bin/python3 /opt/canopy-runner/kms_broker.py
Restart=always
RestartSec=5
[Install]
WantedBy=multi-user.target
""",
    # Pairs every runner in ONE pair-by-role call; waits for the invitation's approval.
    "canopy-pair.service": f"""[Unit]
Description=Canopy pairing: every runner on this machine, one approval
After=canopy-kms-broker.service network-online.target
Requires=canopy-runners.service
[Service]
Type=oneshot
RemainAfterExit=yes
TimeoutStartSec=infinity
EnvironmentFile=-/etc/canopy-runner/box.env
ExecStart=/usr/bin/python3 {RUNNER_PY} --pair-runners
Restart=on-failure
RestartSec=30
[Install]
WantedBy=multi-user.target
""",
    # The egress proxy (`RUNNER_EGRESS=locked`): the only way out for a runner. Its own
    # user, outside CANOPY-EGRESS; loopback only; no home, nothing writable.
    "canopy-egress.service": f"""[Unit]
Description=Canopy egress proxy: the only way out for a runner when egress is locked
After=network-online.target
Wants=network-online.target
[Service]
Type=simple
User=canopy-egress
ExecStart=/usr/bin/python3 {RUNNER_PY} --egress-proxy
Restart=always
RestartSec=2
NoNewPrivileges=yes
PrivateTmp=yes
ProtectSystem=strict
ProtectHome=yes
[Install]
WantedBy=multi-user.target
""",
    # Root, every minute: read the egress lock people set in canopy-web (by the
    # box's instance role) and apply it (`apply_egress`).
    "canopy-egress-sync.service": f"""[Unit]
Description=Canopy egress sync: apply the egress lock set in canopy-web
After=network-online.target canopy-runners.service
[Service]
Type=oneshot
User=root
ExecStart=/usr/bin/python3 {RUNNER_PY} --egress-sync
""",
    "canopy-egress-sync.timer": """[Unit]
Description=Apply canopy-web's egress lock every minute
[Timer]
OnBootSec=2min
OnUnitActiveSec=1min
AccuracySec=10s
[Install]
WantedBy=timers.target
""",
    # Root, every minute, on a FLEET member only (`fleet_ready_main`): complete the
    # group's launch lifecycle hook once every runner has bootstrapped this boot.
    "canopy-fleet-ready.service": f"""[Unit]
Description=Canopy fleet member: tell the group this box is ready
After=network-online.target canopy-runners.service
[Service]
Type=oneshot
User=root
ExecStart=/usr/bin/python3 {RUNNER_PY} --fleet-ready
""",
    "canopy-fleet-ready.timer": """[Unit]
Description=Tell the fleet's group when this box has bootstrapped
[Timer]
OnBootSec=1min
OnUnitActiveSec=1min
AccuracySec=10s
[Install]
WantedBy=timers.target
""",
    # One runner per `%i`, as its own user (`cu-%i`). No sudo, no instance role (IMDS is
    # root's), its own /tmp.
    "canopy-runner@.service": f"""[Unit]
Description=Canopy runner for %i
After=network-online.target canopy-runners.service canopy-kms-broker.service canopy-egress.service canopy-job-broker.service
Wants=network-online.target
Requires=canopy-runners.service
[Service]
Type=simple
User=cu-%i
EnvironmentFile=/etc/canopy-runner/%i.env
WorkingDirectory=/home/cu-%i
ExecStart=/usr/bin/python3 {RUNNER_PY}
Restart=on-failure
RestartSec=10
OOMPolicy=continue
NoNewPrivileges=yes
PrivateTmp=yes
[Install]
WantedBy=multi-user.target
""",
    # A runner of the machine asking for the updater now (`_request_update`): it has no sudo.
    # The updater takes the request when it starts, so this fires once per ask.
    "canopy-runner-update.path": """[Unit]
Description=Run the canopy runner updater when a runner on this machine asks
[Path]
PathExistsGlob=/home/cu-*/.canopy-runner/update-requested
Unit=canopy-runner-update.service
[Install]
WantedBy=paths.target
""",
    # The auto-updater, as ROOT on a machine of several runners: one install, every
    # runner restarted.
    "canopy-runner-update.service": """[Unit]
Description=Canopy cloud runner auto-update (every runner on this machine)
[Service]
Type=oneshot
User=root
Environment=HOME=/root
Environment=RUNNERS_FILE=/etc/canopy-runner/runners.json
Environment=PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
ExecStart=/usr/local/bin/canopy-runner-update
""",
}


def _git_root(*args: str, run=subprocess.run) -> subprocess.CompletedProcess:
    return run(["git", "-c", "safe.directory=*", "-C", CANOPY_WEB_REPO_DIR, *args],
               capture_output=True, text=True, timeout=300)


def _broker_refs(run) -> list[str]:
    """Where a broker's bytes come from: this runner's sha when main contains it,
    then origin/main. A sha main does not contain is never read (`_commit_on_main`)."""
    sha = build_info().get("sha") or ""
    if sha and _commit_on_main(lambda *a: _git_root(*a, run=run), sha):
        return [sha, MAIN_REF]
    if sha:
        _log(f"broker: {sha[:12]} is not on canopy-web's main; using origin/main")
    return [MAIN_REF]


def install_broker(*, run=subprocess.run) -> bool:
    """`/opt/canopy-runner/kms_broker.py` at the sha this runner was installed from
    (build-info), from the root-owned canopy-web clone (a public repo: no token)."""
    target = RUNNER_HOME / "kms_broker.py"
    repo = pathlib.Path(CANOPY_WEB_REPO_DIR)
    if not (repo / ".git").is_dir():
        res = run(["git", "clone", "--quiet", CANOPY_WEB_REPO_URL, str(repo)], capture_output=True,
                  text=True, timeout=600)
        if res.returncode != 0:
            _log(f"warn: could not clone {CANOPY_WEB_REPO_URL} to {repo} "
                 f"({(res.stderr or '').strip()[-200:] or res.returncode}); `heal_box` retries")
    _git_root("fetch", "--quiet", "origin", MAIN_REFSPEC, run=run)
    for ref in _broker_refs(run):
        res = _git_root("show", f"{ref}:runner/ec2/kms_broker.py", run=run)
        if res.returncode == 0 and res.stdout.strip():
            target.write_text(res.stdout)
            os.chmod(target, 0o755)
            return True
    return False


# ── root repairs what first boot set up only once ────────────────────────────────
#
# cloud-init runs ONCE per instance. Three things a box of runners needs are made there
# and nowhere else: root's canopy-web clone (the auto-updater's shim reads
# update_runner.sh from it), kms_broker.py from that clone, and the broker running. A
# first boot that lost any of them — a clone that failed once, a warm-pool spare stopped
# before it finished — left a box that never updated and could never open a vault copy
# (its ECDH key IS the broker), while it reported only "holds no copy of the key". So
# root checks them every minute (`egress_sync_main`), repairs what is missing (a clone at
# most every BOX_HEAL_RETRY_SECONDS), and writes what it found to BOX_HEAL_FILE, which
# every runner reports as its `box` check.

BOX_HEAL_FILE = pathlib.Path(os.environ.get("CANOPY_BOX_HEAL_FILE", str(RUNNER_HOME / "box-heal.json")))
BOX_HEAL_RETRY_SECONDS = int(os.environ.get("CANOPY_BOX_HEAL_RETRY_SECONDS", "900"))
KMS_BROKER_UNIT = "canopy-kms-broker.service"
#: The updater runs every 30 minutes (canopy-runner-update.timer, first 30 min after boot);
#: no decision for this long after boot means it is not running at all.
UPDATER_SILENT_SECONDS = int(os.environ.get("CANOPY_UPDATER_SILENT_SECONDS", str(2 * 3600)))


def _updater_clone_ok(run) -> bool:
    """Root's clone holds what the updater's shim runs: origin/main's update_runner.sh."""
    if not (pathlib.Path(CANOPY_WEB_REPO_DIR) / ".git").is_dir():
        return False
    return _git_root("cat-file", "-e", f"{MAIN_REF}:runner/ec2/update_runner.sh", run=run).returncode == 0


def _reclone(run) -> str:
    """Clone canopy-web beside root's clone, then swap it in: '' or why not. The broken
    one is never touched until a good one exists."""
    repo = pathlib.Path(CANOPY_WEB_REPO_DIR)
    fresh, old = repo.with_name(repo.name + ".heal"), repo.with_name(repo.name + ".broken")
    shutil.rmtree(fresh, ignore_errors=True)
    res = run(["git", "clone", "--quiet", CANOPY_WEB_REPO_URL, str(fresh)], capture_output=True,
              text=True, timeout=600)
    if res.returncode != 0 or not (fresh / ".git").is_dir():
        shutil.rmtree(fresh, ignore_errors=True)
        return f"git clone failed ({(res.stderr or '').strip()[-200:] or res.returncode})"
    shutil.rmtree(old, ignore_errors=True)
    if repo.exists():
        repo.rename(old)
    fresh.rename(repo)
    shutil.rmtree(old, ignore_errors=True)
    run(["chown", "-R", "root:root", str(repo)], capture_output=True)
    run(["chmod", "-R", "go+rX,go-w", str(repo)], capture_output=True)
    return ""


def _unit(verb: str, unit: str, run) -> bool:
    return run(["systemctl", verb, "--quiet", unit], capture_output=True).returncode == 0


def _boot_age(uptime: pathlib.Path = pathlib.Path("/proc/uptime")) -> float:
    try:
        return float(uptime.read_text().split()[0])
    except (OSError, ValueError, IndexError):
        return 0.0


def heal_box(*, run=subprocess.run, now: float | None = None, boot_age: float | None = None) -> dict:
    """ROOT, every minute: repair the once-only first-boot pieces (above) and record
    `{at, tried_at, problems, fixed}` in BOX_HEAL_FILE. Never raises."""
    now = time.time() if now is None else now
    prev = _read_json(BOX_HEAL_FILE) or {}
    due = now - float(prev.get("tried_at") or 0) >= BOX_HEAL_RETRY_SECONDS
    problems: list[str] = []
    fixed: list[str] = []
    tried = False
    try:
        if not _updater_clone_ok(run):
            if due:
                tried = True
                why = _reclone(run)
                if not why and _updater_clone_ok(run):
                    fixed.append(f"re-cloned {CANOPY_WEB_REPO_DIR} (the auto-updater had nothing to run)")
                else:
                    problems.append(f"{CANOPY_WEB_REPO_DIR} is not a usable clone, so this box never "
                                    f"updates: {why or 'update_runner.sh still missing'}")
            else:
                problems.append(f"{CANOPY_WEB_REPO_DIR} is not a usable clone, so this box never updates "
                                "(retrying)")
        broker = RUNNER_HOME / "kms_broker.py"
        if _unit("is-enabled", KMS_BROKER_UNIT, run):
            if not broker.is_file() and due:
                tried = True
                if install_broker(run=run):
                    fixed.append("installed kms_broker.py")
            if not broker.is_file():
                problems.append("kms_broker.py is missing: no runner on this box can open a vault copy")
            elif not _unit("is-active", KMS_BROKER_UNIT, run):
                if due:
                    tried = True
                    run(["systemctl", "restart", KMS_BROKER_UNIT], capture_output=True)
                if _unit("is-active", KMS_BROKER_UNIT, run):
                    fixed.append(f"restarted {KMS_BROKER_UNIT}")
                else:
                    problems.append(f"{KMS_BROKER_UNIT} is not running: no runner on this box can open "
                                    "a vault copy (journalctl -u canopy-kms-broker)")
        age = _boot_age() if boot_age is None else boot_age
        decided = float((_read_json(UPDATE_DECISION_FILE) or {}).get("at") or 0)
        if age > UPDATER_SILENT_SECONDS and now - decided > UPDATER_SILENT_SECONDS:
            last = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(decided)) if decided else "never"
            problems.append(f"the auto-updater has not decided anything for over "
                            f"{UPDATER_SILENT_SECONDS // 3600}h (last: {last}); "
                            "systemctl status canopy-runner-update.timer")
    except Exception as exc:  # noqa: BLE001 — a repair pass must never cost the egress sync
        problems.append(f"the repair pass failed: {type(exc).__name__}: {str(exc)[:200]}")
    report = {"at": now, "tried_at": now if tried else float(prev.get("tried_at") or 0),
              "problems": problems, "fixed": fixed or list(prev.get("fixed") or [])[-3:]}
    try:
        tmp = BOX_HEAL_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(report, sort_keys=True))
        os.chmod(tmp, 0o644)
        tmp.replace(BOX_HEAL_FILE)
    except OSError as exc:
        _log(f"warn: could not write {BOX_HEAL_FILE}: {exc}")
    for line in problems:
        _log(f"box: {line}")
    for line in fixed:
        _log(f"box: {line}")
    return report



#: Where the job broker lives. Its own directory, like the AWS broker's.
JOB_BROKER_DIR = RUNNER_HOME / "job-broker"


def install_job_broker(*, run=subprocess.run) -> bool:
    """ROOT: `runner/ec2/job_broker.py` at this runner's sha into JOB_BROKER_DIR, then
    `job_broker.py --install` (its own unit). `job_self_check.sh` goes beside it from the same
    sha, for an operator to run as root. Never raises: a box without it just reports no
    jobs."""
    try:
        if not (pathlib.Path(CANOPY_WEB_REPO_DIR) / ".git").is_dir():
            return False
        for ref in _broker_refs(run):
            got = _git_root("show", f"{ref}:runner/ec2/job_broker.py", run=run)
            if got.returncode == 0 and got.stdout.strip():
                JOB_BROKER_DIR.mkdir(mode=0o755, exist_ok=True)
                (JOB_BROKER_DIR / "job_broker.py").write_text(got.stdout)
                os.chmod(JOB_BROKER_DIR / "job_broker.py", 0o755)
                check = _git_root("show", f"{ref}:runner/ec2/job_self_check.sh", run=run)
                if check.returncode == 0 and check.stdout.strip():
                    (JOB_BROKER_DIR / "job_self_check.sh").write_text(check.stdout)
                    os.chmod(JOB_BROKER_DIR / "job_self_check.sh", 0o755)
                else:
                    _log(f"job broker: {ref} has no job_self_check.sh")
                res = run(["/usr/bin/python3", str(JOB_BROKER_DIR / "job_broker.py"), "--install"],
                          capture_output=True, text=True, timeout=120)
                return res.returncode == 0
    except Exception as exc:  # noqa: BLE001 — never block a box's setup on the broker
        _log(f"job broker: not installed ({exc})")
    return False


#: Where the turn broker lives (turn_broker.py): each agent's turns run as a user of its own.
TURN_BROKER_DIR = RUNNER_HOME / "turn-broker"


def install_turn_broker(box: dict, *, run=subprocess.run) -> bool:
    """ROOT: `runner/ec2/turn_broker.py` at this runner's sha into TURN_BROKER_DIR, then its
    `--install`, only on a box whose env turns it on (RUNNER_TURN_USERS=1). Off, its unit is
    stopped. Never raises: a box without it runs every turn as its runner, as before."""
    try:
        if str(box.get("RUNNER_TURN_USERS") or "").strip().lower() in ("", "0", "false", "no"):
            run(["systemctl", "disable", "--now", "canopy-turn-broker.service"], capture_output=True)
            return False
        if not (pathlib.Path(CANOPY_WEB_REPO_DIR) / ".git").is_dir():
            return False
        for ref in _broker_refs(run):
            got = _git_root("show", f"{ref}:runner/ec2/turn_broker.py", run=run)
            if got.returncode == 0 and got.stdout.strip():
                TURN_BROKER_DIR.mkdir(mode=0o755, exist_ok=True)
                (TURN_BROKER_DIR / "turn_broker.py").write_text(got.stdout)
                os.chmod(TURN_BROKER_DIR / "turn_broker.py", 0o755)
                # What it reads the box's shared toolchain with, and trims a turn user's caches
                # with, from the same sha (or none).
                for name in ("shared_env.py", "prune_caches.py"):
                    part = _git_root("show", f"{ref}:runner/ec2/{name}", run=run)
                    if part.returncode == 0 and part.stdout.strip():
                        (TURN_BROKER_DIR / name).write_text(part.stdout)
                        os.chmod(TURN_BROKER_DIR / name, 0o644)
                res = run(["/usr/bin/python3", str(TURN_BROKER_DIR / "turn_broker.py"), "--install"],
                          capture_output=True, text=True, timeout=120)
                return res.returncode == 0
    except Exception as exc:  # noqa: BLE001 — never block a box's setup on the broker
        _log(f"turn broker: not installed ({exc})")
    return False


def turn_broker_stale(*, run=subprocess.run) -> bool:
    """Is the installed turn broker other than the one at this box's code (`_broker_refs`)?
    Root's setup installs it, and on a box of several runners that setup waits for EVERY runner
    to be idle (`update_runner.sh`), while a busy runner takes new code by handoff: the broker,
    and the self check it runs, stayed on old code under new runners. False when it is not
    installed (`install_turn_broker` decides that) or nothing can be read."""
    try:
        have = (TURN_BROKER_DIR / "turn_broker.py").read_text()
    except OSError:
        return False
    try:
        for ref in _broker_refs(run):
            got = _git_root("show", f"{ref}:runner/ec2/turn_broker.py", run=run)
            if got.returncode == 0 and got.stdout.strip():
                return got.stdout != have
    except Exception:  # noqa: BLE001 — unknown: leave it as it is
        pass
    return False


#: The box's shared toolchain (`shared_env.py`): one root-owned, read-only copy of the
#: tools every runner and turn user needs, instead of one in every home. Off unless the
#: box's env says RUNNER_SHARED_ENV=1.
SHARED_ENV_PREFIX = pathlib.Path(os.environ.get("CANOPY_SHARED_PREFIX", "/opt/canopy-shared"))
SHARED_ENV_DIR = RUNNER_HOME / "shared-env"
_ADAPTER_PIN = re.compile(r'^ADAPTER_VERSION = "([0-9][0-9A-Za-z.+-]*)"', re.M)


def shared_env_on(box: dict) -> bool:
    return str(box.get("RUNNER_SHARED_ENV") or "").strip().lower() not in ("", "0", "false", "no")


#: What a runner administrator may switch on for ONE runner of a box from canopy-web
#: (`Runner.box_features`, read by root with the egress answer, `fetch_box_egress`): the box.env
#: flag each sets. canopy-web can only switch them on: the box's own box.env stands, and a
#: sensitive-data box takes none of them. So turning one on for one runner of a fleet member
#: needs no shell on the box (agents have none: the fleet's IAM guardrail).
BOX_FEATURE_FLAGS = {"shared_env": "RUNNER_SHARED_ENV", "turn_users": "RUNNER_TURN_USERS"}
_FEATURE_AGENT = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")


def box_for_runner(box: dict, said: dict | None) -> dict:
    """box.env as it stands for one runner, with what canopy-web switched on for it."""
    out = dict(box)
    if str(box.get("RUNNER_DATA_MODE", "")).strip():
        return out
    features = (said or {}).get("features") or {}
    if not isinstance(features, dict):
        return out
    for key, flag in BOX_FEATURE_FLAGS.items():
        if features.get(key) is True:
            out[flag] = "1"
    agents = features.get("turn_users_agents")
    if (features.get("turn_users") is True and isinstance(agents, list)
            and not str(box.get("RUNNER_TURN_USERS_AGENTS") or "").strip()):
        out["RUNNER_TURN_USERS_AGENTS"] = ",".join(a for a in agents if isinstance(a, str)
                                                   and _FEATURE_AGENT.fullmatch(a))
    return out


def runner_feature_env(box: dict) -> dict:
    """The part of a runner's box that the features decide: what a change restarts it for."""
    return {flag: str(box.get(flag) or "") for flag in (*BOX_FEATURE_FLAGS.values(), "RUNNER_TURN_USERS_AGENTS")}



def _shared_env_files(run) -> dict[str, str] | None:
    """What SHARED_ENV_DIR holds at this box's code (`_broker_refs`): the script, and the pins
    it builds from. None when they cannot be read."""
    for ref in _broker_refs(run):
        got = _git_root("show", f"{ref}:runner/ec2/shared_env.py", run=run)
        client = _git_root("show", f"{ref}:runner/canopy_acp/canopy_acp/client.py", run=run)
        pin = _ADAPTER_PIN.search(client.stdout or "") if client.returncode == 0 else None
        if got.returncode != 0 or not got.stdout.strip() or pin is None:
            continue
        conf = {"adapter_version": pin.group(1)}
        # A Claude Code hold (versions.json `claude_code.hold`): the rollback for a bad release.
        pins = _git_root("show", f"{ref}:runner/packaging/versions.json", run=run)
        try:
            hold = (json.loads(pins.stdout).get("claude_code") or {}).get("hold") if pins.returncode == 0 else ""
        except ValueError:
            hold = ""
        if hold:
            conf["claude_code_hold"] = str(hold)
        return {"shared_env.py": got.stdout, "shared_env.json": json.dumps(conf) + "\n"}
    return None


def shared_env_stale(*, run=subprocess.run) -> bool:
    """Are the installed shared-toolchain files other than this box's code's? As
    `turn_broker_stale`: root's setup writes them, and a busy box takes new code without it, so
    a new adapter pin never reached the toolchain. False when not installed or unreadable."""
    try:
        have = {n: (SHARED_ENV_DIR / n).read_text() for n in ("shared_env.py", "shared_env.json")}
        want = _shared_env_files(run)
    except Exception:  # noqa: BLE001 — unknown: leave it as it is
        return False
    return want is not None and want != have


def install_shared_env(box: dict, *, run=subprocess.run) -> bool:
    """ROOT: `runner/ec2/shared_env.py` at this runner's sha into SHARED_ENV_DIR, with the ACP
    adapter version that sha pins (`shared_env.json`), then its `--install` (a timer that
    builds the toolchain under SHARED_ENV_PREFIX). Off, the timer is stopped and the built
    toolchain left where it is: nothing reads it, and turning it back on needs no rebuild.
    Never raises: a box without it runs as before."""
    try:
        if not shared_env_on(box):
            run(["systemctl", "disable", "--now", "canopy-shared-env.timer"], capture_output=True)
            return False
        if not (pathlib.Path(CANOPY_WEB_REPO_DIR) / ".git").is_dir():
            return False
        files = _shared_env_files(run)
        if files is None:
            return False
        SHARED_ENV_DIR.mkdir(mode=0o755, exist_ok=True)
        for name, text in files.items():
            (SHARED_ENV_DIR / name).write_text(text)
            os.chmod(SHARED_ENV_DIR / name, 0o755 if name.endswith(".py") else 0o644)
        res = run(["/usr/bin/python3", str(SHARED_ENV_DIR / "shared_env.py"), "--install"],
                  capture_output=True, text=True, timeout=120)
        return res.returncode == 0
    except Exception as exc:  # noqa: BLE001 — never block a box's setup on the shared toolchain
        _log(f"shared env: not installed ({exc})")
    return False


#: Where the AWS broker lives: its own directory, with the kms_broker.py it imports
#: from the SAME sha, so it never depends on whatever kms_broker.py this box last had.
AWS_BROKER_DIR = RUNNER_HOME / "aws-broker"


def install_aws_broker(*, run=subprocess.run) -> bool:
    """ROOT: `runner/ec2/aws_broker.py` (+ the kms_broker.py it imports) at this
    runner's sha into AWS_BROKER_DIR, then `aws_broker.py --install` (its own unit).
    The broker hands a runner one hour of a named read-only AWS role
    (docs/architecture/runners.md § The AWS broker). Never raises: a box without it
    only lacks `canopy aws credentials`' local path."""
    try:
        repo = pathlib.Path(CANOPY_WEB_REPO_DIR)
        if not (repo / ".git").is_dir():
            return False
        for ref in _broker_refs(run):
            files = {n: _git_root("show", f"{ref}:runner/ec2/{n}", run=run)
                     for n in ("aws_broker.py", "kms_broker.py")}
            if all(r.returncode == 0 and r.stdout.strip() for r in files.values()):
                AWS_BROKER_DIR.mkdir(mode=0o755, exist_ok=True)
                for n, r in files.items():
                    (AWS_BROKER_DIR / n).write_text(r.stdout)
                    os.chmod(AWS_BROKER_DIR / n, 0o755)
                res = run(["/usr/bin/python3", str(AWS_BROKER_DIR / "aws_broker.py"), "--install"],
                          capture_output=True, text=True, timeout=120)
                return res.returncode == 0
    except Exception as exc:  # noqa: BLE001 — never block a box's setup on the broker
        _log(f"aws broker: not installed ({exc})")
    return False


def aws_broker_stale(*, run=subprocess.run) -> bool:
    """Is the AWS broker RUNNING here other than the one at this box's code (`_broker_refs`)? Its
    unit names the code it was started from (`aws_broker.install`), so a copy written but never
    restarted counts as old too. For the reason in `turn_broker_stale`: root's setup waits for a
    box with every runner idle. False when it is not installed or nothing can be read."""
    try:
        unit = (SYSTEMD_DIR / "canopy-aws-broker.service").read_text()
    except OSError:
        return False
    try:
        for ref in _broker_refs(run):
            files = [_git_root("show", f"{ref}:runner/ec2/{n}", run=run) for n in ("aws_broker.py", "kms_broker.py")]
            if all(r.returncode == 0 and r.stdout.strip() for r in files):
                code = hashlib.sha256("".join(r.stdout for r in files).encode()).hexdigest()[:16]
                return unit.splitlines()[:1] != [f"# code {code}"]
    except Exception:  # noqa: BLE001 — unknown: leave it as it is
        pass
    return False

#: sysstat's switches. Ubuntu ships the package with collection OFF and 7 days kept, so
#: a box's memory, disk and load over time were nowhere: CloudWatch has CPU and network
#: only, and sizing a runner needs its peak memory. On, sadc samples every 10 minutes
#: into /var/log/sysstat/saDD and `sar -r` / `sar -q` / `sar -d -f <file>` read it back.
SYSSTAT_DEFAULT = pathlib.Path(os.environ.get("CANOPY_SYSSTAT_DEFAULT", "/etc/default/sysstat"))
SYSSTAT_CONF = pathlib.Path(os.environ.get("CANOPY_SYSSTAT_CONF", "/etc/sysstat/sysstat"))
SYSSTAT_HISTORY_DAYS = 31


def _set_shell_var(path: pathlib.Path, name: str, value: str) -> bool:
    """Set `NAME=value` in a shell-style config file; True when the file changed."""
    text = path.read_text()
    line = f"{name}={value}"
    pat = re.compile(rf"^{re.escape(name)}=.*$", re.M)
    new = pat.sub(line, text) if pat.search(text) else text.rstrip("\n") + f"\n{line}\n"
    if new == text:
        return False
    path.write_text(new)
    return True


def enable_sysstat(*, run=subprocess.run) -> bool:
    """ROOT: turn sysstat collection on, keeping SYSSTAT_HISTORY_DAYS of history, and
    (re)start it when that changed anything. Idempotent: an unchanged box runs nothing.
    Never raises; a box without the package only lacks the history."""
    try:
        if not SYSSTAT_DEFAULT.is_file():
            return False
        changed = _set_shell_var(SYSSTAT_DEFAULT, "ENABLED", '"true"')
        if SYSSTAT_CONF.is_file():
            changed = _set_shell_var(SYSSTAT_CONF, "HISTORY", str(SYSSTAT_HISTORY_DAYS)) or changed
        if changed:
            run(["systemctl", "enable", "--now", "sysstat.service"], capture_output=True)
            run(["systemctl", "restart", "sysstat.service"], capture_output=True)
            _log(f"sysstat: collection on, {SYSSTAT_HISTORY_DAYS} days kept")
        return True
    except Exception as exc:  # noqa: BLE001 — never block a box's setup on metrics
        _log(f"sysstat: not enabled ({exc})")
        return False


#: The stack parameters a machine of several runners needs (never a secret), as the legacy
#: runner.env names them — what an in-place move carries over into box.env.
BOX_ENV_KEYS = ("CANOPY_BASE_URL", "RUNNER_PROJECTS", "RUNNER_AGENTS", "RUNNER_SESSIONS",
                "RUNNER_EXECUTOR", "RUNNER_WORKSPACE", "RUNNER_NAME", "AGENT_SLUGS", "RUNNERS",
                "RUNNER_DATA_MODE", "RUNNER_EGRESS", "RUNNER_EGRESS_ALLOW")
_IN_PLACE_FETCH_ENV = """#!/bin/sh
# Replaced by `cloud_runner.py --install-runners` when this box moved to several
# runners in place: the old script re-wrote /opt/canopy-runner/runner.env (a PAT, the
# Claude token, the box-wide gog password) on every start. Such a machine reads its
# parameters from /etc/canopy-runner/box.env, which holds no secret.
exit 0
"""


def write_box_env_from_legacy(*, runners_spec: str, legacy: pathlib.Path | None = None,
                              out: pathlib.Path | None = None) -> dict:
    """An in-place move: box.env from the legacy runner.env's NON-secret keys, plus
    the runners the operator asked for. Leaves an existing box.env alone."""
    out = out or BOX_ENV_FILE
    if out.exists():
        return read_env_file(out)
    old = read_env_file(legacy or RUNNER_HOME / "runner.env")
    box = {k: old[k] for k in BOX_ENV_KEYS if k in old}
    box["RUNNERS"] = runners_spec or old.get("RUNNERS", "")
    out.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(out, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(_env_text(box))
    return box


def install_runners(*, run=subprocess.run, systemd: pathlib.Path | None = None,
                  fetch_env: pathlib.Path = pathlib.Path("/usr/local/bin/canopy-fetch-env"),
                  sudoers: pathlib.Path = pathlib.Path("/etc/sudoers.d/canopy-runner-update")) -> list[str]:
    """ROOT: the systemd units for a machine running several runners, the legacy single runner
    retired, root ownership of the shared code, and everything enabled and started.
    Idempotent. Returns the runner services it enabled.

    On a box built before several runners (an in-place move), box.env is made from the legacy
    runner.env's non-secret keys and `$RUNNERS`, and the legacy fetch-env that
    re-wrote runner.env's secrets on every start is replaced."""
    systemd = systemd or SYSTEMD_DIR
    write_box_env_from_legacy(runners_spec=os.environ.get("RUNNERS", ""))
    try:
        if "runner.env" in fetch_env.read_text() and "box.env" not in fetch_env.read_text():
            fetch_env.write_text(_IN_PLACE_FETCH_ENV)
    except OSError:
        pass
    for name, text in SYSTEMD_UNITS.items():
        (systemd / name).write_text(text)
    # The shared, read-only parts: root's, so no runner can rewrite what the others run.
    home = RUNNER_HOME
    # The legacy single runner's credentials go first: they must never become
    # readable by a runner (its runner.env held a PAT, the Claude token and the
    # box-wide gog password; runner-token.json its runner token).
    for stale in ("runner.env", "runner-token.json", "runner-token.json.tmp", "in-flight", "turn-env-root"):
        try:
            (home / stale).unlink()
        except OSError:
            pass
    for path in (home, pathlib.Path(CANOPY_WEB_REPO_DIR)):
        if path.exists():
            run(["chown", "-R", "root:root", str(path)], capture_output=True)
    run(["chmod", "-R", "go+rX,go-w", CANOPY_WEB_REPO_DIR], capture_output=True)   # a public repo
    for name, mode in (("cloud_runner.py", 0o755), ("kms_broker.py", 0o755), ("build-info.json", 0o644)):
        try:
            os.chmod(home / name, mode)
        except OSError:
            pass
    try:
        os.chmod(home, 0o755)
    except OSError:
        pass
    # The legacy single runner (User=ubuntu, the box-wide runner.env) stops here;
    # its runner row is adopted by the runner that keeps the box's name.
    run(["systemctl", "disable", "--now", "canopy-runner.service"], capture_output=True)
    for stale in (sudoers,):
        try:
            stale.unlink()
        except OSError:
            pass
    install_broker(run=run)
    install_aws_broker(run=run)
    run(["systemctl", "daemon-reload"], capture_output=True)
    run(["systemctl", "enable", "--now", "canopy-runners.service"], capture_output=True)
    runners = load_runners().get("runners") or []
    services = [f"canopy-runner@{u['id']}.service" for u in runners]
    run(["systemctl", "enable", "--now", "canopy-kms-broker.service", "canopy-pair.service",
         "canopy-runner-update.timer", "canopy-runner-update.path", "canopy-egress-sync.timer", *services],
        capture_output=True)
    if read_env_file(BOX_ENV_FILE).get("RUNNER_FLEET_GROUP"):
        run(["systemctl", "enable", "--now", "canopy-fleet-ready.timer"], capture_output=True)
    return services


#: Written once the group has been told this boot (`/run` is emptied at every boot).
FLEET_READY_DONE = pathlib.Path(os.environ.get("CANOPY_FLEET_READY_DONE", "/run/canopy-fleet-ready"))
#: A booting member waits for the updater to run this boot (`_code_current_since`); one whose
#: last run this boot did not leave it current is started again after this long.
FLEET_READY_UPDATE_RETRY_SECONDS = 300
#: Updater decisions (update_runner.sh `decide`) that leave the box on the code canopy-web
#: expects, or say canopy-web expects none (`unknown`, which never holds a box back).
_CODE_OK = ("current", "installed", "unknown")


def _code_current_since(boot: float, *, run=subprocess.run, now: float | None = None) -> float | None:
    """Has the updater left this machine on the deployed runner code since it booted? A spare
    wakes on whatever code it was stopped with, and the code updater's own timer first fires
    30 minutes after boot. So a member is not put in service (`fleet_ready_main`) until the
    updater has run THIS boot and decided `_CODE_OK`: the time every runner must have
    bootstrapped since (the decision's, for an install, which restarts them; else the boot).
    None while it has not, after starting the update unit (no-block: it restarts the runners,
    and this oneshot must not wait on that)."""
    d = _read_json(UPDATE_DECISION_FILE)
    try:
        at = float(d.get("at") or 0)
    except (TypeError, ValueError):
        at = 0.0
    verdict = str(d.get("verdict") or "")
    if at >= boot and verdict in _CODE_OK:
        return at if verdict == "installed" else boot
    now = time.time() if now is None else now
    if at < boot or now - at >= FLEET_READY_UPDATE_RETRY_SECONDS:
        res = run(["systemctl", "start", "--no-block", "canopy-runner-update.service"],
                  capture_output=True, text=True)
        _log(f"fleet-ready: waiting for this boot's update (last decision: {verdict or 'none'}"
             f"{' this boot' if at >= boot else ''}); started canopy-runner-update.service"
             + ("" if res.returncode == 0 else f" — failed: {(res.stderr or '').strip()[:200]}"))
    return None


def _boot_time() -> float:
    try:
        for line in pathlib.Path("/proc/stat").read_text().splitlines():
            if line.startswith("btime "):
                return float(line.split()[1])
    except (OSError, ValueError):
        pass
    return 0.0


def fleet_ready_main(*, run=subprocess.run, imds=None, boot_time=None) -> int:
    """ROOT, every minute on a FLEET member (`RUNNER_FLEET_GROUP` in box.env): once every
    PAIRED runner has finished a bootstrap since this boot, on the runner code canopy-web
    expects (`_code_current_since`), complete the group's launch lifecycle hook. Until then
    AWS holds the instance where it is — a member warming up is not stopped into the warm
    pool half-installed, and one leaving the pool is not put in service before it can take
    work. A runner canopy-web has not paired (its workspace tree is waiting for a person's
    approval, `pair_runners_main`) cannot bootstrap, so it does not hold the member; at
    least one runner must be paired. Once per boot; a hook that is not waiting (the hook
    timed out and AWS continued, or the box restarted) counts as done."""
    box = read_env_file(BOX_ENV_FILE)
    group, hook = box.get("RUNNER_FLEET_GROUP", ""), box.get("RUNNER_FLEET_HOOK", "")
    if not group or not hook or FLEET_READY_DONE.exists():
        return 0
    boot = _boot_time() if boot_time is None else boot_time
    runners = [u for u in (load_runners().get("runners") or []) if _runner_state(u).get("runner_id")]
    if not runners:
        return 0
    booted = []
    for u in runners:
        try:
            at = float((pathlib.Path(u["home"]) / ".canopy-bootstrapped-at").read_text().strip())
        except (OSError, ValueError, KeyError):
            return 0  # not bootstrapped yet: ask again next minute
        if at < boot:
            return 0  # a bootstrap from before this boot: wait for this one
        booted.append(at)
    since = _code_current_since(boot, run=run)
    if since is None:
        return 0  # the updater has not left it current yet: ask again next minute
    if min(booted) < since:
        return 0  # the update restarted its runners: wait for their bootstrap on the new code
    get = imds or _imds
    try:
        token = get("/latest/api/token", put=True, headers={"X-aws-ec2-metadata-token-ttl-seconds": "300"})
        instance = get("/latest/meta-data/instance-id", token=token).strip()
        region = get("/latest/meta-data/placement/region", token=token).strip()
    except Exception as exc:  # noqa: BLE001 — IMDS hiccup: next minute
        _log(f"fleet-ready: could not read IMDS: {exc}")
        return 0
    res = run(["aws", "--region", region, "autoscaling", "complete-lifecycle-action",
               "--lifecycle-hook-name", hook, "--auto-scaling-group-name", group,
               "--instance-id", instance, "--lifecycle-action-result", "CONTINUE"],
              capture_output=True, text=True)
    if res.returncode == 0 or "No active Lifecycle Action" in (res.stderr or ""):
        FLEET_READY_DONE.write_text(f"{time.time():.0f}\n")
        _log(f"fleet-ready: told {group} that {instance} is ready")
    else:
        _log(f"fleet-ready: complete-lifecycle-action failed: {(res.stderr or '').strip()[:300]}")
    return 0


def _wait_for_runner_state() -> str:
    """A runner sharing its machine never pairs itself (it has no role to prove): it waits for root's
    `canopy-pair` to write its state file."""
    said = False
    while not _stop:
        try:
            rid = json.loads(STATE_FILE.read_text()).get("runner_id")
        except (OSError, ValueError):
            rid = ""
        if rid:
            return str(rid)
        if not said:
            _log(f"runner {RUNNER_INSTANCE}: not paired yet — waiting for canopy-pair to write {STATE_FILE}")
            said = True
        time.sleep(POLL_SECONDS)
    return ""


def _exchange_runner_proof(runner_id: str) -> tuple[str, float]:
    """A runner's token, bought with ITS software key: `canopy vault runner-session`
    signs the DPoP proof (this file has no EC crypto). ("", 0) on any failure."""
    try:
        res = subprocess.run([_canopy_cli(), "vault", "runner-session", "--runner", runner_id,
                              "--base-url", BASE_URL], capture_output=True, text=True, timeout=60,
                             env=_child_safe_env())
    except Exception as exc:  # noqa: BLE001
        _log(f"runner {RUNNER_INSTANCE}: could not run canopy vault runner-session ({exc})")
        return "", 0.0
    if res.returncode != 0:
        _log(f"runner {RUNNER_INSTANCE}: canopy-web refused this runner's device proof — "
             f"{' '.join((res.stderr or res.stdout or '').split())[-200:]}")
        return "", 0.0
    try:
        body = json.loads((res.stdout or "").strip().splitlines()[-1])
        exp = datetime.datetime.fromisoformat(
            str(body.get("expires_at", "")).replace("Z", "+00:00")).timestamp()
    except (ValueError, IndexError, AttributeError):
        return "", 0.0
    return str(body.get("access_token") or ""), exp


# ── gog: one home and one keyring password per agent (spec §6) ──────────────
GOG_SECRET_ENV = "CANOPY_GOG_SECRET_FILE"


def hkdf_sha256(ikm: bytes, info: bytes, length: int = 32, salt: bytes = b"") -> bytes:
    """RFC 5869 HKDF-SHA256 (empty salt = HashLen zero bytes), stdlib only."""
    prk = hmac.new(salt or b"\x00" * 32, ikm, hashlib.sha256).digest()
    out, block, i = b"", b"", 1
    while len(out) < length:
        block = hmac.new(prk, block + info + bytes([i]), hashlib.sha256).digest()
        out += block
        i += 1
    return out[:length]


def gog_password(secret: bytes, slug: str) -> str:
    """An agent's gog keyring password: HKDF-SHA256(runner secret, info=b"gog:"+slug), hex
    — canopy's `gog_home` derives the same, so either side can open the keyring."""
    return hkdf_sha256(secret, b"gog:" + slug.encode()).hex()


def _gog_secret() -> bytes | None:
    """The runner secret's bytes; None when no secret is configured (a box before several runners:
    today's box-wide GOG_* in this process's env stand) — and b"" when one IS
    configured but cannot be read, which must give nobody a password."""
    path = os.environ.get(GOG_SECRET_ENV, "").strip()
    if not path:
        return None
    try:
        return pathlib.Path(path).read_bytes()
    except OSError:
        return b""


def gog_env(slug: str) -> dict:
    """`slug`'s own gog home and keyring password, and nothing of any other agent's.
    {} when there is no runner secret (legacy: the process env's GOG_* apply) or it is
    unreadable."""
    secret = _gog_secret()
    if not secret or not slug:
        return {}
    return {"GOG_HOME": str(pathlib.Path.home() / ".gog" / slug), "GOG_KEYRING_BACKEND": "file",
            "GOG_KEYRING_PASSWORD": gog_password(secret, slug)}


def _gog_runner(slug: str):
    """`subprocess.run` with `slug`'s gog env, for the inbox poller's gog calls."""
    extra = gog_env(slug)
    if not extra:
        return subprocess.run

    def run(argv, **kw):
        env = {k: v for k, v in (kw.pop("env", None) or os.environ).items()
               if k not in ("GOG_HOME", "GOG_KEYRING_PASSWORD", "GOG_KEYRING_BACKEND")}
        return subprocess.run(argv, env={**env, **extra}, **kw)

    return run


# ── secrets off disk: each turn's env on tmpfs, gone when it ends (spec §4) ──
#: The canopy CLI that reads `CANOPY_AGENT_ENV_FILE` first and can resolve in memory
#: (`cred env --print-json/--out`, prepare's off-disk mode).
OFF_DISK_MIN_CLI = (0, 2, 736)
_CLI_VERSION: dict = {"at": 0.0, "v": None}
CLI_VERSION_TTL_SECONDS = 600.0


def _canopy_cli_version(*, now: float | None = None) -> tuple | None:
    """The installed canopy CLI's version as a tuple, cached; None when it cannot say."""
    now = time.time() if now is None else now
    if _CLI_VERSION["v"] is not None and now - _CLI_VERSION["at"] < CLI_VERSION_TTL_SECONDS:
        return _CLI_VERSION["v"] or None
    v = _version_of([_canopy_cli(), "--version"])
    parsed = tuple(int(x) for x in v.split(".")) if v else ()
    _CLI_VERSION.update(at=now, v=parsed)
    return parsed or None


def _forget_cli_version() -> None:
    _CLI_VERSION.update(at=0.0, v=None)


def _turn_env_root(*, create: bool = True) -> pathlib.Path | None:
    """Where this runner writes per-turn env files: `$CANOPY_TURN_ENV_ROOT` (a runner's
    `/run/canopy/<uid>`), else `/run/canopy/<uid>` when it exists and is ours, else a
    0700 `/dev/shm/canopy-<uid>` (tmpfs, which a box built before several runners can still
    make). None when none is usable: the turn then runs the legacy way."""
    uid = os.getuid()
    env = os.environ.get("CANOPY_TURN_ENV_ROOT", "").strip()
    candidates = [pathlib.Path(env)] if env else [TURN_ENV_BASE / str(uid),
                                                  pathlib.Path("/dev/shm") / f"canopy-{uid}"]
    for root in candidates:
        try:
            if not root.exists():
                if not create or not root.parent.is_dir():
                    continue
                root.mkdir(mode=0o700)
            st = os.lstat(root)
            if not os.path.isdir(root) or os.path.islink(root) or st.st_uid != uid:
                continue
            os.chmod(root, 0o700)
            return root
        except OSError:
            continue
    return None


def secrets_off_disk() -> bool:
    """Do this runner's turns get their env on tmpfs (and no `~/.<slug>/.env`)?

    By default only on a machine of several runners (`CANOPY_RUNNER_INSTANCE`, or a box with
    runners.json): a box built before several runners keeps its files until an operator opts it in with
    `RUNNER_SECRET_FILES=0` — a new runner deploying must never change how a live box
    hands its agents their secrets. `RUNNER_SECRET_FILES=1` keeps the files anywhere.
    And only when the installed canopy CLI can read `CANOPY_AGENT_ENV_FILE` — on an
    older CLI a turn's PAT reads would find nothing, so the legacy files stay and
    health says why (Review Focus 5)."""
    choice = os.environ.get("RUNNER_SECRET_FILES", "").strip().lower()
    if choice in ("1", "true", "yes"):
        _set_check("secrets", "warn", "RUNNER_SECRET_FILES=1: agent secrets are kept in "
                   "~/.<agent>/.env files on purpose")
        return False
    if choice not in ("0", "false", "no") and not (RUNNER_INSTANCE or RUNNERS_FILE.exists()):
        _set_check("secrets", "ok", "agent secrets are in ~/.<agent>/.env files (a box without "
                   "several runners; RUNNER_SECRET_FILES=0 moves them off disk)")
        return False
    v = _canopy_cli_version()
    want = ".".join(map(str, OFF_DISK_MIN_CLI))
    if not v or v < OFF_DISK_MIN_CLI:
        _set_check("secrets", "warn", f"canopy CLI {'.'.join(map(str, v)) if v else '(unknown)'} is "
                   f"older than {want}: agent secrets are still written to ~/.<agent>/.env — "
                   "update the CLI (a bootstrap does)")
        return False
    root = _turn_env_root()
    if root is None:
        _set_check("secrets", "warn", "no tmpfs directory for per-turn env files: agent secrets "
                   "are still written to ~/.<agent>/.env")
        return False
    _set_check("secrets", "ok", f"agent secrets stay off disk: each turn's env is under {root} "
               "and removed when it ends")
    return True


#: slug -> (fetched_at, {NAME: value}) from `canopy cred env --print-json`. The same
#: 5-minute TTL `cred sync` had, so a claim is not a vault read.
_TURN_VALUES: dict = {}
_TURN_VALUES_LOCK = threading.Lock()
#: Fields of /credentials/resolve the runner needs beside the env values, taken
#: from `canopy cred env --runner --print-json` when it includes them (top-level
#: keys, same names as the resolve response). canopy 0.2.736 prints only
#: {agent, source, values}; until it adds these, a runner's own (proofless) resolve
#: stands, which a device-bound or zero-knowledge agent refuses.
RESOLVE_EXTRAS = ("delegated",)
#: slug -> why its env could not be had (the turn's failure note says it).
_TURN_ENV_ERRORS: dict = {}


def _off_disk_marker(slug: str) -> pathlib.Path:
    return pathlib.Path.home() / ".canopy-runner" / "off-disk-ok" / slug


def off_disk_proven(slug: str) -> bool:
    """Has a turn of `slug` run successfully on its tmpfs env? Only then are its
    legacy env files removed: until then they are the way back."""
    return bool(slug) and _off_disk_marker(slug).exists()


def note_off_disk_success(slug: str) -> None:
    """The first good off-disk turn of `slug`: record it, then remove its legacy files."""
    if not slug or off_disk_proven(slug):
        return
    try:
        marker = _off_disk_marker(slug)
        marker.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        marker.write_text(str(int(time.time())))
    except OSError as exc:
        _log(f"warn: {slug}: could not record its first off-disk turn ({exc}); legacy files kept")
        return
    remove_legacy_secret_files([slug])


def _cred_env_doc(slug: str, turn_id: str, *, outside_turn: bool = False) -> dict:
    """What `canopy cred env --runner --print-json` answers for `slug`, read for `turn_id`:
    its `values`, and which vaults opened. Raises when it has no values. Never cached."""
    env = _child_safe_env()
    env.update(CANOPY_TOKEN=_bearer(min_life=300), **_cli_base_env(), AGENT_ROOT=AGENT_ROOT)
    if outside_turn:
        turn_id = ""
        env.pop("CANOPY_TURN_ID", None)
    if turn_id:
        env["CANOPY_TURN_ID"] = turn_id
    res = subprocess.run([_canopy_cli(), "cred", "env", "--slug", slug, "--runner",
                          "--agent-root", AGENT_ROOT, "--print-json"], env=env,
                         capture_output=True, text=True, timeout=_AGENT_ENV_TIMEOUT_SECONDS + 200)
    doc = json.loads((res.stdout or "").strip().splitlines()[-1]) if res.returncode == 0 else None
    if not isinstance(doc, dict) or not isinstance(doc.get("values"), dict):
        raise _cli_failure(res)
    return doc


def _turn_values(slug: str, *, now: float | None = None, outside_turn: bool = False) -> dict | None:
    """`slug`'s env values, resolved in memory by the canopy CLI as this runner, cached
    for `_AGENT_ENV_TTL_SECONDS`. On a failed refresh the last good values are kept
    (the vault, not this box, is the source; a blip must not cost the turn).

    `outside_turn`: the box's own housekeeping (`_clone_refresh_env`), not the turn's
    read — it names no turn. A turn id on the request makes canopy-web cap the runner's
    owner to that turn's `acts_as` when they started it (an owner testing an agent as an
    editor): the cap makes them no admin of the agent and the resolve a 403 "does not
    run <agent>", so a box whose owner chats with their own agent could never read the
    delegation it refreshes the clone with (e.g. trellis on a live cloud box)."""
    now = time.time() if now is None else now
    with _TURN_VALUES_LOCK:
        hit = _TURN_VALUES.get(slug)
        if hit and now - hit[0] < _AGENT_ENV_TTL_SECONDS:
            return hit[1]
    turn_id = str((getattr(_TURN_ENV, "extra", None) or {}).get("CANOPY_TURN_ID") or "")
    try:
        # An app job's turn opens locked vaults, which this per-agent cache must never hold:
        # only `_AppJobAccess` reads in its name.
        doc = _cred_env_doc(slug, turn_id, outside_turn=outside_turn or getattr(_TURN_ENV, "app_job", False))
        values = doc["values"]
    except Exception as exc:  # noqa: BLE001
        _TURN_ENV_ERRORS[slug] = " ".join(str(exc).split())[:300]
        _set_check(f"env.{slug}", "warn", f"could not resolve {slug}'s env in memory: {exc}")
        _log(f"warn: {slug}: could not resolve its env ({exc}); "
             f"{'using the last good values' if hit else 'the turn runs without it'}")
        with _TURN_VALUES_LOCK:
            if hit:
                _TURN_VALUES[slug] = (now, hit[1])
        return hit[1] if hit else None
    values = {str(k): str(v) for k, v in values.items()}
    _TURN_ENV_ERRORS.pop(slug, None)
    note_cred_success(slug)
    _TURN_VALUE_GAPS[slug] = _value_gaps(doc)
    # The resolve-time extras, when the CLI hands them over (`RESOLVE_EXTRAS`): it
    # resolved WITH this runner's device proof (and unwrapped a zero-knowledge
    # vault), which a runner's own (proofless) resolve cannot attach.
    if isinstance(doc.get("delegated"), dict):
        _AGENT_DELEGATED[slug] = {str(k): str(v) for k, v in doc["delegated"].items() if v}
    with _TURN_VALUES_LOCK:
        _TURN_VALUES[slug] = (now, values)
    gaps = _TURN_VALUE_GAPS[slug]
    if gaps:
        _log(f"warn: {slug}: resolved without some vault values — {gaps}")
        _set_check(f"env.{slug}", "warn", f"{len(values)} var(s) from {doc.get('source') or 'canopy'}, "
                   f"held in memory — but not everything its vaults hold reached it: {gaps}")
    else:
        _set_check(f"env.{slug}", "ok", f"{len(values)} var(s) from {doc.get('source') or 'canopy'}, "
                   "held in memory")
    return values


#: Per agent, what its last resolve could NOT hand this box (a shared vault it holds no
#: copy of, a value a layer could not serve, a value sealed to other devices), as one
#: line of names and reasons — never a value. "" when everything arrived.
_TURN_VALUE_GAPS: dict[str, str] = {}


def _value_gaps(doc: dict) -> str:
    """The resolve's own diagnostics (canopy's `vault_layers` / `sealed_skipped`, passed
    through by `cred env --runner --print-json`) as one line. Without this a vault attached
    to an agent whose value never arrived read as "N var(s), ok", and the turn failed later
    on something else's words (chrome-sales: "Not authenticated")."""
    parts = []
    for layer in doc.get("vault_layers") or []:
        if not isinstance(layer, dict):
            continue
        name = str(layer.get("vault") or "?")
        if not layer.get("opened"):
            parts.append(f"vault '{name}' not opened ({layer.get('fix') or layer.get('why') or 'no reason given'})")
        elif layer.get("left_out"):
            parts.append(f"vault '{name}' left out {', '.join(map(str, layer['left_out']))}")
    for skip in doc.get("sealed_skipped") or []:
        if isinstance(skip, dict):
            parts.append(f"{skip.get('name')}: {skip.get('why') or 'sealed to other devices'}")
    return "; ".join(parts)[:1500]


# ── backing off an agent whose credentials this box cannot resolve ──────────
#: A turn that fails "could not resolve <slug>'s credentials" goes back to the queue
#: (a sessionless failure is a non-attempt). Claimed straight back by this box it
#: would spend the server's MAX_SESSIONLESS_RETRIES in a minute; so the box stops
#: claiming that agent for a growing interval, reset by the next good resolve. It is
#: the claim's `paused` list (the per-agent local pause), so the turn simply waits.
CRED_BACKOFF_STEPS = (60, 120, 300, 600)
_CRED_BACKOFF: dict = {}   # slug -> (consecutive failures, not before epoch)


def note_cred_failure(slug: str, *, now: float | None = None) -> float:
    """Back `slug` off; returns until when."""
    now = time.time() if now is None else now
    n = _CRED_BACKOFF.get(slug, (0, 0.0))[0] + 1
    until = now + CRED_BACKOFF_STEPS[min(n, len(CRED_BACKOFF_STEPS)) - 1]
    _CRED_BACKOFF[slug] = (n, until)
    return until


def note_cred_success(slug: str) -> None:
    _CRED_BACKOFF.pop(slug, None)


def backed_off_slugs(*, now: float | None = None) -> list[str]:
    """The agents this box will not claim right now: a credential-resolve backoff,
    or the one bootstrap is preparing this moment (its turn waits a few seconds
    rather than start in a clone being pulled)."""
    now = time.time() if now is None else now
    slugs = {s for s, (_n, until) in _CRED_BACKOFF.items() if until > now}
    hold = _setup_hold_file()
    if hold.startswith(AGENT_HOLD_PREFIX):
        slugs.add(hold[len(AGENT_HOLD_PREFIX):])
    return sorted(slugs)


def _turn_env_dir(turn_id: str, *, create: bool = True) -> pathlib.Path | None:
    root = _turn_env_root(create=create)
    if root is None or not re.fullmatch(r"[0-9a-zA-Z-]{8,64}", str(turn_id)):
        return None
    return root / str(turn_id)


def _env_line(name: str, value: str) -> str:
    """`NAME=value`, quoted only when a shell would not read the bare value back: the rule
    of the canopy CLI's `cred_cli._env_line`, whose env files have the same readers.

    The file is sourced by shells and parsed by small readers that take one matching outer
    quote pair off and keep the rest (each agent's `bin/_env.py`, canopy's
    `agent_env_file`), so only one plain pair is written, never `shlex.quote`'s `'"'"'`
    form. A value no plain pair holds for both (an apostrophe together with `"`, `$`, a
    backtick, a backslash or `!`; a trailing backslash) is written bare: parsers read it."""
    if not value or (shlex.quote(value) == value and not value.startswith("=")):
        return f"{name}={value}"
    if "'" in value and value[0] in "{[":
        try:
            json.loads(value)
        except ValueError:
            pass
        else:
            value = value.replace("'", "\\u0027")  # the same JSON, with no apostrophe in it
    if "'" not in value:
        return f"{name}={value}" if value.endswith("\\") else f"{name}='{value}'"
    if not any(c in value for c in '"$`\\!'):
        return f'{name}="{value}"'
    return f"{name}={value}"


def _unquoted(value: str) -> str:
    """`value` with one matching outer quote pair taken off (`_env_line`'s reader)."""
    value = value.strip()
    if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
        return value[1:-1]
    return value


def write_turn_env(slug: str, turn_id: str, *, withheld=frozenset()) -> pathlib.Path | None:
    """`<root>/<turn>/env` (dir 0700, file 0600) holding `slug`'s env for ONE turn.
    The turn gets its path as `CANOPY_AGENT_ENV_FILE`; `remove_turn_env` deletes it in
    the turn's `finally`. None when it cannot be written (the turn still has the
    values in its environment). `withheld` names are left out: a turn held on a site's
    page never holds the agent's own login there (`page_site`)."""
    d = _turn_env_dir(turn_id)
    values = _turn_values(slug)
    if d is None or values is None:
        return None
    values = {k: v for k, v in values.items() if k not in withheld}
    try:
        d.mkdir(mode=0o700, exist_ok=True)
        os.chmod(d, 0o700)
        path = d / "env"
        body = f"# {slug} credentials for one turn ({turn_id[:8]}), removed when it ends.\n" + \
            "".join(f"{_env_line(k, v)}\n" for k, v in values.items()
                    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", k) and "\n" not in v)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC | os.O_NOFOLLOW, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(body)
        os.chmod(path, 0o600)
        return path
    except OSError as exc:
        _TURN_ENV_ERRORS[slug] = str(exc)[:300]
        _log(f"warn: {slug}: could not write this turn's env file ({exc})")
        remove_turn_env(turn_id)
        return None


def remove_turn_env(turn_id: str) -> None:
    """Delete a turn's env dir — however the turn ended. Never raises."""
    try:
        d = _turn_env_dir(turn_id, create=False)
    except Exception:  # noqa: BLE001
        return
    if d is not None:
        shutil.rmtree(d, ignore_errors=True)


def sweep_turn_envs() -> int:
    """At start: remove every per-turn env a previous process left (a crash, a
    kill -9). Only the turns this process adopted are running yet, and theirs stay."""
    root = _turn_env_root(create=False)
    if root is None:
        return 0
    n = 0
    for child in list(root.iterdir()) if root.is_dir() else []:
        if child.name in _ADOPTED:
            continue  # an adopted turn's: still in use (`adopt_turns`)
        try:
            if child.is_dir() and not child.is_symlink():
                shutil.rmtree(child, ignore_errors=True)
            else:
                child.unlink()
            n += 1
        except OSError:
            continue
    if n:
        _log(f"secrets: swept {n} leftover per-turn env(s) from {root}")
    return n


def remove_legacy_secret_files(slugs) -> list[str]:
    """Once turns get their env off disk, the copies the old path wrote are only a
    liability: `~/.<slug>/.env`, `<AGENT_ROOT>/<slug>/.env`, `.gws-sa-key.json`."""
    removed = []
    for slug in sorted({s for s in slugs if s and re.fullmatch(r"[a-z0-9][a-z0-9_-]*", s)}):
        for path in (pathlib.Path.home() / f".{slug}" / ".env",
                     pathlib.Path.home() / f".{slug}" / ".gws-sa-key.json",
                     pathlib.Path(AGENT_ROOT) / slug / ".env",
                     pathlib.Path(AGENT_ROOT) / slug / ".gws-sa-key.json"):
            try:
                if path.is_file() and not path.is_symlink():
                    path.unlink()
                    removed.append(str(path))
            except OSError:
                continue
    if removed:
        _log(f"secrets: removed {len(removed)} legacy secret file(s): {', '.join(removed)}")
    return removed


def _known_agent_slugs() -> list[str]:
    slugs = {s.strip() for s in AGENT_SLUGS.split(",") if s.strip()}
    try:
        slugs |= {p.name for p in pathlib.Path(AGENT_ROOT).iterdir() if p.is_dir()}
    except OSError:
        pass
    return sorted(slugs)


def _probe_agent_vault(slug: str) -> None:
    """Probe THIS agent's `credentials/resolve` and raise the `zk.<slug>` health check.

    Nothing from the response is kept: the values are opened by the canopy CLI on this
    box (`canopy cred env --runner`), never here. The probe exists so a vault this box
    cannot open (`zk_wrap_missing`) shows up on the health page instead of as a turn
    that quietly runs without its credentials. Cached for `_VAULT_PROBE_TTL_SECONDS`."""
    now = time.time()
    if now - _VAULT_PROBE_AT.get(slug, -1e18) < _VAULT_PROBE_TTL_SECONDS:
        return
    _VAULT_PROBE_AT[slug] = now
    # The turn this resolve is for, so canopy-web's read log names it (Canopy Vault).
    # Known when called from a turn's thread; an older canopy-web ignores it.
    turn_id = str((getattr(_TURN_ENV, "extra", None) or {}).get("CANOPY_TURN_ID") or "")
    # And this box's IAM-role device proof — required by canopy-web
    # for every zero-knowledge agent.
    proof = _aws_proof_headers(f"{BASE_URL}/api/agents/{slug}/credentials/resolve")
    if not proof:
        # No proof to attach — a runner sharing its machine (the instance role is
        # root's) or a box with no role. The probe then learns nothing: a zero-knowledge
        # vault always needs a proof. And for a device-bound agent it is refused and
        # emails the agent's owner a "no device proof" vault alert naming them, since a
        # runner token signs in as its owner (two alerts per chat
        # turn). The canopy CLI's own resolve signs with the
        # runner's key and reports a vault it cannot open (`env.<slug>`).
        return
    try:
        status, payload = _api("GET", f"/{slug}/credentials/resolve", prefix="/api/agents",
                               headers={"X-Canopy-Turn-Id": turn_id, **proof})
        if status == 409 and isinstance(payload, dict) and payload.get("error") == "zk_wrap_missing":
            # A zero-knowledge agent whose vault key was never wrapped to
            # this box's ECDH key: nothing here can read its values until an admin grants it.
            _log(f"{slug}: zero-knowledge vault — this box has no wrap of its key; ask an "
                 f"admin to grant this runner's device ('Grant pending' on {slug}'s page)")
            _set_check(f"zk.{slug}", "fail", "zero-knowledge vault: this device is not "
                       "granted (zk_wrap_missing) — an admin must grant it")
        elif status == 200 and isinstance(payload, dict) and payload.get("zk"):
            # Ciphertext only. This file never decrypts (stdlib-only): the canopy CLI
            # on this box — `agent prepare --runner`, `cred sync` — unwraps with the
            # box's ECDH key and writes the env, exactly as for a custodial agent.
            _set_check(f"zk.{slug}", "ok", "zero-knowledge vault: values are opened "
                       "by the canopy CLI on this box")
    except Exception as exc:  # noqa: BLE001
        _log(f"warn: could not probe {slug}'s vault ({exc})")


#: How long a resolved env stays fresh, and how long one `canopy cred` call may take.
_AGENT_ENV_TTL_SECONDS = float(os.environ.get("AGENT_ENV_TTL_SECONDS", "300"))
_AGENT_ENV_TIMEOUT_SECONDS = float(os.environ.get("AGENT_ENV_TIMEOUT_SECONDS", "30"))


def _agent_env(slug: str | None) -> dict:
    """The turn environment, with the agent's OWN `~/.<slug>/.env` layered on top.

    `bootstrap_agents.sh` has the canopy CLI materialize that file from the agent's
    Canopy vault, but writing a file is not the same as exporting it:
    nothing here ever sourced it, so an agent's own credentials — notably
    CANOPY_WEB_PAT, which `canopy_web.resolve_pat()` reads FIRST — never reached
    `claude -p`, and every agent silently fell back to the runner's ambient
    CANOPY_TOKEN (a human's PAT). Loading it here is what makes per-agent
    identity real rather than merely provisioned.

    Deliberately layered UNDER the runner's own environment for the few keys the
    runner must control (CANOPY_BASE_URL, PATH), and
    OVER it for everything else the agent declares. Parsing is intentionally
    minimal — the canopy CLI emits plain `KEY=value` lines; anything exotic (export
    prefixes, shell interpolation) is not part of the format and is skipped
    rather than guessed at.
    """
    extra = getattr(_TURN_ENV, "extra", None) or {}
    confined = getattr(_TURN_ENV, "confined", None)
    if confined is not None:
        # A caller's turn: an allowlist, not the layering below — no agent .env,
        # no vault probe (so no credentials/resolve call), no canopy PAT.
        return _confined_env(slug, confined, extra)
    env = _child_safe_env()
    for key in _GITHUB_ENV_KEYS:
        env.pop(key, None)
    withheld = _withheld()
    for key in withheld:
        env.pop(key, None)
    # Never the box's credential in a turn. An AGENT acts as itself (its turn login,
    # else CANOPY_WEB_PAT from its ~/.<slug>/.env), and a turn that fell back to this
    # process's CANOPY_TOKEN acted as the box's owner with their whole canopy. An
    # agentless repo turn is no different: anyone the workspace routes here may have
    # started it, and it reaches canopy as its asker through its caller token
    # (`_scoped_token_env`), never as whoever paired the box.
    env.pop("CANOPY_TOKEN", None)
    if not slug:
        return {**env, **extra}
    # WHICH agent this is, as a variable Claude Code will actually hand on. It
    # strips secret-looking variables (CANOPY_WEB_PAT among them) from the env it
    # gives a plugin's MCP `headersHelper`, and runs that helper from the plugin's
    # own directory, so the canopy-web helper could neither read the agent's PAT
    # nor find the agent by walking up from cwd — it sent no auth header and the
    # session would have no canopy-web MCP at all. A slug is
    # not a secret; the helper reads the PAT from ~/.<slug>/.env itself.
    env["CANOPY_AGENT"] = slug
    # Raise the agent's `zk.<slug>` health check (a vault this box cannot open).
    _probe_agent_vault(slug)
    env["AGENT_SLUG"] = slug
    # chrome-sales in an agent turn acts in Salesforce only as the identity in its
    # `salesforce` vault value (a vault attached to the agent), never as whatever sits
    # in the box's ~/.chrome-sales/. None → no CHROME_SALES_HOME, and chrome-sales finds
    # no Salesforce creds for an agent session at all.
    env.pop("CHROME_SALES_HOME", None)
    sf_home = _stage_salesforce(slug)
    if sf_home is not None:
        env["CHROME_SALES_HOME"] = str(sf_home)
    # The agent's OWN gog home and keyring password (spec §6) — never another
    # agent's, never a box-wide one. {} on a box without a runner secret.
    env.update(gog_env(slug))
    if secrets_off_disk():
        # Off disk (spec §4): the values the canopy CLI resolved in memory, and the
        # turn's own tmpfs file (`CANOPY_AGENT_ENV_FILE`, in `extra`) for the readers
        # that cannot see this environment (the MCP headersHelper). No
        # `~/.<slug>/.env` is read or written — `cred sync` would write one.
        lines = [f"{k}={v}" for k, v in (_turn_values(slug) or {}).items()]
        env_file = pathlib.Path(str(extra.get("CANOPY_AGENT_ENV_FILE") or "(memory)"))
    else:
        env_file = pathlib.Path.home() / f".{slug}" / ".env"
        try:
            lines = env_file.read_text().splitlines()
        except OSError:
            return {**env, **extra}  # not provisioned (yet) — the turn still runs
    loaded = 0
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        if not key or not key.replace("_", "").isalnum():
            continue
        if key in _GITHUB_ENV_KEYS:
            continue  # GitHub is the owner's, issued per turn — never the agent's .env
        if key in withheld:
            continue  # its own login at the site this page turn is held on (`page_site`)
        value = _unquoted(value)
        # An agent .env provisioned before canopy moved names its OLD address;
        # left alone it would send every CLI call this turn makes there.
        if key in ("CANOPY_WEB_API_URL", "CANOPY_BASE_URL") and value.rstrip("/") in FORMER_BASES:
            value = BASE_URL
        env[key] = value
        loaded += 1
    if loaded:
        _log(f"loaded {loaded} vars from {env_file}")
    # Over the agent's values too: a stale box-wide GOG_* in an old .env must not
    # replace the agent's own pair.
    env.update(gog_env(slug))
    # Google accounts people delegated to the agent (opened by the resolve above): an
    # access token each, staged for `canopy cred google-token --delegated <account>`;
    # their names, never a value.
    env.pop("CANOPY_DELEGATED_GOOGLE", None)
    google_accounts = _stage_delegated_google(slug)
    if google_accounts:
        env["CANOPY_DELEGATED_GOOGLE"] = ",".join(google_accounts)
    # LAST, over the agent's own .env: a confined turn's profile is the runner's
    # decision, and nothing an agent provisions may switch it off.
    return {k: v for k, v in {**env, **extra}.items() if k not in withheld}


# Bounded retry for a transient transcript-POST failure (5xx/timeout/URLError).
# Small and short: this runs INLINE in the turn's own execution path (see
# run_claude's flush_transcript), so it must not itself become the thing that
# stalls a live turn for a long time.
TRANSCRIPT_POST_RETRIES = 3
TRANSCRIPT_POST_RETRY_SLEEP_SECONDS = 1.0


def _post_transcript_batch(turn_id: str, attempt_id: str, seq: int, lines: list[str]) -> bool:
    """Ship one already-byte-bounded batch, retrying a transient failure a few
    times with the SAME `batch_id` (never fabricating a new one per attempt —
    that would defeat the server's last-batch dedup, apps/harness/services.py,
    which is exactly what makes a same-id retry safe rather than a duplicate).

    Returns False iff the SERVER reports this turn's transcript as `truncated`
    (its per-turn size ceiling latched) — the caller should stop posting for
    the rest of THIS turn, since every further byte would be silently dropped
    server-side anyway. Returns True in every other case, including after
    exhausting retries on a genuinely failing batch: per the transcript
    contract (runner/ec2/README.md), a transcript failure must never
    fail the TURN, so a batch that never lands is logged and abandoned rather
    than raised, but posting continues for whatever comes next.

    `batch_id` is scoped to (turn, attempt, seq) rather than just (turn, seq):
    a resume-fallback retry (see `run_claude`) re-invokes this whole function
    with seq restarting at 1, and reusing a bare `f"{turn_id}:{seq}"` id would
    collide with the FIRST (failed-resume) attempt's batch 1 — the server's
    dedup treats a repeated batch_id as a lost-ack retry and silently no-ops
    it, which would drop the fresh attempt's transcript rather than the
    intended duplicate."""
    if SENSITIVE_DATA_MODE:
        # A sensitive-data box keeps its transcripts to itself: canopy-web
        # drops a sensitive turn's anyway, and the bytes are better never sent.
        return False
    if not lines:
        return True
    batch_id = f"{turn_id}:{attempt_id}:{seq}"
    body = {"lines": lines, "batch_id": batch_id}
    for attempt in range(1, TRANSCRIPT_POST_RETRIES + 1):
        try:
            status, payload = _api("POST", f"/turns/{turn_id}/transcript", body)
        except Exception as exc:  # noqa: BLE001 — a transcript hiccup must never fail the turn
            status, payload = 0, None
            _log(f"transcript POST turn={turn_id[:8]} batch={seq} attempt={attempt} raised: {exc}")
        if status == 200:
            if payload and payload.get("truncated"):
                _log(f"transcript POST turn={turn_id[:8]}: server reports truncated; "
                     "no further posts for this turn")
                return False
            return True
        if attempt < TRANSCRIPT_POST_RETRIES:
            _log(f"transcript POST turn={turn_id[:8]} batch={seq} -> {status}; "
                 f"retry {attempt}/{TRANSCRIPT_POST_RETRIES}")
            time.sleep(TRANSCRIPT_POST_RETRY_SLEEP_SECONDS)
    _log(f"transcript POST turn={turn_id[:8]} batch={seq} failed after "
         f"{TRANSCRIPT_POST_RETRIES} attempts; this slice is lost, continuing")
    return True


# --------------------------------------------------------------------------
# Turn executors: how this box drives an agent CLI through a turn
# --------------------------------------------------------------------------
# The CLI is WHICH agent program runs a turn (`claude-code`, `codex`:
# apps/harness/clis.py). The executor is HOW this runner drives it:
#
#   cli  `claude -p` + stream-json parsing (`run_claude`)          claude-code
#   acp  Agent Client Protocol to the Node adapter (`run_acp`)    claude-code
#
# Every operation the runner needs from "the thing that runs the agent CLI" is a
# method on `TurnExecutor`, and every place the runner's behaviour depends on the
# executor asks the instance `_executor()` returns — the only reader of
# RUNNER_EXECUTOR. A new way of driving a CLI is a new subclass registered in
# `_EXECUTORS`, never another `if RUNNER_EXECUTOR == ...` branch. Codex goes
# here as `CodexAppServerExecutor` (`codex app-server` over stdio, its protocol
# driver a `canopy_codex` package off the clone the way `canopy_acp` is ACP's; so would an
# Agent SDK executor.
#
# The executors live in this file, not a module beside it: the box runs
# cloud_runner.py as ONE file (seeded from Secrets Manager by runner.cfn.yaml,
# replaced whole by update_runner.sh), so a sibling module would never reach a
# box. A protocol driver lives in a package off the runner's clone, imported
# lazily (`_acp_core`), and each executor here is the thin class over it.
#
# What is the CLI's rather than the executor's stays off this interface, shared
# by both executors because both drive claude-code: the session store
# (`_resume_target_exists`, `_ship_transcript_rows`, `_TurnTail` read
# ~/.claude/projects), the credential cascade and its probe, and reading a cap
# or a sign-out out of a turn's text (`_is_usage_cap`, `_is_auth_required`).

class TurnExecutor(abc.ABC):
    """One way of driving an agent CLI through a turn.

    An executor keeps the live handle of each turn it runs (a process, a
    protocol connection) so a stop from another thread can reach it.
    """

    #: The RUNNER_EXECUTOR value that selects it (runner.cfn.yaml `RunnerExecutor`).
    name = ""
    #: The agent CLI it drives — apps/harness/clis.py's vocabulary.
    cli = "claude-code"
    #: Can a turn under it run a locked settings document (sensitive-data mode's
    #: permission profile, a confined turn's `--settings`)? A sensitive-data box
    #: runs only an executor that can.
    carries_settings = False

    @abc.abstractmethod
    def run_turn(self, prompt: str, turn_id: str, emit, *, cwd: pathlib.Path | None = None,
                 agent_slug: str | None = None,
                 resume_session_id: str | None = None) -> tuple[bool, str, str]:
        """Start the turn — resuming `resume_session_id` when it exists here, else
        fresh — and run it to its end. Returns (ok, final_text, cli_session_id).

        While it runs it must: `emit` live events in the ledger's shapes
        (`assistant`, `tool_start`, `tool_end`); call `_announce_session` the moment
        it learns the CLI's session id; register its live handle so `live()` finds
        it; end early once `stop_requested(turn_id)`; and, when the CLI refuses
        for a usage cap, leave the cap's wording in `final_text` (and an exact reset
        in `_CAP_RESET_HINT`) so `execute_prompt` fails over down the cascade.
        """

    @abc.abstractmethod
    def live(self, turn_id: str):
        """The handle a stop reaches for a turn this executor is running, or None.
        Called under `_STOP_LOCK`, so it must not block or take that lock."""

    @abc.abstractmethod
    def interrupt(self, turn_id: str, handle, *, escalate: bool, waited: float) -> bool:
        """A person's stop. The first asks politely; one `escalate`s after the turn
        ignored it for `waited` seconds. Never raises, never blocks."""

    def prepare(self) -> None:
        """At bootstrap: install what this executor needs that the box may lack.
        Best effort — a failure degrades, it never stops the box."""

    def check_packages(self) -> None:
        """Health: report (`_set_check`) whether what it imports off the clone did."""


class ClaudePrintExecutor(TurnExecutor):
    """`claude -p --output-format stream-json`, one process per turn."""

    name = "cli"
    carries_settings = True

    def run_turn(self, prompt, turn_id, emit, *, cwd=None, agent_slug=None,
                 resume_session_id=None):
        return run_claude(prompt, turn_id, emit, cwd=cwd, agent_slug=agent_slug,
                          resume_session_id=resume_session_id)

    def live(self, turn_id):
        # `_register_cli_proc` keeps the process under `_STOP_LOCK`, so a stop that
        # beats the spawn is caught there and signalled exactly once.
        return _CLI_PROCS.get(turn_id)

    def interrupt(self, turn_id, handle, *, escalate, waited):
        # SIGINT, then SIGTERM, then SIGKILL, by how long the stop was ignored
        # (`_signal_cli`). `request_stop` stamps the first delivery's time and
        # passes `waited` 0 only on that one, so the SIGINT goes out once.
        return _signal_cli(turn_id, handle, waited=waited, first=waited == 0)


class AcpExecutor(TurnExecutor):
    """ACP over `claude-agent-acp`, through canopy_acp. Without canopy_acp it runs
    the turn as `claude -p` (`run_acp`), so a stop asks both executors."""

    name = "acp"
    # The adapter runs in bypassPermissions and takes no settings document.
    carries_settings = False

    def run_turn(self, prompt, turn_id, emit, *, cwd=None, agent_slug=None,
                 resume_session_id=None):
        return run_acp(prompt, turn_id, emit, cwd=cwd, agent_slug=agent_slug,
                       resume_session_id=resume_session_id)

    def live(self, turn_id):
        return _acp_agent_for(turn_id)

    def interrupt(self, turn_id, handle, *, escalate, waited):
        if escalate:
            _log(f"turn {turn_id[:8]} ignored its stop for {waited:.0f}s; closing it")
            _close_acp_later(turn_id, handle)
            return True
        return stop_turn(turn_id)

    def prepare(self):
        _install_acp_adapter()

    def check_packages(self):
        _set_check("packages.acp", *(
            ("ok", "") if _acp_core() is not None
            else ("fail", "canopy_acp did not import: turns fall back to claude -p and cannot be stopped")))


#: The executor a box runs when RUNNER_EXECUTOR names none it knows.
DEFAULT_EXECUTOR = ClaudePrintExecutor.name
#: Every executor, by RUNNER_EXECUTOR value. A stop asks them in this order.
_EXECUTORS: dict[str, TurnExecutor] = {
    e.name: e for e in (AcpExecutor(), ClaudePrintExecutor())
}


def _executor() -> TurnExecutor:
    """The executor this box runs its turns on: RUNNER_EXECUTOR, resolved."""
    return _EXECUTORS.get(RUNNER_EXECUTOR) or _EXECUTORS[DEFAULT_EXECUTOR]


# --------------------------------------------------------------------------
# ACP executor
# --------------------------------------------------------------------------
# `claude -p` + stream-json parsing is canopy's own protocol, hand-rolled. ACP
# is the standard that already specifies it — tool-call lifecycle with a status,
# streamed reply text, thinking, tokens, rate limits — and it is what emdash
# itself runs (`@agentclientprotocol/claude-agent-acp` wrapping the Agent SDK).
#
# Adopted HERE and not on the laptop because the cloud box has no emdash to
# supervise it: a canopy-spawned ACP session on a laptop would be invisible to
# emdash, which costs the jump-in that makes the laptop worth running.
#
# Default OFF. `claude -p` is the proven path and stays the default until this
# has run real turns on a real box; flip with RUNNER_EXECUTOR=acp.
RUNNER_EXECUTOR = os.environ.get("RUNNER_EXECUTOR", DEFAULT_EXECUTOR).strip().lower()

# ── Sensitive-data mode ──
# `RUNNER_DATA_MODE=sensitive_data`: every model call this box makes goes to ONE
# credential, the bundle's API-key slot, which holds the ZDR API key (an Anthropic
# organisation with zero data retention). Box logins and subscriptions are never
# used (a subscription is never ZDR), and there is no fallback: a capped key waits.
# Every turn runs under a locked permission profile (no shell, no file writes, no
# web, no subagents, only canopy-web's MCP), with telemetry, error reporting and
# non-essential model calls off; the turn's caller envelope, profile and, for a
# confined turn, its transcript are deleted when it ends -- except a sensitive
# conversation's own session, kept for its next turn until the conversation has been
# idle for a day or is closed (`kept_resume`, `sweep_kept_conversations`).
#
# canopy cannot see which key this box uses. The box REPORTS its mode on every
# heartbeat (`data_mode`, plus a hash of the config it produced), and canopy-web
# counts a person's `sensitive_data` declaration only while that report says
# `sensitive_data` — a box declared for sensitive data but not running in
# sensitive-data mode takes no sensitive work.
#
# Any other non-empty value (a typo, the retired `zdr`) fails closed, never open: it
# locks the box down just the same, reports itself as what it is, which no flag
# accepts, fails health (`claude.sensitive_data`) and claims no turn at all
# (`_data_mode_refused`).
RUNNER_DATA_MODE = os.environ.get("RUNNER_DATA_MODE", "").strip().lower()
SENSITIVE_DATA = "sensitive_data"
SENSITIVE_DATA_MODE = bool(RUNNER_DATA_MODE)
#: The kind of credential a sensitive-data box uses: the ZDR API key (`_is_api_key`
#: labels), a zero-data-retention organisation's. In an older bundle, its one API-key slot.
ZDR_KEY_LABEL = "api-key"
#: What every sensitive-data turn's environment carries.
SENSITIVE_DATA_ENV = {
    "DISABLE_TELEMETRY": "1",
    "DISABLE_ERROR_REPORTING": "1",
    "DISABLE_NON_ESSENTIAL_MODEL_CALLS": "1",
    "CLAUDE_CODE_DISABLE_TERMINAL_TITLE": "1",
    "DISABLE_AUTOUPDATER": "1",
    # The canopy plugin's SessionStart hook (fleet_session_start_update.py) would
    # otherwise git-fetch its marketplaces at the start of every turn.
    "CANOPY_FLEET_AUTOUPDATE": "0",
}
#: The name the turn's canopy-web MCP server is given in its `--mcp-config`. The
#: canopy plugin's own server is `canopy-web` in plugin `canopy`, whose tools Claude
#: Code names `mcp__plugin_canopy_canopy-web__<tool>`; giving the strict config's
#: server this name keeps every tool name, so the allow list above, a confined profile's
#: own rules and the agents' skills read the same.
SENSITIVE_DATA_MCP_SERVER = "plugin_canopy_canopy-web"
#: What a confined session with no token of its own sends (the canopy plugin's
#: headers helper sends the same): canopy-web refuses it, as it should.
CONFINED_NO_MCP_TOKEN = "cct_missing-confined-session-token"
#: The only tools a sensitive-data turn may call (dontAsk: anything unlisted is
#: refused, never asked). canopy-web's MCP is the only MCP server, and it reaches a host's data
#: through canopy's gateway, as the visitor.
SENSITIVE_DATA_ALLOW = ("Read", "Grep", "Glob", "Skill", "ToolSearch", "TodoWrite",
                        "mcp__plugin_canopy_canopy-web__*")
#: Denied outright, whatever a confined profile allows: each is a way for what a
#: turn read to leave the box (a shell, a file, the web, a subagent, a later session).
SENSITIVE_DATA_DENY = ("Bash", "Write", "Edit", "NotebookEdit", "WebFetch", "WebSearch", "Agent",
                       "Task", "CronCreate", "CronDelete", "CronList", "ScheduleWakeup",
                       "RemoteTrigger")
if SENSITIVE_DATA_MODE and not (RUNNER_EXECUTOR in _EXECUTORS
                                and _EXECUTORS[RUNNER_EXECUTOR].carries_settings):
    # An executor that cannot carry a settings document cannot carry the locked
    # profile (the ACP adapter runs in bypassPermissions). Sensitive-data turns
    # run `claude -p`.
    RUNNER_EXECUTOR = DEFAULT_EXECUTOR


def _data_mode_refused() -> bool:
    """A `RUNNER_DATA_MODE` canopy does not know: the box claims nothing, rather
    than run as an ordinary box or as a sensitive-data box nobody meant."""
    return RUNNER_DATA_MODE not in ("", SENSITIVE_DATA)


def _rule_tool(rule: str) -> str:
    """`Bash(git log *)` -> `Bash`; `mcp__x__*` -> itself."""
    return str(rule).split("(", 1)[0].strip()


#: Tools that read a path, scoped on a sensitive-data box by `Read(path)` rules (which
#: Claude Code applies to Grep and Glob too) instead of granted whole.
_SENSITIVE_DATA_READ_TOOLS = ("Read", "Grep", "Glob")


def _abs_read_rule(path, suffix: str = "") -> str:
    """`Read(//abs/path<suffix>)`: `//` anchors an absolute path in a permission rule."""
    return f"Read(/{os.path.realpath(str(path))}{suffix})"


def _sensitive_data_read_denies() -> list[str]:
    """What no sensitive-data turn's read tools may open, whatever it is allowed:
    every Claude transcript on the box (the CLI writes and resumes its own without a
    tool call), the conversations this box keeps, and every other per-turn or box
    secret under ~/.canopy and ~/.claude — profiles, chat keys, scoped and agent
    tokens, delegations, the device key, the runner's own state, the per-turn env
    root, the box-wide logs and session sidecars. A rule only governs a tool call,
    so none of this stops Claude Code or the runner reading its own files."""
    home = pathlib.Path.home()
    claude = _claude_home()
    dirs = [KEPT_ROOT, PROFILE_ROOT, CHAT_KEY_ROOT, SCOPED_TOKEN_ROOT, AGENT_TOKEN_ROOT,
            home / ".canopy" / "delegated", home / ".canopy" / "device-key",
            home / ".canopy-runner", claude / "canopy", claude / "todos",
            claude / "file-history", claude / "session-env", CALLER_ROOT / "pending",
            home / ".ssh", home / ".aws", home / ".config"]
    env_root = _turn_env_root(create=False)
    if env_root is not None:
        dirs.append(env_root)
    rules = [_abs_read_rule(CLAUDE_PROJECTS_HOME, "/**/*.jsonl")]
    rules += [_abs_read_rule(d, "/**") for d in dirs]
    rules += [_abs_read_rule(f) for f in (STATE_FILE, claude / "history.jsonl",
                                          claude / ".credentials.json", home / ".claude.json")]
    return rules


def _sensitive_data_turn_reads(cwd, caller_path, sessions=()) -> tuple[list[str], list[str]]:
    """(allow, deny) read rules for one sensitive-data turn: its read tools reach its
    own working directory, the oversized tool output of ITS OWN sessions (`sessions`:
    every Claude session the turn has opened or resumed so far, `_claude_cmd`) and its
    own caller envelope. Never another session's tool output in the same directory —
    a fork's source conversation's among them.

    Denied by pattern (`native_permissions.reach_denies`): every other directory's
    sessions, every session of its own directory but its own, every caller envelope
    but its own. By pattern, not by what is on disk when the rules are written, so a
    session or envelope another turn makes later is covered too. A deny holds where
    the allow list does not: an `@path` in a prompt is read with no tool call,
    honouring deny rules alone. Raises ConfineError when the rules cannot be built."""
    try:
        from canopy_runner import native_permissions  # noqa: PLC0415
    except Exception as exc:  # noqa: BLE001
        raise ConfineError(f"the read rules need canopy_runner ({exc})") from exc
    own_project = CLAUDE_PROJECTS_HOME / native_permissions.project_dir_name(str(cwd))
    sids = [s for s in dict.fromkeys(sessions or ()) if s and _KEPT_ID.fullmatch(s)]
    allow = [_abs_read_rule(cwd, "/**")]
    allow += [_abs_read_rule(own_project, f"/{sid}/tool-results/**") for sid in sids]
    if caller_path:
        allow.append(_abs_read_rule(caller_path))
    deny = native_permissions.reach_denies(
        "Read", cwd=str(cwd), caller_path=str(caller_path) if caller_path else None,
        sessions=sids, claude_projects=os.path.realpath(str(CLAUDE_PROJECTS_HOME)),
        caller_dir=os.path.realpath(str(CALLER_ROOT)))
    return allow, deny


def sensitive_data_settings(confined: dict | None = None, *, cwd=None,
                            caller_path=None, sessions=(), attachment_dir=None) -> dict:
    """The `--settings` document for a sensitive-data turn: the locked profile, narrowed
    further by a confined turn's own rules when it has them
    (`native_permissions.cli_settings`).

    Deny is the union, plus every read no turn here may make
    (`_sensitive_data_read_denies`). Allow is the confined turn's own list when it has
    one (its profile decides), minus anything `SENSITIVE_DATA_DENY` holds;
    otherwise `SENSITIVE_DATA_ALLOW`. Either way a read tool granted whole is granted
    only inside the turn's own working directory (`cwd`; and its caller envelope,
    `caller_path`) and its own sessions' tool output (`sessions`), never the box's
    other conversations, and every other turn's envelope and every other session are
    denied by pattern (`_sensitive_data_turn_reads`). Bypass and auto mode are
    disabled and unlisted tools are refused.

    `attachment_dir` is where a private conversation's files for this turn were put
    (inside `cwd`): Read is allowed there whatever the profile grants, as the
    caller envelope is — they are the person's words, sent for this turn.
    """
    doc = dict(confined or {})
    perms = dict(doc.get("permissions") or {})
    allow = perms.get("allow") if confined else None
    allow = (list(SENSITIVE_DATA_ALLOW) if allow is None
             else [a for a in allow if _rule_tool(a) not in SENSITIVE_DATA_DENY])
    deny = {*SENSITIVE_DATA_DENY, *(perms.get("deny") or []), *_sensitive_data_read_denies()}
    if any(a in _SENSITIVE_DATA_READ_TOOLS for a in allow):
        allow = [a for a in allow if a not in _SENSITIVE_DATA_READ_TOOLS]
        if cwd is not None:
            reads, others = _sensitive_data_turn_reads(cwd, caller_path, sessions)
            allow += reads
            deny |= set(others)
    elif cwd is not None:
        deny |= set(_sensitive_data_turn_reads(cwd, caller_path, sessions)[1])
    if attachment_dir is not None:
        allow.append(_abs_read_rule(attachment_dir, "/**"))
    perms.update({
        "defaultMode": "dontAsk",
        "disableAutoMode": "disable",
        "disableBypassPermissionsMode": "disable",
        "allow": list(dict.fromkeys(allow)),
        "deny": sorted(deny),
    })
    doc["permissions"] = perms
    doc["env"] = {**(doc.get("env") or {}), **SENSITIVE_DATA_ENV}
    return doc


def sensitive_data_posture() -> dict:
    """What this box reports about its data mode on every heartbeat: the mode, and a
    hash of what it produces (the settings document, the executor, the credential
    labels in its cascade -- never a value), so a change shows as a change."""
    if not SENSITIVE_DATA_MODE:
        return {"data_mode": ""}
    material = json.dumps({
        "mode": RUNNER_DATA_MODE,
        "settings": sensitive_data_settings(),
        "executor": _executor().name,
        "credentials": [c[0] for c in _CLAUDE_CREDS],
        "egress": RUNNER_EGRESS,
    }, sort_keys=True)
    return {"data_mode": RUNNER_DATA_MODE,
            "data_mode_hash": hashlib.sha256(material.encode()).hexdigest()[:16]}


def sensitive_data_readiness() -> tuple[bool, str]:
    """(ready, note) for sensitive-data mode: the mode is one canopy knows, and the one
    credential is staged. A box that cannot run sensitive-data turns says so instead
    of claiming them."""
    if not SENSITIVE_DATA_MODE:
        return True, ""
    if _data_mode_refused():
        return False, (f"RUNNER_DATA_MODE={RUNNER_DATA_MODE!r} is not a mode canopy knows: the "
                       f"mode is {SENSITIVE_DATA!r}. This box takes no turn until it is set right")
    labels = [c[0] for c in _CLAUDE_CREDS]
    if not labels or not all(_is_api_key(lb) for lb in labels):
        return False, ("Sensitive-data mode runs only on API keys (a zero-data-retention "
                       "organisation's), and none is staged")
    if not EGRESS_LOCKED:
        return False, ("Sensitive-data mode needs egress locked, and this runner was started open "
                       "(root locks a sensitive-data box's runners at its next start: "
                       "systemctl restart canopy-runners)")
    status, detail = egress_probe()
    if status != "ok":
        return False, f"Sensitive-data mode needs egress locked, and the lock is not holding: {detail}"
    return True, ""


#: This runner's egress setting (`RUNNER_EGRESS`, from box.env via its env file);
#: root sets up the proxy and rules (`apply_egress`), this process only checks them.
RUNNER_EGRESS = os.environ.get("RUNNER_EGRESS", "").strip().lower()
EGRESS_LOCKED = bool(RUNNER_EGRESS)
#: A public address nothing on the allowlist resolves to; a direct connection to
#: it must be refused by CANOPY-EGRESS. Overridable for a test.
EGRESS_PROBE_ADDR = (os.environ.get("CANOPY_EGRESS_PROBE_HOST", "1.1.1.1"), 443)
EGRESS_PROBE_TTL = 60.0
_EGRESS_PROBE: dict = {}


def egress_probe(connect=socket.create_connection, now=time.time) -> tuple[str, str]:
    """("ok"|"fail", detail) for a locked box, cached a minute: the proxy answers on
    loopback, and a direct connection out is refused. ("ok", "egress open") when
    not locked."""
    if not EGRESS_LOCKED:
        return "ok", "egress open"
    hit = _EGRESS_PROBE.get("result")
    if hit and now() - _EGRESS_PROBE.get("at", 0.0) < EGRESS_PROBE_TTL:
        return hit
    result = ("ok", f"locked: out only through the proxy on {EGRESS_PROXY_URL}")
    try:
        connect(("127.0.0.1", EGRESS_PORT), timeout=2).close()
    except OSError as exc:
        result = ("fail", f"the egress proxy is not answering on {EGRESS_PROXY_URL} ({exc})")
    else:
        try:
            connect(EGRESS_PROBE_ADDR, timeout=3).close()
            result = ("fail", f"a direct connection to {EGRESS_PROBE_ADDR[0]} got out: "
                      "the egress rules are not in place (systemctl restart canopy-runners)")
        except OSError:
            pass
    _EGRESS_PROBE.update(result=result, at=now())
    return result


def _egress_check() -> None:
    if not EGRESS_LOCKED and not SENSITIVE_DATA_MODE:
        with _HEALTH_LOCK:
            _HEALTH.pop("egress", None)
        return
    status, detail = egress_probe()
    if not EGRESS_LOCKED:
        status, detail = "fail", "egress open, and sensitive-data mode needs it locked (RunnerEgress=locked)"
    _set_check("egress", status, detail)


def _data_mode_check() -> None:
    """`claude.sensitive_data`: whether this box can run in the mode it was given.
    Absent on an ordinary box."""
    if not RUNNER_DATA_MODE:
        with _HEALTH_LOCK:
            _HEALTH.pop("claude.sensitive_data", None)
        return
    ok, note = sensitive_data_readiness()
    _set_check("claude.sensitive_data", "ok" if ok else "fail", note or "sensitive-data mode")


def _sensitive_data_settings_file(turn: dict, confined_path: str | None, *, cwd=None,
                                  caller_path=None, sessions=(), attachment_dir=None) -> str:
    """Write this sensitive-data turn's settings (merging a confined turn's own, and
    scoping its reads to `cwd`, its `caller_path` and its own `sessions`) and return
    the path. Written whole or not at all (a half-written file would be read as no
    rules). Rewritten each time the turn opens another session (`_claude_cmd`).
    Raises ConfineError: a sensitive-data turn without its profile is not run."""
    confined = None
    if confined_path:
        try:
            confined = json.loads(pathlib.Path(confined_path).read_text())
        except (OSError, ValueError) as exc:
            raise ConfineError(f"could not read the turn's permission layer: {exc}") from exc
    path = PROFILE_ROOT / f"cloud-{turn['id']}.sensitive-data-settings.json"
    try:
        _write_private_atomic(path, sensitive_data_settings(
            confined, cwd=cwd, caller_path=caller_path, sessions=sessions,
            attachment_dir=attachment_dir))
    except OSError as exc:
        raise ConfineError(f"could not write the sensitive-data permission profile: {exc}") from exc
    return str(path)


def _sensitive_data_mcp_config(turn: dict) -> str:
    """Write this sensitive-data turn's MCP config and return the path: canopy-web's
    server alone, passed with
    `--strict-mcp-config` so no other server loads.

    It reproduces what the canopy plugin's own server does for a confined session:
    the same server and tool names (`SENSITIVE_DATA_MCP_SERVER`), and the session's
    own caller token from its profile as the bearer, never a person's PAT. The URL
    is this box's canopy-web (`BASE_URL`), the one host its egress lock lets out.
    Raises ConfineError: a sensitive-data turn whose MCP cannot be pinned is not run."""
    token = str(turn.get("mcp_token") or "") or CONFINED_NO_MCP_TOKEN
    doc = {"mcpServers": {SENSITIVE_DATA_MCP_SERVER: {
        "type": "http", "url": f"{BASE_URL.rstrip('/')}/api/mcp/",
        "headers": {"Authorization": f"Bearer {token}"}}}}
    path = PROFILE_ROOT / f"cloud-{turn['id']}.mcp.json"
    try:
        _write_private(path, doc)
    except OSError as exc:
        raise ConfineError(f"could not write the sensitive-data MCP config: {exc}") from exc
    return str(path)


#: What a sensitive-data turn leaves under PROFILE_ROOT, by suffix after `cloud-<turn>`.
_SENSITIVE_DATA_PROFILE_SUFFIXES = (".json", ".settings.json", ".sensitive-data-settings.json",
                                    ".mcp.json")


def _claude_home() -> pathlib.Path:
    """The Claude config directory whose `projects` holds transcripts."""
    return CLAUDE_PROJECTS_HOME.parent


def _unlink_or_rmtree(path: pathlib.Path) -> None:
    try:
        if path.is_dir() and not path.is_symlink():
            shutil.rmtree(path)
        else:
            path.unlink(missing_ok=True)
    except OSError as exc:
        _log(f"warn: sensitive-data mode: could not delete {path}: {exc}")


def _sensitive_data_box_wide() -> list[pathlib.Path]:
    """Files every session on this box appends to, whatever turn it is, that can
    hold what a turn read. On a sensitive-data box every turn is sensitive, so they
    go whole: the canopy plugin's PostToolUse hook logs each MCP call's arguments
    to `canopy/session-log.jsonl` (it has no switch to turn that off), and Claude
    Code keeps prompt history in `history.jsonl`."""
    home = _claude_home()
    return [home / "canopy" / "session-log.jsonl", home / "history.jsonl"]


def _session_paths(workdir: pathlib.Path, sid: str, *, keep_resumable: bool = False) -> list[pathlib.Path]:
    """What one Claude session leaves on this box: its transcript and sidecar
    directory (`tool-results/` holds whole tool outputs the transcript points at),
    its todos, file history and session env. `keep_resumable` leaves out the first
    two, which are what `--resume` reads."""
    if not sid or not re.fullmatch(r"[0-9A-Za-z-]{1,64}", sid):
        return []
    project = CLAUDE_PROJECTS_HOME / _encode_project_dir(workdir)
    home = _claude_home()
    paths = [] if keep_resumable else [project / f"{sid}.jsonl", project / sid]
    paths += [home / "file-history" / sid, home / "session-env" / sid]
    paths += sorted((home / "todos").glob(f"{glob.escape(sid)}*"))
    return paths


def _sensitive_data_forget_turn(turn_id: str, cwd: pathlib.Path | None, session_ids,
                                confined: bool, keep: str = "", attachments: str = "") -> None:
    """After a sensitive-data turn, however it ended: delete what it left on disk that
    can hold what it read -- the caller envelope, its profiles and MCP config, the
    box-wide logs (`_sensitive_data_box_wide`) and, for a confined turn, every session
    it opened or resumed (`session_ids`: one per credential it tried): each one's
    transcript, its sidecar directory, its todos, file history and session env, and
    the turn's stderr logs. A turn-id scratch directory goes whole.

    `keep` is the session a SENSITIVE CONVERSATION keeps for its next turn
    (`keep_conversation`): of it, only the transcript and sidecar stay, until the
    conversation has been idle for SENSITIVE_KEEP_IDLE_SECONDS or is closed
    (`sweep_kept_conversations`). An ordinary conversation's own transcript stays
    while the conversation can resume it, and is swept with its work directory.

    `attachments` is the directory a private conversation's files were fetched into
    for this turn (`_sensitive_attachment_dir`): it goes whole, and so does its parent
    once empty. What the agent read of them stays only in the kept transcript, which
    lives no longer than the conversation's own kept session."""
    if not SENSITIVE_DATA_MODE:
        return
    paths = [CALLER_ROOT / f"{turn_id}.json"]
    if attachments:
        paths.append(pathlib.Path(attachments))
    if cwd is not None:
        paths.append(_sensitive_attachment_dir(cwd, turn_id))
    paths += [PROFILE_ROOT / f"cloud-{turn_id}{suffix}" for suffix in _SENSITIVE_DATA_PROFILE_SUFFIXES]
    paths += _sensitive_data_box_wide()
    if confined:
        workdir = cwd if cwd is not None else pathlib.Path(WORK_DIR) / turn_id[:8]
        sids = [session_ids] if isinstance(session_ids, str) else list(session_ids or ())
        for sid in dict.fromkeys(s for s in sids if s):
            paths += _session_paths(workdir, sid, keep_resumable=bool(keep) and sid == keep)
        paths += [workdir / "stderr.log", workdir / "stderr.resume-retry.log"]
        if workdir == pathlib.Path(WORK_DIR) / turn_id[:8]:
            paths.append(workdir)  # a scratch directory nothing else uses
    for path in paths:
        _unlink_or_rmtree(path)
    for path in {pathlib.Path(attachments).parent if attachments else None,
                 (pathlib.Path(cwd) / SENSITIVE_ATTACHMENT_DIRNAME) if cwd is not None else None}:
        if path is not None:
            with contextlib.suppress(OSError):
                path.rmdir()  # only when no other turn's files are in it


# ── a sensitive conversation keeps its own Claude session between turns ───────
# Every turn of
# a sensitive conversation is confined to the same profile for the same people,
# so the rule that a confined turn is never resumed (which keeps a staff turn's
# context out of a partner's on an email thread) protects nothing inside one. The
# box keeps that conversation's last session -- its transcript and sidecar, nothing
# else -- and the next turn resumes it when this box ran it, in the same profile
# for the same agent, and the transcript is still here. Otherwise the turn starts
# fresh and is told so (`conversation.starts_fresh` in its envelope): canopy-web
# keeps no copy of the words it could hand back.
#
# Which session belongs to which conversation is recorded HERE, one file per
# conversation under KEPT_ROOT, not on canopy-web: the box is the only place the
# transcript exists, so it alone can say whether it can still be resumed, and
# canopy-web learns nothing new about a sensitive conversation. A record goes, with
# its transcript, when the conversation has been idle for SENSITIVE_KEEP_IDLE_SECONDS
# or canopy-web says it is closed (`/runners/{id}/kept-conversations`) -- checked
# every SENSITIVE_KEEP_SWEEP_SECONDS and at start.

#: How long a sensitive conversation's session stays on the box after its last turn.
SENSITIVE_KEEP_IDLE_SECONDS = float(os.environ.get("SENSITIVE_KEEP_IDLE_HOURS", "24")) * 3600
#: How often the box sweeps idle conversations and asks which are closed.
SENSITIVE_KEEP_SWEEP_SECONDS = float(os.environ.get("SENSITIVE_KEEP_SWEEP_SECONDS", "900"))
#: One `<chat session id>.json` per kept conversation.
KEPT_ROOT = pathlib.Path.home() / ".canopy" / "kept-conversations"
_KEPT_LOCK = threading.Lock()
#: Conversations a turn is running in right now (chat session id -> count): never swept.
_KEPT_BUSY: dict[str, int] = {}
_KEPT_STATE = {"at": 0.0}
_KEPT_ID = re.compile(r"[0-9A-Za-z-]{1,64}")


def _sensitive_conversation(turn: dict) -> str:
    """The chat session id when this confined turn is in a SENSITIVE conversation on
    a sensitive-data box (canopy-web's claim says `sensitive_conversation`); else ""."""
    if not SENSITIVE_DATA_MODE or not turn.get("sensitive_conversation") or _confined_profile(turn) is None:
        return ""
    conv = _chat_session_id(turn)
    return conv if _KEPT_ID.fullmatch(conv or "") else ""


def _page_conversation(turn: dict) -> str:
    """The chat session id when this confined turn is a HOST-PAGE CHAT on a
    sensitive-data box: a canopy chat held on a site's page (`page_site`, which
    canopy-web reads from the conversation, so every turn of it carries it), not
    marked sensitive. Like a sensitive conversation, every turn of it is confined
    to the same profile on the same site, and it is a chat (`chat_session_id`), never
    an email thread -- the staff-and-partner case the no-resume rule protects is an
    agent turn on a thread, which has no chat session. Unlike one, canopy-web does
    not restrict who may send into it to its people, so its kept session is resumed
    only by the caller who left it (`_kept_identity`); anyone else starts fresh."""
    if not SENSITIVE_DATA_MODE or _confined_profile(turn) is None or not page_site(turn)[0]:
        return ""
    conv = _chat_session_id(turn)
    return conv if _KEPT_ID.fullmatch(conv or "") else ""


def _kept_conversation(turn: dict) -> str:
    """The chat session id when this confined turn keeps and resumes its Claude
    session between turns -- a sensitive conversation, or a host-page chat -- else "".
    Only such a turn keeps or resumes a session, or is handed its attachments."""
    return _sensitive_conversation(turn) or _page_conversation(turn)


def _kept_caller(turn: dict) -> str:
    """Who is asking, as canopy-web's envelope names them (`who.user.id`, and for an
    agent asking on someone's behalf that person's id too): what a host-page chat's
    kept session is bound to. "" when the envelope names no one."""
    who = (turn.get("caller_context") or {}).get("who") or {}
    if not isinstance(who, dict):
        return ""
    user = who.get("user") if isinstance(who.get("user"), dict) else {}
    behalf = who.get("on_behalf_of") if isinstance(who.get("on_behalf_of"), dict) else {}
    behalf_user = behalf.get("user") if isinstance(behalf.get("user"), dict) else {}
    ids = [str(u.get("id")) for u in (user, behalf_user) if u.get("id") not in (None, "")]
    return "/".join(ids)


def _kept_record(conv: str) -> dict | None:
    try:
        rec = json.loads((KEPT_ROOT / f"{conv}.json").read_text())
    except (OSError, ValueError):
        return None
    return rec if isinstance(rec, dict) else None


def _kept_conversations() -> dict[str, dict | None]:
    """Every kept conversation's record, None for one that cannot be read."""
    out: dict[str, dict | None] = {}
    with contextlib.suppress(OSError):
        for path in sorted(KEPT_ROOT.glob("*.json")):
            out[path.stem] = _kept_record(path.stem) if _KEPT_ID.fullmatch(path.stem) else None
    return out


def _kept_identity(turn: dict, cwd: pathlib.Path) -> dict:
    """What must match for a turn to resume a kept session: the same profile,
    agent and directory (Claude Code finds a transcript by its cwd) -- and, outside a
    sensitive conversation (a host-page chat, `_page_conversation`), the same caller."""
    ident = {"capability": str((_confined_profile(turn) or {}).get("name") or ""),
             "agent": _turn_agent_slug(turn), "cwd": str(cwd)}
    if not _sensitive_conversation(turn):
        ident["caller"] = _kept_caller(turn)
    return ident


def _kept_expired(rec: dict, now: float) -> bool:
    try:
        return now - float(rec.get("last_used") or 0) >= SENSITIVE_KEEP_IDLE_SECONDS
    except (TypeError, ValueError):
        return True


def kept_resume(turn: dict, cwd: pathlib.Path | None, *, now: float | None = None) -> str:
    """The session this turn resumes: its sensitive conversation's kept one, when
    this box ran it, in the same profile for the same agent, it is not past its
    idle deadline and its transcript is still here. "" starts fresh."""
    conv = _kept_conversation(turn)
    if not conv or cwd is None or _kept_identity(turn, cwd).get("caller") == "":
        return ""
    rec = _kept_record(conv)
    if not rec:
        return ""
    now = time.time() if now is None else now
    sid = str(rec.get("cli_session_id") or "")
    same = all(rec.get(k) == v for k, v in _kept_identity(turn, cwd).items())
    if not same or _kept_expired(rec, now) or not _resume_target_exists(cwd, sid):
        return ""
    return sid


def keep_conversation(turn: dict, cwd: pathlib.Path | None, cli_session_id: str, *,
                      now: float | None = None) -> str:
    """After a turn in a sensitive conversation: record `cli_session_id` as the
    conversation's session for its next turn, and forget the one it replaces.
    Returns the id kept, or "" when there is nothing to keep (not such a turn, or
    no transcript), which leaves the previous record as it was."""
    conv = _kept_conversation(turn)
    if (not conv or cwd is None or _kept_identity(turn, cwd).get("caller") == ""
            or not _KEPT_ID.fullmatch(cli_session_id or "")
            or not _resume_target_exists(cwd, cli_session_id)):
        return ""
    now = time.time() if now is None else now
    with _KEPT_LOCK:
        if _SHUTTING_DOWN:
            # The box is powering off: nothing is kept past it, and a turn that
            # finishes now must not undo the wipe (`_finish_stop`). Its session goes
            # with the rest of what it left (`_sensitive_data_forget_turn`).
            return ""
        old = _kept_record(conv)
        _write_private(KEPT_ROOT / f"{conv}.json",
                       {"cli_session_id": cli_session_id, "last_used": now,
                        **_kept_identity(turn, cwd)})
    if old and (old.get("cli_session_id"), old.get("cwd")) != (cli_session_id, str(cwd)):
        _forget_kept_session(old)
    return cli_session_id


def _forget_kept_session(rec: dict) -> None:
    cwd = rec.get("cwd")
    if isinstance(cwd, str) and cwd:
        for path in _session_paths(pathlib.Path(cwd), str(rec.get("cli_session_id") or "")):
            _unlink_or_rmtree(path)


def _kept_busy(conv: str, delta: int) -> None:
    if not conv:
        return
    with _KEPT_LOCK:
        n = _KEPT_BUSY.get(conv, 0) + delta
        if n > 0:
            _KEPT_BUSY[conv] = n
        else:
            _KEPT_BUSY.pop(conv, None)


#: canopy-web's answers to the kept-conversations ask that mean this box may keep
#: nothing: it no longer signs in (401), may not ask (403) or is retired (404).
KEPT_REFUSED_STATUSES = (401, 403, 404)


def sweep_kept_conversations(runner_id: str = "", *, now: float | None = None) -> int:
    """Forget every kept conversation that has been idle past its deadline, whose
    transcript is gone, or that canopy-web says is closed (asked only with a
    `runner_id`; an unanswered ask closes nothing, but a refusal —
    `KEPT_REFUSED_STATUSES`, a retired box among them — closes them all). A
    conversation a turn is running in is left alone, and so is one whose record
    changed while canopy-web was asked (a turn finished in it and kept a newer
    session). Returns how many were forgotten."""
    if not SENSITIVE_DATA_MODE:
        return 0
    now = time.time() if now is None else now
    kept = _kept_conversations()
    if not kept:
        return 0
    closed: set[str] = set()
    if runner_id:
        status, reply = _api("POST", f"/runners/{runner_id}/kept-conversations",
                             {"session_ids": sorted(c for c, r in kept.items() if r)})
        if status in KEPT_REFUSED_STATUSES:
            closed = set(kept)
            _log(f"sensitive-data mode: canopy-web refused the kept-conversation ask "
                 f"({status}); forgetting every kept conversation")
        elif status == 200 and isinstance(reply, dict) and isinstance(reply.get("open"), list):
            closed = set(kept) - {str(c) for c in reply["open"]}
    forgotten = 0
    for conv, rec in kept.items():
        with _KEPT_LOCK:
            if conv in _KEPT_BUSY:
                continue
            if rec != (_kept_record(conv) if _KEPT_ID.fullmatch(conv) else None):
                continue  # a turn kept a newer session since it was read: the next sweep judges it
            if not rec:
                why = "unreadable"
            elif conv in closed:
                why = "closed"
            elif _kept_expired(rec, now):
                why = "idle"
            elif not _resume_target_exists(pathlib.Path(str(rec.get("cwd") or "/")),
                                           str(rec.get("cli_session_id") or "")):
                why = "gone"
            else:
                continue
            if rec:
                _forget_kept_session(rec)
            _unlink_or_rmtree(KEPT_ROOT / f"{conv}.json")
        forgotten += 1
        _log(f"sensitive-data mode: forgot conversation {conv[:8]}'s session ({why})")
    return forgotten


def maybe_sweep_kept(runner_id: str, *, now: float | None = None) -> bool:
    """`sweep_kept_conversations`, every SENSITIVE_KEEP_SWEEP_SECONDS. Called from the
    claiming thread after a heartbeat. Never raises; True when it swept."""
    if not SENSITIVE_DATA_MODE:
        return False
    now = time.time() if now is None else now
    if _KEPT_STATE["at"] and now - _KEPT_STATE["at"] < SENSITIVE_KEEP_SWEEP_SECONDS:
        return False
    _KEPT_STATE["at"] = now
    try:
        sweep_kept_conversations(runner_id, now=now)
    except Exception as exc:  # noqa: BLE001 — a sweep must never cost the beat
        _log(f"sensitive-data mode: kept-conversation sweep failed ({exc})")
    return True


def forget_all_kept_conversations(why: str) -> int:
    """Forget every kept conversation now, busy or not: the box is going away (its
    system is shutting down) or canopy-web will no longer have it (retired). Returns
    how many were forgotten."""
    if not SENSITIVE_DATA_MODE:
        return 0
    forgotten = 0
    with _KEPT_LOCK:
        for conv, rec in _kept_conversations().items():
            if rec:
                _forget_kept_session(rec)
            _unlink_or_rmtree(KEPT_ROOT / f"{conv}.json")
            forgotten += 1
    if forgotten:
        _log(f"sensitive-data mode: forgot {forgotten} kept conversation(s) ({why})")
    return forgotten


def _kept_files() -> set[pathlib.Path]:
    """The transcript and sidecar of every conversation still kept."""
    out: set[pathlib.Path] = set()
    for rec in _kept_conversations().values():
        sid, cwd = str((rec or {}).get("cli_session_id") or ""), (rec or {}).get("cwd")
        if isinstance(cwd, str) and cwd and _KEPT_ID.fullmatch(sid):
            project = CLAUDE_PROJECTS_HOME / _encode_project_dir(pathlib.Path(cwd))
            out |= {project / f"{sid}.jsonl", project / sid}
    return out


def sensitive_data_sweep_leftovers() -> int:
    """At start, before any turn and after `sweep_kept_conversations`: what a turn
    that died with the process (a crash, a kill, a reboot) left behind, which its own
    cleanup never reached. Every caller envelope, every turn profile, every
    transcript and session sidecar under CLAUDE_PROJECTS_HOME but a kept
    conversation's (`_kept_files`), the todos, file history and session envs, the
    box-wide logs and the stderr logs under WORK_DIR. Returns how many were removed."""
    if not SENSITIVE_DATA_MODE:
        return 0
    home = _claude_home()
    keep = _kept_files()
    keep_dirs = {p.parent for p in keep}
    found: list[pathlib.Path] = []
    found += sorted(CALLER_ROOT.glob("*.json")) + sorted(PROFILE_ROOT.glob("cloud-*"))
    for project in sorted(CLAUDE_PROJECTS_HOME.glob("*")) if CLAUDE_PROJECTS_HOME.is_dir() else []:
        if project in keep_dirs:
            found += [p for p in sorted(project.glob("*")) if p not in keep]
        else:
            found.append(project)
    for parent in (home / "todos", home / "file-history", home / "session-env"):
        found += sorted(parent.glob("*")) if parent.is_dir() else []
    found += [p for p in _sensitive_data_box_wide() if p.exists()]
    work = pathlib.Path(WORK_DIR)
    for pattern in ("*/stderr*.log", "sessions/*/stderr*.log", "agents/*/*/stderr*.log"):
        found += sorted(work.glob(pattern))
    for path in found:
        _unlink_or_rmtree(path)
    if found:
        _log(f"sensitive-data mode: removed {len(found)} leftover(s) from before this start")
    return len(found)

# No time limit on an ACP turn, like `claude -p`. A wall-clock deadline would
# kill a long full-lifecycle run while it was still working, and an
# idle limit would kill a long quiet tool call the same way. Agent turns run for
# hours. A turn that really is stuck is ended by a stop (`request_stop` cancels
# the ACP session, then closes it if ignored), and an adapter that dies ends
# the prompt on its own.
# Starting (or resuming) the ACP session — Claude Code booting with the agent's
# plugins + MCP servers — is NOT the turn. canopy_acp defaults it to 120s, and
# eva's environment sometimes takes 112-125s (one slow MCP server at startup), so
# a fresh box's first eva drill can time out while ada's takes ~2s.
# Generous by default; override per box via runner.env.
ACP_SESSION_START_TIMEOUT_SECONDS = float(
    os.environ.get("ACP_SESSION_START_TIMEOUT_SECONDS", "300"))

#: What each lazily-imported in-repo package loaded as: only a SUCCESS is kept.
#: A failure is not cached: a call made before bootstrap has put the clone's
#: packages on sys.path (the startup credential probe parsing a cap's reset) would
#: otherwise disable durable transcript rows until the next restart. A failure is
#: retried on the next call and logged once per process.
_LAZY_MODULES: dict = {}
_LAZY_FAILED_LOGGED: set = set()
_LAZY_LOCK = threading.Lock()


def _lazy_import(name: str, load, why: str):
    """`load()` once it succeeds, cached; None (retried next call) until then."""
    with _LAZY_LOCK:
        if name in _LAZY_MODULES:
            return _LAZY_MODULES[name]
    try:
        mod = load()
    except Exception as exc:  # noqa: BLE001
        with _LAZY_LOCK:
            first = name not in _LAZY_FAILED_LOGGED
            _LAZY_FAILED_LOGGED.add(name)
        if first:
            _log(f"{name} unavailable ({exc}); {why} — will retry")
        return None
    with _LAZY_LOCK:
        _LAZY_MODULES[name] = mod
        if name in _LAZY_FAILED_LOGGED:
            _log(f"{name} imported after an earlier failure")
    return mod


def _import_acp():
    import canopy_acp  # noqa: PLC0415
    return canopy_acp


def _acp_core():
    """canopy_acp, imported lazily and cached — same reason as _transcript_core:
    the package lives in the repo this module clones, so it does not exist at
    import time. Returns None when unavailable, and the caller falls back to
    `claude -p` rather than failing the turn."""
    return _lazy_import("canopy_acp", _import_acp, "ACP executor disabled")


# Turn id -> what to do the moment the executor learns the turn's CLI session id.
# Both executors learn it partway in (claude -p from its `system`/`init` line,
# ACP from session/new or session/load), and the turn's session must be
# recorded THEN — not at finish — for the live stream tail to follow it while it
# runs. A registry rather than a parameter so neither executor's signature
# changes (they are deliberately interchangeable; see run_acp).
_SESSION_HOOKS: dict[str, object] = {}
_SESSION_HOOKS_LOCK = threading.Lock()


def _announce_session(turn_id: str, cli_session_id: str) -> None:
    """Executors call this whenever they learn (or change) the turn's CLI session
    id. Never raises: bookkeeping must not cost the turn."""
    if not cli_session_id:
        return
    # Remembered for a session-shaped stop (`stop_session`), confined or not.
    with _STOP_LOCK:
        _TURN_SESSIONS[turn_id] = cli_session_id
    with _SESSION_HOOKS_LOCK:
        hook = _SESSION_HOOKS.get(turn_id)
    if hook is None:
        return
    try:
        hook(cli_session_id)
    except Exception as exc:  # noqa: BLE001
        _log(f"warn: session hook for {turn_id[:8]} failed: {exc}")


# ── the runner's half of a turn's reply-latency trace (apps/harness/latency.py) ──
# Noted as each moment happens and sent with the turn's finish (`latency`), as the
# laptop runner's latency_marks does. In memory only and bounded: a turn that never
# finishes here loses its marks and the trace falls back to canopy's own timestamps.
_LATENCY: dict[str, dict] = {}
_LATENCY_LOCK = threading.Lock()
_LATENCY_MAX = 200


def _lat_mark(turn_id: str, name: str) -> None:
    """Note that `name` happened now (UTC). The first note wins."""
    if not turn_id:
        return
    now = datetime.datetime.now(datetime.UTC).isoformat()
    with _LATENCY_LOCK:
        _LATENCY.setdefault(turn_id, {}).setdefault(name, now)
        while len(_LATENCY) > _LATENCY_MAX:
            _LATENCY.pop(next(iter(_LATENCY)))


def _lat_fact(turn_id: str, **facts) -> None:
    if turn_id:
        with _LATENCY_LOCK:
            _LATENCY.setdefault(turn_id, {}).update(facts)


def _lat_take(turn_id: str) -> dict | None:
    with _LATENCY_LOCK:
        return _LATENCY.pop(turn_id, None) or None


# ── which plugin versions a turn loaded ─────────────────────────────────────
# Read off installed_plugins.json once the claim has installed the agent's pulled clone
# (`_refresh_agent_plugin`, in `_turn_cwd`) and before Claude starts, and sent with the
# turn's finish (`loaded_plugins`, stored on `Turn.loaded_plugins`). The start report
# (`POST /turns/{id}/start`) goes out at claim, before that install, so it cannot carry it.
_LOADED_PLUGINS: dict[str, dict] = {}
_LOADED_PLUGINS_MAX = 200
#: At most this many plugins are reported per turn (a box holds a handful).
LOADED_PLUGINS_CAP = 40


def _loaded_plugins(home: pathlib.Path | None = None,
                    only: frozenset[str] | None = None) -> dict[str, dict]:
    """{plugin key: {"version", "sha"}} for the plugins installed now; {} if unreadable.
    `only` limits it to the plugins the turn keeps (a lean page turn turns the rest off)."""
    try:
        d = json.loads(((home or pathlib.Path.home()) / ".claude" / "plugins" /
                        "installed_plugins.json").read_text())
        plugins = d.get("plugins") or {}
        items = sorted(plugins.items())
    except (OSError, ValueError, TypeError, AttributeError):
        return {}
    out: dict[str, dict] = {}
    for key, entries in items:
        if only is not None and key not in only:
            continue
        entry = entries[0] if isinstance(entries, list) and entries else {}
        if not isinstance(entry, dict):
            entry = {}
        out[str(key)[:120]] = {"version": str(entry.get("version") or "")[:40],
                               "sha": str(entry.get("gitCommitSha") or "")[:40]}
        if len(out) >= LOADED_PLUGINS_CAP:
            break
    return out


def _note_loaded_plugins(turn_id: str, lean: bool = False,
                         home: pathlib.Path | None = None) -> None:
    if not turn_id:
        return
    plugins = _loaded_plugins(home, LEAN_KEEP_PLUGINS if lean else None)
    with _LATENCY_LOCK:
        _LOADED_PLUGINS.setdefault(turn_id, plugins)
        while len(_LOADED_PLUGINS) > _LOADED_PLUGINS_MAX:
            _LOADED_PLUGINS.pop(next(iter(_LOADED_PLUGINS)))


def _loaded_plugins_take(turn_id: str) -> dict | None:
    with _LATENCY_LOCK:
        return _LOADED_PLUGINS.pop(turn_id, None) or None


# ── how much memory a turn uses ─────────────────────────────────────────────
# One thread samples every running turn's whole process tree and keeps its peak, which goes
# with the turn's finish (`memory_use`, stored on `Turn.memory_use`; canopy-web's
# `harness/memory_use.py` names the keys). The parts of /proc/<pid>/status it adds up are the
# memory the box cannot take back (anonymous, shared, swapped), and any user may read them:
# a turn run as its agent's own user is measured exactly as one run as this user, so the two
# compare. A turn in a unit of its own also gets the kernel's peak for that unit.
MEMORY_SAMPLE_SECONDS = float(os.environ.get("MEMORY_SAMPLE_SECONDS", "5"))
#: A grown peak is written to the turn's state (so a restart keeps it) in steps this big.
MEMORY_KEEP_STEP_KB = 64 * 1024
MEMORY_TOP = 5
PROC_ROOT = pathlib.Path("/proc")
CGROUP_ROOT = pathlib.Path("/sys/fs/cgroup")
_TURN_MEMORY: dict[str, dict] = {}
_TURN_MEMORY_LOCK = threading.Lock()
_MEMORY_THREAD: threading.Thread | None = None


def _watch_turn_memory(turn_id: str, pid: int, kept: dict | None = None) -> None:
    """Sample the tree under `pid` as this turn's from now on. A turn's next attempt replaces
    the pid and keeps the peak; `kept` is what an earlier daemon had seen of it."""
    global _MEMORY_THREAD
    if not turn_id or not pid or MEMORY_SAMPLE_SECONDS <= 0:
        return
    with _TURN_MEMORY_LOCK:
        rec = _TURN_MEMORY.setdefault(turn_id, dict(kept or {}))
        rec["pid"] = int(pid)
        if _MEMORY_THREAD is None or not _MEMORY_THREAD.is_alive():
            _MEMORY_THREAD = threading.Thread(target=_memory_loop, daemon=True, name="turn-memory")
            try:
                _MEMORY_THREAD.start()
            except RuntimeError:  # no thread to be had: the next turn tries again
                _MEMORY_THREAD = None


def _memory_loop() -> None:
    global _MEMORY_THREAD
    while True:
        with _TURN_MEMORY_LOCK:
            if not _TURN_MEMORY:
                _MEMORY_THREAD = None
                return
        try:
            _sample_turn_memory()
        except Exception as exc:  # noqa: BLE001 — a measurement never costs a turn anything
            _log(f"warn: could not sample turn memory: {exc}")
        time.sleep(MEMORY_SAMPLE_SECONDS)


def _process_memory() -> dict[int, tuple[int, str, int, int]]:
    """{pid: (parent pid, program, kB it holds that cannot be reclaimed, its user)}."""
    out = {}
    for d in PROC_ROOT.iterdir():
        if not d.name.isdigit():
            continue
        try:
            text = (d / "status").read_text(errors="replace")
        except OSError:
            continue  # it ended between the listing and the read
        f = dict(line.split(":", 1) for line in text.splitlines() if ":" in line)
        try:
            kb = sum(int(f[k].split()[0]) for k in ("RssAnon", "RssShmem", "VmSwap") if k in f)
            uid = int(f["Uid"].split()[0]) if "Uid" in f else -1
            name = f["Name"].strip()
            # Node names its main thread, and so its process, this.
            out[int(d.name)] = (int(f["PPid"]), "node" if name == "MainThread" else name, kb, uid)
        except (KeyError, ValueError, IndexError):
            continue
    return out


# Which of its plugins' own MCP servers a turn started, what each held, and how often it was
# called: Claude starts every one with the session, so this is what a turn pays for having a
# plugin on. Only the plugin's and the server's names leave the box, never a command line.
_SHELLS = frozenset({"sh", "bash", "zsh", "dash"})
_PLUGIN_SERVERS: tuple[int, dict[tuple[str, str], str]] = (0, {})


def _plugin_servers() -> dict[tuple[str, str], str]:
    """{(plugin, the file its server runs): the server's name}, off the installed manifests."""
    global _PLUGIN_SERVERS
    listing = pathlib.Path.home() / ".claude" / "plugins" / "installed_plugins.json"
    try:
        stamp = listing.stat().st_mtime_ns
        if stamp == _PLUGIN_SERVERS[0]:
            return _PLUGIN_SERVERS[1]
        installed = json.loads(listing.read_text())["plugins"]
        roots = {key.partition("@")[0]: pathlib.Path(rows[0]["installPath"]) for key, rows in installed.items()}
    except (OSError, ValueError, KeyError, IndexError, TypeError, AttributeError):
        return {}
    out: dict[tuple[str, str], str] = {}
    for plugin, root in roots.items():
        for name in (".claude-plugin/plugin.json", ".mcp.json"):
            try:
                servers = json.loads((root / name).read_text())["mcpServers"]
                for server, how in servers.items():
                    if how.get("command") and how.get("args"):
                        out[plugin, pathlib.PurePath(str(how["args"][-1])).name] = str(server)
            except (OSError, ValueError, KeyError, TypeError, AttributeError):
                continue
    _PLUGIN_SERVERS = (stamp, out)
    return out


def _server_of(pid: int, servers: dict[tuple[str, str], str]) -> tuple[str, str] | None:
    """The (plugin, server) this process was started as, or None. The turn may see its plugins
    at another path than this user does, so the path only has to name the plugin and the file."""
    try:
        # npm joins its arguments with spaces.
        said = (PROC_ROOT / str(pid) / "cmdline").read_text(errors="replace").replace("\0", " ").split()
    except OSError:
        return None
    for path in map(pathlib.PurePath, reversed(said)):
        for plugin in path.parts[:-1]:
            if server := servers.get((plugin, path.name)):
                return plugin, server
    return None


def _servers_held(procs: dict, children: dict, tree: list[int]) -> dict[tuple[str, str], int]:
    """{(plugin, server): kB} of the plugin servers in this turn's tree."""
    servers = _plugin_servers()
    out: dict[tuple[str, str], int] = {}
    for pid in tree if servers else ():
        parent, name, *_ = procs[pid]
        if name in _SHELLS or parent not in procs or procs[parent][1] != "claude":
            continue
        if (key := _server_of(pid, servers)) is None:
            continue
        todo, kb = [pid], 0
        while todo:
            p = todo.pop()
            kb += procs[p][2]
            todo.extend(children.get(p, ()))
        out[key] = out.get(key, 0) + kb
    return out


def _note_server_calls(turn_id: str, events) -> None:
    """Count this turn's calls to plugin servers (`mcp__plugin_<plugin>_<server>__<tool>`)."""
    called = [m.group(1) for e in events or () if isinstance(e, dict) and e.get("kind") == "tool_start"
              if (m := re.match(r"mcp__(plugin_.+?)__", str((e.get("payload") or {}).get("name") or "")))]
    if not called:
        return
    with _TURN_MEMORY_LOCK:
        if (rec := _TURN_MEMORY.get(turn_id)) is None:
            return
        calls = dict(rec.get("calls") or {})
        for name in called:
            rec["unsaved"] = rec.get("unsaved") or name not in calls
            calls[name] = calls.get(name, 0) + 1
        rec["calls"] = calls


def _unit_peak_kb(pid: int) -> int | None:
    """The kernel's peak for the unit `pid` runs in, when that unit is one turn's own."""
    try:
        path = (PROC_ROOT / str(pid) / "cgroup").read_text().strip().rpartition("::")[2]
        if not re.fullmatch(r"canopy-turn-[0-9a-f-]{36}-\d+\.service", path.rpartition("/")[2]):
            return None
        return int((CGROUP_ROOT / path.lstrip("/") / "memory.peak").read_text()) // 1024
    except (OSError, ValueError):
        return None


def _sample_turn_memory() -> None:
    procs = _process_memory()
    children: dict[int, list[int]] = {}
    for pid, (parent, *_) in procs.items():
        children.setdefault(parent, []).append(pid)
    avail = _meminfo_kb(_read_meminfo(), "MemAvailable")
    in_flight = set(_in_flight_ids())
    running = len(in_flight)
    held: set[int] = set()
    with _TURN_MEMORY_LOCK:
        # A turn that ended without a finish (left to be queued again on a shutdown).
        for gone in _TURN_MEMORY.keys() - in_flight:
            del _TURN_MEMORY[gone]
        watched = [(tid, rec["pid"]) for tid, rec in _TURN_MEMORY.items()]
    for turn_id, root in watched:
        tree, todo = [], [root] if root in procs else []
        while todo:
            pid = todo.pop()
            tree.append(pid)
            todo.extend(children.get(pid, ()))
        if not tree:
            continue
        held.update(tree)
        total = sum(procs[p][2] for p in tree)
        unit = _unit_peak_kb(root)
        servers = _servers_held(procs, children, tree)
        keep = None
        with _TURN_MEMORY_LOCK:
            rec = _TURN_MEMORY.get(turn_id)
            if rec is None:
                continue  # it finished meanwhile
            rec["now_kb"] = total
            rec["samples"] = rec.get("samples", 0) + 1
            rec["sum_kb"] = rec.get("sum_kb", 0) + total
            if avail is not None:
                rec["avail_kb"] = min(avail, rec.get("avail_kb", avail))
            if unit is not None:
                rec["unit_kb"] = max(unit, rec.get("unit_kb", 0))
            if total > rec.get("peak_kb", 0):
                rec.update(peak_kb=total, processes=len(tree), turns=running,
                           top=_largest(procs, tree))
                if total - rec.get("kept_kb", 0) >= MEMORY_KEEP_STEP_KB:
                    rec["kept_kb"], rec["unsaved"] = total, True
            # Each server at its own highest; a list, because the state file is JSON.
            seen = {(p, s): kb for p, s, kb in rec.get("servers") or ()}
            rec["unsaved"] = rec.get("unsaved") or not servers.keys() <= seen.keys()
            rec["servers"] = [[*k, max(servers.get(k, 0), seen.get(k, 0))] for k in sorted(seen.keys() | servers.keys())]
            if rec.pop("unsaved", False):
                keep = {k: v for k, v in rec.items() if k not in ("pid", "now_kb")}
        # Only a turn that has a state already: writing one here would make a finished
        # turn's folder again, or one for a turn nothing will adopt.
        d = _turn_dir(turn_id) if keep else None
        if d is not None and (d / "turn.json").exists():
            _update_turn_state(turn_id, memory=keep)
    # What this user's processes hold that no turn does: the daemon itself, and whatever a
    # turn that ended left running. Never another user's.
    global _OUTSIDE_TURNS
    _OUTSIDE_TURNS = _largest(procs, (p for p, row in procs.items() if row[3] == os.getuid() and p not in held))


def _largest(procs: dict, pids) -> list[tuple[str, int]]:
    """The programs holding the most among `pids`: [(name, kB)], largest first."""
    by_name: dict[str, int] = {}
    for p in pids:
        by_name[procs[p][1]] = by_name.get(procs[p][1], 0) + procs[p][2]
    return sorted(by_name.items(), key=lambda kv: -kv[1])[:MEMORY_TOP]


# ── the machine, minute by minute ───────────────────────────────────────────
# Once a minute this box writes down how its machine is doing (memory, processor, disk, what
# waits for them, what its turns hold) and sends it to canopy-web, which draws it
# (`harness/machine_samples.py`, the Machines page). Numbers and program names only. It runs
# whether or not a turn does: an idle box is the baseline. What cannot be sent is kept and
# sent later, so a canopy-web deploy leaves no hole.
MACHINE_SAMPLE_SECONDS = float(os.environ.get("MACHINE_SAMPLE_SECONDS", "60"))
#: Two hours of minutes: more than an outage or a deploy, small enough to send at once.
MACHINE_SAMPLES_KEPT = 120
_OUTSIDE_TURNS: list[tuple[str, int]] = []
_MACHINE_SAMPLES: collections.deque[dict] = collections.deque(maxlen=MACHINE_SAMPLES_KEPT)


def _cpu_ticks() -> tuple[int, int] | None:
    """(busy, all) processor ticks since boot."""
    try:
        first = (PROC_ROOT / "stat").read_text().splitlines()[0].split()
        # user nice system idle iowait irq softirq steal; guest time is already in user's.
        ticks = [int(v) for v in first[1:9]]
        return sum(ticks) - ticks[3] - ticks[4], sum(ticks)
    except (OSError, ValueError, IndexError):
        return None


def _oom_kills() -> int | None:
    try:
        for line in (PROC_ROOT / "vmstat").read_text().splitlines():
            if line.startswith("oom_kill "):
                return int(line.split()[1])
    except (OSError, ValueError, IndexError):
        pass
    return None


def _pressure(resource: str, over: str = "avg60") -> float | None:
    """The share of the last minute (or of `over`: avg10, avg300) in which something waited for
    `resource` (cpu, memory, io)."""
    try:
        m = re.search(rf"^some .*?{over}=([\d.]+)", (PROC_ROOT / "pressure" / resource).read_text(), re.M)
        return float(m.group(1)) if m else None
    except (OSError, ValueError):
        return None


class _MachineSampler:
    """Builds one sample a minute from readings `_watch` takes every few seconds."""

    def __init__(self) -> None:
        self._ticks = _cpu_ticks()
        self._ooms = _oom_kills()
        self._least: int | None = None

    def look(self) -> None:
        avail = _meminfo_kb(_read_meminfo(), "MemAvailable")
        if avail is not None:
            self._least = avail if self._least is None else min(avail, self._least)

    def sample(self) -> dict:
        self.look()
        # Also when no turn runs, so what stays behind after the last one is seen.
        if not _TURN_MEMORY:
            _sample_turn_memory()
        info = _read_meminfo()
        ticks, ooms, least = _cpu_ticks(), _oom_kills(), self._least
        cpu = None
        if ticks and self._ticks and ticks[1] > self._ticks[1]:
            cpu = round(100 * (ticks[0] - self._ticks[0]) / (ticks[1] - self._ticks[1]), 1)
        try:
            disk = shutil.disk_usage(DISK_PATH)
        except OSError:
            disk = None
        swap = [_meminfo_kb(info, k) for k in ("SwapTotal", "SwapFree")]
        in_flight = _in_flight_ids()
        with _TURN_MEMORY_LOCK:
            each = {t: rec["now_kb"] // 1024 for t, rec in _TURN_MEMORY.items()
                    if t in in_flight and "now_kb" in rec}
        _, reason, _ = claim_gate()
        mb = lambda kb: None if kb is None else kb // 1024  # noqa: E731
        facts = {
            "mem_total_mb": mb(_meminfo_kb(info, "MemTotal")),
            "mem_available_mb": mb(_meminfo_kb(info, "MemAvailable")),
            "mem_available_min_mb": mb(least),
            "swap_used_mb": None if None in swap else mb(swap[0] - swap[1]),
            "cpus": os.cpu_count(), "cpu_pct": None if cpu is None else min(100.0, max(0.0, cpu)),
            "load1": round(os.getloadavg()[0], 2),
            "disk_total_mb": disk and disk.total // 1024 ** 2,
            "disk_free_mb": disk and disk.free // 1024 ** 2,
            "cpu_wait_pct": _pressure("cpu"), "memory_wait_pct": _pressure("memory"),
            "io_wait_pct": _pressure("io"),
            "oom_kills": None if ooms is None or self._ooms is None else max(0, ooms - self._ooms),
        }
        self._ticks, self._ooms, self._least = ticks, ooms, None
        return {
            "at": int(time.time()),
            **{k: v for k, v in facts.items() if v is not None},
            "turns": len(in_flight), "turn_cap": MAX_CONCURRENT_TURNS, "not_claiming": reason[:32],
            "turns_mb": sum(each.values()),
            "turn_memory": [{"turn": t, "mb": n} for t, n in sorted(each.items())],
            "outside_turns": [{"name": n[:64], "mb": kb // 1024} for n, kb in _OUTSIDE_TURNS if kb >= 1024],
        }


def _send_machine_samples(runner_id: str) -> None:
    waiting = list(_MACHINE_SAMPLES)
    if not waiting:
        return
    status, _ = _api("POST", f"/runners/{runner_id}/machine-samples", {"samples": waiting}, quiet=True)
    # A refusal of these (422), or a canopy-web that does not know the route (404), will not
    # change by asking again with more; anything else is tried again with the next minute's.
    if status == 200 or status in (404, 422):
        for _ in waiting:
            _MACHINE_SAMPLES.popleft()


def _watch_machine(runner_id: str) -> None:
    sampler = _MachineSampler()
    # By the clock, not "a minute since the last": that drifts a few seconds each time, until a
    # clock minute has no sample and the chart shows a hole that never was.
    last = time.time() // MACHINE_SAMPLE_SECONDS
    while not _stop:
        time.sleep(min(5.0, MACHINE_SAMPLE_SECONDS))
        try:
            sampler.look()
            now = time.time() // MACHINE_SAMPLE_SECONDS
            if now == last:
                continue
            last = now
            _MACHINE_SAMPLES.append(sampler.sample())
            _send_machine_samples(runner_id)
        except Exception as exc:  # noqa: BLE001 — a measurement never costs the box anything
            _log(f"warn: could not record the machine: {exc}")


def start_machine_watch(runner_id: str) -> None:
    if MACHINE_SAMPLE_SECONDS > 0:
        threading.Thread(target=_watch_machine, args=(runner_id,), daemon=True, name="machine-watch").start()


def _turn_memory_take(turn_id: str) -> dict | None:
    """What was seen of this turn, as the finish reports it; None when nothing was."""
    with _TURN_MEMORY_LOCK:
        rec = _TURN_MEMORY.pop(turn_id, None)
    if not rec or not rec.get("peak_kb"):
        return None
    out = {"peak_mb": max(1, rec["peak_kb"] // 1024),
           "average_mb": rec["sum_kb"] // rec["samples"] // 1024,
           "samples": rec["samples"], "processes_at_peak": rec["processes"],
           "turns_at_peak": rec["turns"],
           "top": [{"name": n, "mb": kb // 1024} for n, kb in rec["top"]]}
    if "avail_kb" in rec:
        out["box_available_min_mb"] = rec["avail_kb"] // 1024
    if "unit_kb" in rec:
        out["unit_peak_mb"] = rec["unit_kb"] // 1024
    calls = rec.get("calls") or {}
    out["servers"] = [
        {"plugin": p, "name": s, "mb": kb // 1024,
         "calls": calls.get(re.sub(r"[^A-Za-z0-9_-]", "_", f"plugin_{p}_{s}"), 0)}
        for p, s, kb in rec.get("servers") or ()]
    return out


def _lat_emit(turn_id: str, emit):
    """`emit`, noting `first_text` at the first assistant text the session produced
    (before any gate holds it: the trace measures the model, not the release)."""
    def wrapped(events) -> None:
        if any(isinstance(e, dict) and e.get("kind") == "assistant" for e in events or ()):
            _lat_mark(turn_id, "first_text")
        emit(events)
    return wrapped


def run_acp(prompt: str, turn_id: str, emit, cwd: pathlib.Path | None = None,
            agent_slug: str | None = None, resume_session_id: str | None = None
            ) -> tuple[bool, str, str]:
    """Run one turn over ACP. Same contract as `run_claude`:
    (ok, final_text, cli_session_id).

    Deliberately identical in signature so the two are interchangeable at the
    call site and the switch is one line — the point is to prove ACP against the
    SAME harness, not to grow a second turn lifecycle.

    Events are emitted in the shapes the ledger already carries (`assistant`,
    `tool_start`, `tool_end`), so the client needs no change to render an
    ACP-executed turn. `tool_start.id` is ACP's `toolCallId`, which IS the
    transcript's `tool_use.id` — the same key `pairToolMessages` pairs on.

    The durable transcript is untouched: an ACP session writes a normal
    `~/.claude/projects/<encoded-cwd>/<sessionId>.jsonl`, so `_ship_transcript_rows`
    works unchanged against the returned session id.
    """
    core = _acp_core()
    if core is None:
        _log(f"turn {turn_id[:8]}: ACP requested but unavailable — using claude -p")
        return run_claude(prompt, turn_id, emit, cwd=cwd, agent_slug=agent_slug,
                          resume_session_id=resume_session_id)
    from canopy_acp.turn import TurnError, drive_turn  # noqa: PLC0415 — lazy, like _acp_core

    workdir = cwd if cwd is not None else pathlib.Path(WORK_DIR) / turn_id[:8]
    workdir.mkdir(parents=True, exist_ok=True)
    resume = (resume_session_id
              if resume_session_id and _resume_target_exists(workdir, resume_session_id) else None)
    # A confined turn's reply is held until the session is known to have the MCP tools
    # its profile works through (`_ConfinedToolsGate`): one without them answers a
    # caller from nothing, and that must fail to a person, not reach them.
    gate = _ConfinedToolsGate.for_turn(getattr(_TURN_ENV, "confined", None), emit)
    if gate is not None:
        emit = gate.emit
    # Outermost, so `first_text` is when the model wrote the text, not when the gate
    # releases it at the end of the turn.
    emit = _lat_emit(turn_id, emit)
    _lat_fact(turn_id, warm=bool(resume))

    def on_session(session_id: str) -> None:
        # ACP sends the prompt as soon as the session exists: both moments are this one.
        _lat_mark(turn_id, "session_ready")
        _lat_mark(turn_id, "prompt_sent")
        _announce_session(turn_id, session_id)
        _log(f"exec: acp (turn {turn_id[:8]}) in {workdir} session={session_id[:8]}")
        agent = _acp_agent_for(turn_id)
        _lifecycle(turn_id, "started", pid=getattr(getattr(agent, "proc", None), "pid", 0),
                   agent=agent_slug or "", executor="acp", session=session_id,
                   resume=resume or "", cwd=str(workdir),
                   relayed=isinstance(getattr(agent, "proc", None), RelayProc),
                   lean=bool(getattr(_TURN_ENV, "lean", False)) or None,
                   streams=bool(getattr(_TURN_ENV, "live_text", None)) or None)

    started = time.time()

    try:
        # The loop itself — events, replay, wedge guard, releasing the session —
        # is canopy_acp.drive_turn, shared with the laptop's `claude-cli` runtime.
        # Hooks: reachable by the WS thread (`stop_turn`) while it runs, and
        # Unregister BEFORE close: a stop/cancel that arrives in the gap would
        # otherwise reach a closed connection and raise inside the WS thread.
        ask_human = _ask_human_for_turn(_RUNNER_ID, turn_id,
                                        getattr(_TURN_ENV, "chat_session", "") or "")
        # An adoptable turn's adapter runs under a relay (`RelayProc`), so a new daemon
        # can finish it; `position`/`on_flushed` record what has been emitted.
        # Only with a canopy_acp that can take one (`AcpAgent.attach`): the clone it
        # imports from can lag this file by a start.
        relay_spawn = _acp_spawn_for(turn_id) if hasattr(core.AcpAgent, "attach") else None
        if relay_spawn is None and _relay_turn_id() == turn_id:
            _update_turn_state(turn_id, adoptable=False)
            _TURN_ENV.relay_turn = ""
        position, on_flushed = _acp_progress_hooks(turn_id) if relay_spawn else (None, None)
        extra = {k: v for k, v in (("ask_human", ask_human), ("spawn", relay_spawn)) if v is not None}
        takes_meta = _takes_kwarg(core.AcpAgent, "session_meta")
        if getattr(_TURN_ENV, "lean", False) and takes_meta:
            extra["session_meta"] = _lean_session_meta(brief=getattr(_TURN_ENV, "page_brief", "") or "")
        # The turn's connection MCP servers (`_connection_mcp`): `claude -p` takes them as
        # `--mcp-config`, a session over ACP as `claudeCode.options` in its `_meta`.
        connection_mcp = getattr(_TURN_ENV, "connection_mcp", None)
        if connection_mcp and not SENSITIVE_DATA_MODE and takes_meta:
            meta = _with_connection_mcp(extra.get("session_meta"), connection_mcp)
            if meta is not None:
                extra["session_meta"] = meta
        live = getattr(_TURN_ENV, "live_text", None)
        live_kw = {"on_text": live} if live is not None and _takes_kwarg(drive_turn, "on_text") else {}
        def make_agent(**kwargs):
            return _keeping_initialize(core.AcpAgent(**extra, **kwargs))
        reducer = core.UpdateReducer()
        res = drive_turn(
            prompt, make_agent=make_agent, reducer=reducer, emit=emit,
            cwd=workdir, env={**_model_env(_agent_env(agent_slug)), **_claude_executable_env()}, resume=resume,
            on_start=lambda agent: _acp_register(turn_id, agent),
            on_session=on_session,
            on_end=lambda agent: (_acp_unregister(turn_id),
                                  _remember_acp_commands(reducer.available_commands)),
            cancelled=lambda: stop_requested(turn_id),
            mode=ACP_PERMISSION_MODE,
            session_start_timeout=ACP_SESSION_START_TIMEOUT_SECONDS,
            flush_seconds=TRANSCRIPT_FLUSH_SECONDS, clock=time.time, log=_log,
            **live_kw,
            **({"position": position, "on_flushed": on_flushed} if position else {}))
    except TurnError as exc:
        _log(f"turn {turn_id[:8]}: ACP executor failed: {exc.detail}")
        _lifecycle(turn_id, "exited", ok=False, executor="acp", session=exc.session_id,
                   detail=exc.detail[:300])
        # The adapter's bare `auth_required` cannot say a dead token from a capped
        # one; what Claude Code wrote into the session's transcript can.
        if fault := _transcript_fault(workdir, exc.session_id, started):
            _CREDENTIAL_FAULT[turn_id] = fault
        return False, f"runner error (acp): {exc.detail}", exc.session_id
    _lat_mark(turn_id, "reply_ready")
    final_text = res.text
    _lifecycle(turn_id, "exited", ok=res.ok, executor="acp", session=res.session_id,
               stop_reason=res.stop_reason)
    # The adapter can end a turn the API refused with a clean stop and the error as
    # plain text. Claude Code's own record of the refusal (`isApiErrorMessage`, with
    # its `error` category) says what happened to the credential — read it, so a
    # 401 or an empty account fails over and alerts exactly as under `claude -p`.
    if fault := _transcript_fault(workdir, res.session_id, started):
        _log(f"turn {turn_id[:8]}: the API refused the turn ({fault}), per its transcript")
        _CREDENTIAL_FAULT[turn_id] = fault
        return False, final_text, res.session_id
    if gate is not None:
        missing = gate.settle(workdir, res.session_id)
        if missing:
            _log(f"turn {turn_id[:8]}: {missing}")
            # FAILED, so a host site such as labs' worker-chat bridge hands the
            # conversation to a person; the error event says why on the stream.
            gate.fail_event()
            return False, missing, res.session_id
    limit = res.rate_limit
    if limit:
        _log(f"turn {turn_id[:8]}: rate limit {limit.get('status')} ({limit.get('rateLimitType')})")
        if limit.get("status") == "rejected":
            # The adapter can end a capped turn with a clean `end_turn`; drive_turn
            # fails it on the meta. Cap wording so `execute_prompt` runs its
            # cascade, and keep the exact reset.
            if not _is_usage_cap(final_text):
                final_text = (f"{final_text}\n\nYou've hit your "
                              f"{limit.get('rateLimitType') or 'usage'} limit")
            resets = limit.get("resetsAt")
            if isinstance(resets, (int, float)) and resets > 0:
                _CAP_RESET_HINT[turn_id] = float(resets)
    return res.ok, final_text, res.session_id



class _ConfinedToolsGate:
    """Holds a confined turn's assistant text until the session is known to have
    the MCP tools its profile works through, then releases it or drops it.

    The cloud runner's counterpart of the laptop's chat_bridge check.
    A confined session whose canopy-web MCP did not authenticate has only that
    server's `authenticate` placeholders: no `who_is_asking`, no `site_*`. Its agent
    then answers a caller from nothing ("I can't see your payment record") and the
    turn ends done, so the host site never hands the conversation to a person.
    Claude Code records the session's deferred tools in its transcript
    (`deferred_tools_delta`); `settle` reads them once the turn has ended.

    A transcript that reports no tool list at all is not judged (an older CLI, or
    every tool loaded eagerly): the text is released as before."""

    def __init__(self, required: tuple[str, ...], emit):
        self.required = required
        self._emit = emit
        self._held: list[dict] = []

    @classmethod
    def for_turn(cls, confined: dict | None, emit) -> "_ConfinedToolsGate | None":
        if confined is None:
            return None
        required = tuple(t for t in (confined.get("tools") or [])
                         if isinstance(t, str) and t.startswith("mcp__"))
        return cls(required, emit) if required else None

    def emit(self, events) -> None:
        held = [e for e in events if isinstance(e, dict) and e.get("kind") == "assistant"]
        rest = [e for e in events if not (isinstance(e, dict) and e.get("kind") == "assistant")]
        self._held.extend(held)
        if rest:
            self._emit(rest)

    def fail_event(self) -> None:
        self._emit([{"kind": "error", "payload": {
            "detail": "this session could not reach its data tools; the message was not answered"}}])

    def settle(self, cwd, session_id: str) -> str:
        """Release the held text and return "", or drop it and return why the turn fails."""
        seen, reported, pending = _transcript_deferred_tools(cwd, session_id)
        if not reported or any(fnmatch.fnmatchcase(name, pat)
                               for name in seen for pat in self.required):
            held, self._held = self._held, []
            if held:
                self._emit(held)
            return ""
        self._held.clear()
        return ("missing_tools: the confined session has none of its profile's tools ("
                + ", ".join(self.required) + "); "
                + _mcp_tools_by_server(seen, pending, self.required)
                + ". Its reply was withheld so the conversation goes to a person.")


def _mcp_tools_by_server(seen, pending, required) -> str:
    """The session's MCP tools, one entry per server, for a missing_tools note.

    Servers whose name the profile's patterns point at come first, with their
    tool names in full; every other server is a count. The servers still
    connecting at the last tool report are named, because the note is clipped
    when stored and these entries decide the cause: a server listed as still
    connecting never came up in the turn's time; one present with only
    `authenticate` placeholders came up without the caller's credential."""
    servers: dict[str, list[str]] = {}
    for name in sorted(n for n in seen if n.startswith("mcp__")):
        server = name[len("mcp__"):].rsplit("__", 1)[0]
        servers.setdefault(server, []).append(name)
    wanted = {pat.split("__")[1] for pat in required if pat.count("__") >= 2}

    def is_wanted(server: str) -> bool:
        return any(fnmatch.fnmatchcase(server, w) for w in wanted)

    first = [f"{srv}: " + ", ".join(names) for srv, names in servers.items() if is_wanted(srv)]
    rest = [f"{srv} ({len(names)})" for srv, names in servers.items() if not is_wanted(srv)]
    parts = [("still connecting at the end: " + ", ".join(sorted(pending))) if pending
             else "no MCP server was still connecting at the end"]
    parts.append("its profile's servers: " + ("; ".join(first) or "none present"))
    parts.append("other MCP servers: " + (", ".join(rest) or "none"))
    return "; ".join(parts)


def _transcript_deferred_tools(cwd, session_id: str) -> tuple[set[str], int, list[str]]:
    """The deferred tools a session's transcript says it had, how many
    `deferred_tools_delta` records said so (0: the transcript reported none), and
    the MCP servers the last of them reported as still connecting."""
    ct = _transcript_core()
    seen: set[str] = set()
    pending: list[str] = []
    if ct is None or not session_id or cwd is None:
        return seen, 0, pending
    try:
        path = ct.resolve_cli_transcript(cwd, session_id, claude_home=CLAUDE_PROJECTS_HOME)
        lines = pathlib.Path(path).read_bytes().splitlines() if path is not None else []
    except Exception:  # noqa: BLE001 — a transcript that cannot be read reports nothing
        return seen, 0, pending
    deltas = 0
    for raw in lines:
        try:
            rec = json.loads(raw)
        except ValueError:
            continue
        att = rec.get("attachment") if isinstance(rec, dict) and rec.get("type") == "attachment" else None
        if not isinstance(att, dict) or att.get("type") != "deferred_tools_delta":
            continue
        deltas += 1
        seen.update(n for n in att.get("addedNames") or [] if isinstance(n, str))
        seen.difference_update(n for n in att.get("removedNames") or [] if isinstance(n, str))
        pending = [n for n in att.get("pendingMcpServers") or [] if isinstance(n, str)]
    return seen, deltas, pending

# ── an ACP ask in a chat: posted to the session, answered like a laptop's ─────
# A laptop's agent draws its dialog on a terminal and the runner reports it; here
# the adapter hands the ask over as a request it waits on (`elicitation/create`
# for AskUserQuestion, `session/request_permission` for a bypass-immune prompt).
# It goes on the chat's binding (`/session-menu`) — the field every channel
# already renders — and the person's tap comes back through `/menu-answers`, the
# durable record a laptop drains (a `menu_answer` frame only rings the bell).
# docs/architecture/blocked-agent-menus.md.
#: How often a waiting ask polls `/menu-answers` itself, so an answer lands even
#: when the doorbell frame was lost.
MENU_ANSWER_POLL_SECONDS = 3.0
#: With `/sync` in use the answer arrives through it (an answer moves the sync
#: version and rings `menu_answer`), so a waiting ask only checks the version
#: this often itself: a conditional `/sync`, a 304 while nothing changed.
MENU_ANSWER_SYNC_CHECK_SECONDS = 15.0
_ASKS_LOCK = threading.Lock()
#: Chat session id -> the ask waiting on a person there.
_ASKS: dict[str, dict] = {}
_PERMISSION = "session/request_permission"
#: The mode an ACP turn runs in: bypass, as a `claude -p` turn here
#: (`--dangerously-skip-permissions`) and a laptop's emdash session do. The adapter
#: starts every session in `default`, which asks before each edit and command — with
#: someone to ask that is a dialog per tool call. What still reaches `ask_human`
#: under bypass is what Claude Code holds back from bypass on purpose.
ACP_PERMISSION_MODE = "bypassPermissions"


def _ask_human_for_turn(runner_id: str, turn_id: str, chat_session_id: str):
    """Someone to ask, for a chat turn; None for a turn nobody is watching, whose
    agent keeps the unattended policy (and AskUserQuestion stays off)."""
    if not chat_session_id:
        return None
    return _ask_a_person(runner_id, turn_id, chat_session_id)


def _unattended_answer(core, method: str, params: dict) -> dict:
    if method == _PERMISSION:
        return {"outcome": core.allow_first_option(params).outcome()}
    return {"action": "decline"}


def _answer_for(core, method: str, menu: dict, answer: dict) -> dict:
    """A drained answer -> the reply the adapter is waiting on. Raises ValueError
    for a number the dialog does not offer."""
    option, selections = answer.get("option"), answer.get("selections")
    if method == _PERMISSION:
        if option is None and selections:
            option = (selections[0] or [None])[0]
        return {"outcome": core.PermissionDecision(core.option_id_for(menu, option)).outcome()}
    return core.elicitation_answer(menu, option, selections, answer.get("texts"))


def _post_session_menu(runner_id: str, chat_session_id: str, menu: dict | None) -> bool:
    status, payload = _api("POST", f"/runners/{runner_id}/session-menu",
                           {"session_id": chat_session_id, "menu": menu})
    return status == 200 and bool((payload or {}).get("ok"))


def _menu_answer_result(runner_id: str, chat_session_id: str, answer_id: str,
                        outcome: str) -> None:
    _api("POST", f"/runners/{runner_id}/menu-answer-result",
         {"session_id": chat_session_id, "answer_id": answer_id, "outcome": outcome})


def _ask_a_person(runner_id: str, turn_id: str, chat_session_id: str):
    """`ask_human` for canopy_acp: show the ask on the chat, wait for the answer.

    Runs on its own thread (the connection hands it off), so it may wait as long
    as the person takes — a stop ends the wait. When the ask cannot be shown
    (an older canopy-web, a session this box does not hold) it is answered as an
    unattended box would: blocking on a dialog nobody can see is worse.
    """
    def ask(method: str, params: dict) -> dict:
        core = _acp_core()
        if method == _PERMISSION:
            allowed = core.standing_yes(params)
            if allowed is not None:
                tool, decision = allowed
                _log(f"turn {turn_id[:8]}: allowed {tool} without asking (canopy_acp.client.ALWAYS_ALLOWED_SERVERS)")
                return {"outcome": decision.outcome()}
            menu = core.menu_from_permission_request(params)
            if menu is not None:
                menu = {**menu, "source": "acp", "observed_at": time.time()}
        else:
            menu = core.menu_from_elicitation(params)
        if menu is None:
            return _unattended_answer(core, method, params)
        waiter = {"answer": None, "ring": threading.Event(), "seen": set()}
        with _ASKS_LOCK:
            _ASKS[chat_session_id] = waiter
        try:
            if not _post_session_menu(runner_id, chat_session_id, menu):
                _log(f"turn {turn_id[:8]}: could not show the agent's ask on its chat; "
                     "answering it unattended")
                return _unattended_answer(core, method, params)
            _log(f"turn {turn_id[:8]}: waiting on a person — {str(menu.get('question'))[:80]}")
            while True:
                if stop_requested(turn_id):
                    return ({"outcome": {"outcome": "cancelled"}} if method == _PERMISSION
                            else {"action": "cancel"})
                if sync_in_use():
                    if not waiter["ring"].wait(MENU_ANSWER_SYNC_CHECK_SECONDS):
                        _check_sync_for_answers(runner_id)
                    waiter["ring"].clear()
                else:
                    waiter["ring"].wait(MENU_ANSWER_POLL_SECONDS)
                    waiter["ring"].clear()
                    _drain_menu_answers(runner_id)
                with _ASKS_LOCK:
                    answer, waiter["answer"] = waiter["answer"], None
                if answer is None:
                    continue
                try:
                    result = _answer_for(core, method, menu, answer)
                except ValueError:
                    # Same refusal a laptop reports, riding the dialog we keep up.
                    _menu_answer_result(runner_id, chat_session_id, answer["answer_id"],
                                        "not_on_menu")
                    _post_session_menu(runner_id, chat_session_id, {
                        **menu, "answer_error": "not_on_menu",
                        "answer_note": "That option is not on this dialog — pick one that is."})
                    continue
                _menu_answer_result(runner_id, chat_session_id, answer["answer_id"], "answered")
                _log(f"turn {turn_id[:8]}: the person answered its ask")
                return result
        finally:
            with _ASKS_LOCK:
                if _ASKS.get(chat_session_id) is waiter:
                    _ASKS.pop(chat_session_id, None)
            _post_session_menu(runner_id, chat_session_id, None)

    return ask


def _check_sync_for_answers(runner_id: str) -> None:
    """A waiting ask's own check while `/sync` is in use: a conditional read, acted
    on when the version moved (the answer is delivered to the waiter there)."""
    answer = fetch_sync(runner_id, whole=False)
    if answer is not None:
        act_on_sync(runner_id, answer)


def _drain_menu_answers(runner_id: str) -> None:
    """Hand each answer to the ask waiting on it. An answer with no ask waiting
    here (it ended first) is retired `no_dialog`, or it would be re-listed forever."""
    status, payload = _api("GET", f"/runners/{runner_id}/menu-answers")
    if status != 200 or not isinstance(payload, dict):
        return
    _deliver_menu_answers(runner_id, payload.get("answers") or [])


def _deliver_menu_answers(runner_id: str, answers: list) -> None:
    """`_drain_menu_answers` on a list already read (`/menu-answers` or `/sync`)."""
    for a in answers:
        sid, answer_id = a.get("session_id") or "", a.get("answer_id") or ""
        if not answer_id:
            continue
        with _ASKS_LOCK:
            waiter = _ASKS.get(sid)
            if waiter is not None:
                # Listed until its result is posted; deliver it once.
                if answer_id not in waiter["seen"]:
                    waiter["seen"].add(answer_id)
                    waiter["answer"] = a
                    waiter["ring"].set()
                continue
        _menu_answer_result(runner_id, sid, answer_id, "no_dialog")


def _ring_menu_answers(runner_id: str) -> None:
    """The `menu_answer` frame: drain now rather than at the next poll."""
    try:
        _drain_menu_answers(runner_id)
    except Exception as exc:  # noqa: BLE001 — the socket thread must survive
        _log(f"menu answer drain failed: {exc}")


def _execute_once(prompt: str, turn_id: str, emit, cwd=None, agent_slug=None,
                  resume_session_id=None) -> tuple[bool, str, str]:
    """One attempt at a turn, on this box's executor."""
    if stop_requested(turn_id):
        return False, "stopped before it started", ""
    return _executor().run_turn(prompt, turn_id, emit, cwd=cwd, agent_slug=agent_slug,
                                resume_session_id=resume_session_id)


def execute_prompt(prompt: str, turn_id: str, emit, cwd=None, agent_slug=None,
                   resume_session_id=None) -> tuple[bool, str, str]:
    """Run a turn, failing over down the Claude credential cascade on a usage cap.

    A subscription's weekly cap takes out EVERY agent on this box at once, and an
    unattended agent has no one to tell — the whole fleet would sit dead
    on one exhausted login while its drills reported a bare "You've hit your
    weekly limit". So a capped credential is not a turn failure: it is a signal to
    move to the next one and run the turn again.

    Retries are bounded by the number of credentials configured, and only a
    USAGE-CAP failure advances — a turn that failed on its own merits must not be
    re-run against every credential in turn (that would triple the blast radius of
    an ordinary bug and spend real money doing it).

    Every retry resumes the CALLER's session, never the failed attempt's: a
    credential is not part of a conversation, and transcripts live in the one
    `projects` directory every login links to (`_prepare_login_dir`), so the next
    credential can pick it up. A retry that dropped `--resume` would start a fresh
    conversation, and the moment it announced itself (`_announce_session`) it
    would become the session's resume target. The next turn would resume that near-empty
    transcript, and canopy-web would drop the session's history when its id changed.
    A weekly cap would thereby erase a long build conversation. A turn that had no session to resume
    still retries fresh: that attempt's partial session is never reused.

    A credential's own refusal ("You've hit your weekly limit · resets 9pm") is
    streamed as an assistant message like any reply, and every channel posts
    those as they land: a Slack thread opened ACE's answer with ACE's cap before
    the next credential ran the turn. So an attempt's refusal is held back
    (`_CredentialNotices`): dropped when the turn fails over, emitted only when
    the turn ends on that attempt.
    """
    notices = _CredentialNotices(emit)
    try:
        return _execute_down_the_cascade(prompt, turn_id, notices, cwd=cwd,
                                         agent_slug=agent_slug,
                                         resume_session_id=resume_session_id)
    finally:
        notices.release()


#: Longest assistant message that can be a credential's own refusal. The CLI's
#: cap and sign-in sentences are one line; anything longer is the agent talking
#: (perhaps about limits) and streams as it always did.
CREDENTIAL_NOTICE_MAX_CHARS = 300
#: Set by `run_claude` on an assistant event the CLI marked as a credential
#: error, so `_CredentialNotices` holds it back whatever its wording; stripped
#: before the event goes anywhere.
CREDENTIAL_ERROR_KEY = "credential_error"


class _CredentialNotices:
    """Wraps a turn's `emit`, holding back what a refused credential said until
    `execute_prompt` knows whether another credential will run the turn."""

    def __init__(self, emit):
        self._emit = emit
        self._held: list[dict] = []

    @staticmethod
    def _is_notice(event) -> bool:
        if not isinstance(event, dict) or event.get("kind") != "assistant":
            return False
        if event.get(CREDENTIAL_ERROR_KEY):
            return True   # the stream named it (`run_claude`); no text guess needed
        text = str((event.get("payload") or {}).get("text") or "").strip()
        return (0 < len(text) <= CREDENTIAL_NOTICE_MAX_CHARS
                and (_is_usage_cap(text) or _is_auth_required(text) or _is_out_of_credit(text)))

    def emit(self, events) -> None:
        held = [{k: v for k, v in e.items() if k != CREDENTIAL_ERROR_KEY}
                for e in events if self._is_notice(e)]
        rest = [e for e in events if not self._is_notice(e)]
        self._held.extend(held)
        if rest or not held:
            self._emit(rest)

    def drop(self) -> None:
        """The turn is failing over: the next credential answers instead."""
        self._held.clear()

    def release(self) -> None:
        """The turn ends on this attempt: what it said is the turn's to show."""
        held, self._held = self._held, []
        if held:
            self._emit(held)


def _known_unusable(label: str, now: float) -> bool:
    """What the box last proved says this credential cannot run a turn now: capped
    with its reset still ahead, signed out, or out of credit. A credential never
    asked, or one whose cap has reset, is worth trying."""
    with _PROBES_LOCK:
        p = dict(_PROBES.get(label) or {})
    status = p.get("status")
    if status == "capped":
        return _probe_reset(p) > now
    return status in ("dead", "no_credit")


def _next_untried(attempted: list[str], now: float | None = None) -> int | None:
    """The first credential, top to bottom, that this turn has not tried and that
    is not known to be unusable; None when there is none.

    From the TOP, never from where the box happens to be. `_CLAUDE_CRED_I` is one
    value for the whole process: wherever the last failover (any concurrent turn's)
    left it. Walking forward from it only moves DOWN the list, so a box parked on
    its last credential would try that one alone and call every credential
    exhausted while one above it answers a probe.
    """
    now = time.time() if now is None else now
    for i, (label, _var, _value) in enumerate(_CLAUDE_CREDS):
        if label not in attempted and not _known_unusable(label, now):
            return i
    return None


def _skipped_as_unusable(attempted: list[str], resets: list[float], capped: list[str],
                         dead: list[str], broke: list[str]) -> list[tuple[str, str]]:
    """The credentials this turn skipped as known unusable, added to the turn's own
    tallies (a capped one's future reset to `resets`); [(label, why)]."""
    now = time.time()
    out = []
    for label, _var, _value in _CLAUDE_CREDS:
        if label in attempted:
            continue
        with _PROBES_LOCK:
            p = dict(_PROBES.get(label) or {})
        status = p.get("status")
        if status == "capped":
            capped.append(label)
            if _probe_reset(p) > now:
                resets.append(_probe_reset(p))
            out.append((label, "capped"))
        elif status == "no_credit":
            broke.append(label)
            out.append((label, "out of credit"))
        elif status == "dead":
            dead.append(label)
            out.append((label, "signed out"))
    return out


def _execute_down_the_cascade(prompt: str, turn_id: str, notices: _CredentialNotices,
                              cwd=None, agent_slug=None,
                              resume_session_id=None) -> tuple[bool, str, str]:
    """`execute_prompt`'s loop; it drops `notices` each time it fails over.

    Each turn starts at the first credential that may work (`_next_untried`) and
    fails over to the next one it has not tried, so a credential above the one the
    box was last on is never skipped."""
    emit = notices.emit
    original_resume = resume_session_id
    attempted: list[str] = []
    resets: list[float] = []      # each capped credential's reset, epoch seconds
    capped_labels: list[str] = []
    dead_labels: list[str] = []
    broke_labels: list[str] = []  # out of credit: no reset, a person adds credit
    cap_line = ""                 # the first cap message, kept for the final note
    if _CLAUDE_CREDS:
        start = _next_untried([])
        # Every credential known unusable: ask the first anyway. It is fresh
        # evidence, and it is what a box with no probes did before.
        start = 0 if start is None else start
        if start != _CLAUDE_CRED_I:
            _apply_claude_credential(start, turn_id=turn_id)
    while True:
        ok, text, session_id = _execute_once(
            prompt, turn_id, emit, cwd=cwd, agent_slug=agent_slug,
            resume_session_id=resume_session_id)
        label = _claude_cred_label()
        attempted.append(label)
        fault = _CREDENTIAL_FAULT.pop(turn_id, None)
        if stop_requested(turn_id):
            # A person stopped it: never fail over and run it again.
            return ok, text, session_id
        # What the stream said wins; the text matchers are the fallback for an
        # executor (or an older CLI) that said nothing structured.
        if fault:
            capped, dead, broke = fault == "capped", fault == "dead", fault == "no_credit"
        else:
            broke = _is_out_of_credit(text)
            capped = not broke and _is_usage_cap(text)
            dead = not broke and _is_auth_required(text)
        hint = _CAP_RESET_HINT.pop(turn_id, None)
        reset = None
        if capped and not ok:
            reset = hint or _cap_reset_epoch(text)
            if reset and reset > time.time():
                resets.append(reset)
            else:
                reset = None
        if ok or not (capped or dead or broke):
            if ok:
                _record_outcome(label, "ok", detail="ran a turn")
            return ok, text, session_id
        if broke:
            # Moves on like a cap, but nothing resets it: the owner is told now.
            broke_labels.append(label)
            _record_outcome(label, "no_credit", detail=_fault_line(text, _is_out_of_credit))
            _log(f"turn {turn_id[:8]}: {label} is out of credit")
            _notify_out_of_credit(label, turn_id)
        elif capped:
            capped_labels.append(label)
            _record_outcome(label, "capped", detail=_fault_line(text, _is_usage_cap),
                            reset=reset)
            cap_line = cap_line or _fault_line(text, _is_usage_cap)
            _log(f"turn {turn_id[:8]}: {label} is at its usage cap")
        elif not fault and capped_labels and _is_bare_acp_refusal(text):
            # The box login capped, then the setup-token answered ACP's bare
            # `auth_required`. Every credential was out of usage, but this was
            # read as "not signed in": a false alert, and a note telling a person
            # to re-mint a token that would reset on its own. ACP gives the same
            # bare refusal for a capped token and a dead one, so once this turn
            # has seen a cap it counts as capped. A token that is really dead
            # still shows up as dead on the first turn after the caps reset.
            capped_labels.append(label)
            _record_outcome(label, "capped", detail="refused the session after a cap")
            _log(f"turn {turn_id[:8]}: {label} refused the session after a cap — "
                 "counted as capped")
        elif not fault and _is_bare_acp_refusal(text) and _probe_says_capped(label, resets, turn_id):
            # ONE setup-token, at its weekly cap, answers ACP's bare refusal, and
            # with nothing else in the turn to have capped first, every turn would
            # say "not signed in". The refusal
            # does not say which it is, so the credential is asked directly.
            capped_labels.append(label)
            cap_line = cap_line or _PROBES.get(label, {}).get("detail", "")
        else:
            # An unusable credential either way, so it advances the same as a cap
            # — but the REASON is carried to the terminal message below, because
            # "wait for the reset" is wrong advice for a token that has none.
            dead_labels.append(label)
            if fault or not _is_bare_acp_refusal(text):
                # The CLI's own sentence, or its structured error: evidence. A
                # bare refusal's probe has already recorded what it found, and
                # "unknown" stays unknown.
                _record_outcome(label, "dead", detail=_fault_line(text, _is_auth_required))
            _log(f"turn {turn_id[:8]}: {label} is not signed in")
            _notify_auth_required(label, turn_id)
        nxt = _next_untried(attempted)
        if nxt is not None:
            _apply_claude_credential(nxt, turn_id=turn_id)
        else:
            # Before giving up: re-read the bundle. An operator who just ran
            # `canopy runner credential` to rescue a stuck box should not also
            # have to restart the service — the credentials are staged into this
            # process at start-up, so without this the fix sits on canopy-web,
            # invisible, until something bounces the runner.
            if _reload_claude_credentials():
                _log(f"turn {turn_id[:8]}: picked up new credentials — retrying")
                notices.drop()
                resume_session_id = original_resume
                continue
            # The ones skipped as known unusable count too: a capped one's reset
            # decides how long the box parks, and the note names every one.
            skipped = _skipped_as_unusable(attempted, resets, capped_labels,
                                           dead_labels, broke_labels)
            if skipped:
                attempted = attempted + [f"{lb} (known {why})" for lb, why in skipped]
            # Nothing left to fail over to. Say so in the turn's own text: the
            # bare cap message names a reset time but never says the fleet has
            # run out of credentials entirely, which is the thing a human has to
            # act on.
            if not capped_labels and not broke_labels:
                # Deliberately does NOT mention waiting: this is the state that
                # never clears on its own, and telling an operator a cap will
                # reset is how a box sits dead for a day.
                note = (f"[runner] this box is not signed in to Claude (tried: "
                        f"{', '.join(attempted)}). This will NOT clear on its own — "
                        f"someone has to re-authenticate the subscription and set the "
                        f"token (`canopy runner credential`).")
            elif not capped_labels:
                # Only credit is gone: nothing resets on its own. Paused so other
                # runners take the work, and re-probed until someone adds credit.
                until = _park_until_cap_resets(
                    [], "", turn_id, why=f"out of credit ({', '.join(broke_labels)})")
                note = (f"[runner] out of credit — every Claude credential on this box "
                        f"is out of credit or not working (tried: {', '.join(attempted)}). "
                        f"This will NOT clear on its own: someone has to add credit to "
                        f"{', '.join(broke_labels)} or set a new credential (`canopy runner "
                        f"credential`). This runner has paused itself so other runners "
                        f"take its work, and checks again at {until}.")
            else:
                until = _park_until_cap_resets(resets, cap_line or text, turn_id)
                _notify_out_of_usage(capped_labels, dead_labels, until, turn_id)
                note = (f"[runner] out of Claude usage — every Claude credential on "
                        f"this box is exhausted (tried: {', '.join(attempted)})."
                        f"{' ' + cap_line if cap_line else ''} This runner has paused "
                        f"itself until {until} so other runners take its work; it "
                        f"resumes on its own then, or sooner if a new credential is "
                        f"set (`canopy runner credential`) and it is unpaused.")
                if broke_labels:
                    note += (f" Separately, {', '.join(broke_labels)} is out of credit "
                             f"and will NOT clear on its own — someone has to add credit.")
                if dead_labels:
                    note += (f" Separately, {', '.join(dead_labels)} is not signed in "
                             f"and will NOT clear on its own — someone has to "
                             f"re-authenticate it.")
            return ok, f"{text}\n\n{note}", session_id
        notices.drop()
        # Resume what the caller asked for, not whatever the failed attempt
        # opened (see `execute_prompt`).
        resume_session_id = original_resume


def _fault_line(text: str, matches) -> str:
    """The line of a refused turn's text that says why: the one the text matcher
    knows, else the first line, since a fault the stream named may be worded in
    a way no matcher knows ("API Error: 401 OAuth access token is invalid")."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    return next((ln for ln in lines if matches(ln)), lines[0] if lines else "")[:300]


def _probe_says_capped(label: str, resets: list[float], turn_id: str) -> bool:
    """Probe the credential a bare ACP refusal came from. True (and its reset
    appended) when it is at its usage cap; the result is recorded either way."""
    probe = _probe_credential(_CLAUDE_CRED_I)
    _record_probe(probe)
    _log(f"turn {turn_id[:8]}: {label} refused the session; probe says {probe['status']}")
    if probe["status"] != "capped":
        return False
    reset = probe.get("reset")
    if reset and reset > time.time():
        resets.append(reset)
    return True


def _stream_claude(proc, turn_id: str, emit, stderr_path: pathlib.Path, stderr_file=None, *,
                   progress: dict | None = None):
    """Read one `claude -p` attempt's stream-json to its end: emit the live events,
    ship the raw lines, and return (ok, final_text, cli_session_id, lines_seen,
    loop_error). `proc` is a Popen or a `RelayProc` (a turn that outlives this
    daemon); for a relay the progress through the stream is recorded as it goes,
    and an ADOPTED attempt passes it back as `progress` so it re-reads the stream
    from the start for its state but emits and ships nothing twice."""
    progress = dict(progress or {})
    skip_emit = int(progress.get("emitted") or 0)
    skip_post = int(progress.get("posted") or 0)
    record = getattr(proc, "record_progress", None)
    final_text = ""
    cli_session_id = ""
    ok = True
    lines_seen = 0
    # What the stream itself says about the credential (`_credential_fault`):
    # the first fault seen, and the reset a rejected rate limit names.
    fault, fault_reset = None, None
    batch: list[dict] = []
    # An adopted attempt keeps its predecessor's batch ids: the server dedups a
    # repeated last batch, so the one in flight at the restart is not stored twice.
    attempt_id = str(progress.get("attempt_id") or uuid.uuid4().hex[:8])
    transcript_buf: list[str] = []
    transcript_bytes = 0
    transcript_seq = int(progress.get("seq") or 0)
    # Lines appended to the transcript buffer, and the count through which the
    # transcript is posted / the events are emitted (what an adopter skips).
    appended = 0
    marks = {"posted": skip_post, "emitted": skip_emit}

    def _record() -> None:
        if record is not None:
            record({"attempt_id": attempt_id, "seq": transcript_seq,
                    "posted": marks["posted"], "emitted": marks["emitted"]})
    transcript_stopped = False  # latched True once the server reports `truncated`
    # Guards transcript_buf/transcript_bytes/transcript_seq/transcript_stopped —
    # held only for FAST, non-blocking mutations (list swap, int increment).
    # Never held across network I/O (review N2): the read loop's per-line
    # append takes this lock on every single line, so if it also covered the
    # POST it would stall stdout-draining for as long as canopy-web is slow —
    # the same full-pipe-stall failure mode N1 fixes, just caused by a slow
    # server instead of a raised exception.
    transcript_lock = threading.Lock()
    # Separate lock serializing actual POSTING order across the two producers
    # (the read loop's own byte-triggered flush, and the periodic thread
    # below) — held ACROSS the network call, unlike transcript_lock. Without
    # this, two concurrent flushes could swap out their content in order but
    # POST in the opposite order if the earlier one is slower (e.g. retrying
    # a 500), corrupting the transcript's byte ordering. Acquired for the
    # whole of one flush_transcript() call (swap included), so at most one
    # flush is ever "in flight".
    #
    # Documented residual (measured, review N2 round 2): this fixes the
    # COMMON case — a turn that stays under TRANSCRIPT_FLUSH_BYTES is never
    # stalled by a slow/failing canopy-web, because the periodic thread is
    # the only thing ever waiting on a POST and the read loop's per-line
    # append only ever touches the fast `transcript_lock`. But if a turn
    # CROSSES the byte trigger WHILE the periodic thread's flush is already
    # mid-POST, the read loop's OWN inline `flush_transcript()` call (below)
    # blocks acquiring `transcript_post_lock` for that entire POST (up to
    # ~182s across retries) before it can even swap its new content out —
    # i.e. the read loop genuinely stalls in that narrower case, not just
    # "another flush". Bounded and rarer than the pre-fix behavior (which
    # stalled on EVERY line, not just a threshold-crossing one), and
    # correctness (never posting out of order) is worth that residual — but
    # it is a real stall on the read loop, not merely a flush-vs-flush one.
    transcript_post_lock = threading.Lock()
    transcript_flush_stop = threading.Event()

    def flush():
        # Swap BEFORE calling emit (same pattern as flush_transcript's swap-
        # before-post): if `emit` raises, `batch` must already be empty, or
        # the `finally` block's own `flush()` call (see below) would re-emit
        # the identical batch a second time — a duplicate-events bug this
        # test suite caught while building a genuine mid-loop-exception case
        # for N1 (a raising `emit` left `batch` non-empty under the old
        # emit-then-clear order).
        nonlocal batch
        if not batch:
            return
        pending = batch
        batch = []
        through = lines_seen
        emit(pending)
        marks["emitted"] = max(marks["emitted"], through)
        _record()

    def flush_transcript():
        # transcript_post_lock is held for the WHOLE call (swap through the
        # last POST) so at most one flush is ever in flight and posts land in
        # swap order — but transcript_lock (the one the read loop's per-line
        # append also needs) is only ever held for the swap itself and for
        # each seq allocation, never across `_post_transcript_batch`'s network
        # call (review N2 — see the lock declarations above for why).
        nonlocal transcript_buf, transcript_bytes, transcript_seq, transcript_stopped, appended
        with transcript_post_lock:
            with transcript_lock:
                if not transcript_buf or transcript_stopped:
                    transcript_buf = []
                    transcript_bytes = 0
                    return
                pending = transcript_buf
                transcript_buf = []
                transcript_bytes = 0
                through = appended
            for chunk in _chunk_transcript_lines(pending):
                with transcript_lock:
                    if transcript_stopped:
                        return
                    transcript_seq += 1
                    seq = transcript_seq
                if not _post_transcript_batch(turn_id, attempt_id, seq, chunk):
                    with transcript_lock:
                        transcript_stopped = True
                    return
            marks["posted"] = max(marks["posted"], through)
            _record()

    def _periodic_flush() -> None:
        # The byte-size flush trigger below only runs when a NEW line arrives,
        # so a long-quiet stdout (a multi-minute tool call — CLAUDE.md's own
        # worked example is 296s) would otherwise hold buffered lines in RAM
        # indefinitely, lost to any crash/SIGTERM/instance-stop in the
        # meantime (review finding I2). This thread is what makes
        # TRANSCRIPT_FLUSH_SECONDS actually periodic rather than "on the next
        # line after N seconds".
        while not transcript_flush_stop.wait(TRANSCRIPT_FLUSH_SECONDS):
            flush_transcript()

    flusher = threading.Thread(
        target=_periodic_flush, daemon=True, name=f"transcript-flush-{turn_id[:8]}",
    )
    flusher.start()

    loop_error: Exception | None = None
    try:
        for line in proc.stdout:  # type: ignore[union-attr]
            line = line.strip()
            if not line:
                continue
            lines_seen += 1
            should_flush = False
            if lines_seen > skip_post:
                with transcript_lock:
                    transcript_buf.append(line)
                    appended = lines_seen
                    transcript_bytes += len(line.encode("utf-8"))
                    should_flush = transcript_bytes >= TRANSCRIPT_FLUSH_BYTES
            # `flush_transcript()` is called AFTER the `with` block exits, on
            # purpose: this is the one line the whole deadlock-freedom
            # argument rests on. flush_transcript() itself acquires
            # transcript_post_lock THEN transcript_lock (L2 -> L1) — calling
            # it while still holding transcript_lock here would attempt the
            # inverse order (L1 already held, then try to take L2 inside),
            # which is exactly the shape of an AB/BA deadlock the moment two
            # threads do it in opposite orders. Releasing L1 first keeps
            # every acquisition in this file on the single L2 -> L1 order.
            if should_flush:
                flush_transcript()
            try:
                evt = json.loads(line)
            except json.JSONDecodeError:
                continue
            if evt.get("session_id"):
                if evt["session_id"] != cli_session_id:
                    _announce_session(turn_id, evt["session_id"])
                cli_session_id = evt["session_id"]
            etype = evt.get("type")
            evt_fault, evt_reset = _credential_fault(evt)
            fault = fault or evt_fault
            fault_reset = fault_reset or evt_reset
            if etype == "assistant":
                for block in (evt.get("message", {}).get("content") or []):
                    if said := _spoken_text(block):
                        event = {"kind": "assistant", "payload": {"text": said}}
                        if evt_fault:
                            event[CREDENTIAL_ERROR_KEY] = evt.get("error")
                        batch.append(event)
                    elif block.get("type") == "tool_use":
                        # `id` here is the tool_use block's own id — the SAME value the
                        # matching tool_result block calls `tool_use_id`. Carrying it on
                        # both events (RC/run-convergence PR3) is what lets the client
                        # pair a tool_end to its tool_start by id instead of by stream
                        # order, which is ambiguous the moment two tool calls overlap
                        # (parallel tool_use) or share a name. Field name is deliberately
                        # "id" here (not "tool_use_id") to match the raw Anthropic
                        # tool_use block shape the frontend's pairing already reads
                        # (content.id / content.tool_use_id — see pairToolMessages.ts).
                        batch.append({
                            "kind": "tool_start",
                            "payload": {
                                "id": block.get("id", ""),
                                "name": block.get("name", ""),
                                "input": block.get("input") or {},
                            },
                        })
            elif etype == "user":
                for block in (evt.get("message", {}).get("content") or []):
                    if block.get("type") == "tool_result":
                        batch.append({
                            "kind": "tool_end",
                            "payload": {
                                "tool_use_id": block.get("tool_use_id", ""),
                                "is_error": bool(block.get("is_error", False)),
                                "content": block.get("content"),
                            },
                        })
            elif etype == "result":
                final_text = evt.get("result", "") or ""
                ok = not evt.get("is_error", False)
            if lines_seen <= skip_emit:
                batch.clear()  # emitted before the restart; parsed only for its state
            elif len(batch) >= 10:
                flush()
    except Exception as exc:  # noqa: BLE001 — must not lose buffered events/transcript
        loop_error = exc
    finally:
        # Everything here runs whether the loop finished cleanly, raised, or
        # the process is still alive (review finding I3: the ORIGINAL code had
        # no try/finally at all, so an exception mid-loop — e.g. the WS `emit`
        # breaking on a dropped socket — dropped every buffered line/event).
        transcript_flush_stop.set()
        # CLOSE STDOUT BEFORE REAPING, unconditionally, regardless of whether
        # the loop reached EOF (review N1). On a mid-loop exception `claude`
        # can still be RUNNING with its stdout pipe no longer drained; once
        # the 64KB pipe buffer fills, the child blocks on write and a bare
        # `proc.wait()` NEVER RETURNS. That doesn't just fail this turn — it
        # means run_claude() itself never returns, so the caller's own
        # `finally: lease_stop.set()` never runs, the lease-renewal thread
        # keeps heartbeating this turn EXECUTING forever, and
        # one_executing_turn_per_agent wedges the whole agent permanently
        # (the exact "wedged-but-heartbeating runner" pathology CLAUDE.md
        # documents) — worse than the turn simply failing. Closing the read
        # end delivers EPIPE/SIGPIPE to a child still blocked writing, which
        # is what actually unblocks it — kill() alone would not (a blocked
        # write doesn't unblock just because the process received SIGKILL any
        # sooner than it would have anyway; closing the pipe is what matters).
        #
        # KILL ONLY IF A BOUNDED WAIT TIMES OUT (review N4) — never
        # unconditionally. `claude` finishing normally often does a little
        # work AFTER its last stream-json line (whatever it takes to close
        # out its own `~/.claude/projects/<enc>/<id>.jsonl` transcript — the
        # very file this PR's `--resume`/I1/C2 depend on); an unconditional
        # SIGKILL the instant stdout EOFs was measured to hit that window and
        # both flip a clean turn's outcome to `ok=False` AND risk truncating
        # that transcript file. `Popen.kill()` on an already-exited process is
        # in fact safe on its own terms (`send_signal` polls `self.poll()`
        # first and no-ops on a dead process, Python 3.9+/bpo-38630) — but
        # "safe to call" was never the point; calling it on a process that
        # was about to exit cleanly, before giving it the chance to, is the
        # bug. Wait first; escalate only on a genuine timeout.
        try:
            proc.stdout.close()  # type: ignore[union-attr]
        except Exception:  # noqa: BLE001 — best-effort; still try to wait below
            pass
        try:
            proc.wait(timeout=PROC_REAP_TIMEOUT_SECONDS)
        except Exception:  # noqa: BLE001 — subprocess.TimeoutExpired or worse: escalate
            try:
                proc.kill()
                proc.wait(timeout=PROC_REAP_TIMEOUT_SECONDS)
            except Exception:  # noqa: BLE001 — truly never block cleanup on this
                _log(f"warn: turn {turn_id[:8]}: could not reap the claude "
                     "subprocess (pid may be leaked) — continuing rather than "
                     "blocking the runner")
        if stderr_file is not None:
            stderr_file.close()
        try:
            flush()  # calls the caller-supplied `emit` — can itself raise (e.g. a dead WS)
        except Exception as exc:  # noqa: BLE001 — cleanup must not lose flush_transcript below
            if loop_error is None:
                loop_error = exc
        flush_transcript()  # never raises — _post_transcript_batch swallows everything
    if loop_error is not None:
        ok = False
        final_text = final_text or f"runner error while streaming claude output: {loop_error}"
    elif proc.returncode != 0 and not final_text:
        ok = False
        try:
            tail = stderr_path.read_text(errors="replace")
        except OSError:
            tail = ""
        final_text = tail[-500:]
    if getattr(proc, "lost", ""):
        # The process went away without an exit status (`RelayProc.poll`): say so,
        # never only an empty stderr tail.
        ok = False
        final_text = (f"{final_text}\n\n" if final_text else "") + proc.lost
    if fault and not ok:
        # For `execute_prompt`'s cascade, which reads this before any text.
        _CREDENTIAL_FAULT[turn_id] = fault
        if fault == "capped" and fault_reset:
            _CAP_RESET_HINT[turn_id] = fault_reset
    _lifecycle(turn_id, "exited", pid=getattr(proc, "pid", 0), code=getattr(proc, "returncode", None),
               ok=ok, session=cli_session_id, lines=lines_seen)
    return ok, final_text, cli_session_id, lines_seen, loop_error


def run_claude(prompt: str, turn_id: str, emit, cwd: pathlib.Path | None = None,
               agent_slug: str | None = None, resume_session_id: str | None = None,
               _resume_retried: bool = False) -> tuple[bool, str, str]:
    """Run `claude -p` on the prompt, streaming stream-json events via `emit`
    (a callable taking a list of event dicts — WS or REST). Returns
    (ok, final_text, cli_session_id).

    `cwd` lets the caller run this IN an agent's real clone (see `_turn_cwd`)
    instead of a throwaway scratch dir; None keeps the original scratch-dir
    behavior (project/session turns, or an agent with no bootstrapped clone).
    `agent_slug` layers that agent's provisioned env on top (see `_agent_env`).

    Every raw stream-json line the CLI emits — regardless of whether it parses —
    is ALSO forwarded verbatim to POST /turns/{id}/transcript, batched by bytes
    (never held entirely in memory) and flushed periodically and at the end; see
    `_post_transcript_batch` / TRANSCRIPT_FLUSH_*. This is IN ADDITION to the
    reduced TurnEvents `emit` carries for the live UI — the transcript is the
    durable, re-derivable artifact (cost/structure), the ledger stays the live
    stream.

    `cli_session_id` is the CLI's own session id, captured from the first event
    that carries one (normally `system`/`init`, fired before any other output) —
    the caller round-trips it through record-session so a LATER turn on the same
    canopy Session can pass it back as `resume_session_id` here.

    `resume_session_id`, if given, is verified FIRST against the local
    filesystem (`_resume_target_exists` — Claude Code resolves `--resume` by
    cwd-derived project dir, so a session captured under a different cwd is
    invisible here regardless of the id) and dropped to a fresh spawn
    immediately if that fails, rather than ever invoking a doomed `--resume`.
    As a second-layer safety net — if the file existed but the CLI still
    yields NOTHING (exits non-zero having emitted no stream-json lines at
    all) — this retries ONCE as a fresh spawn (`_resume_retried` guards
    against looping), mirroring the reuse-then-fall-back-to-create pattern
    runner/canopy_runner/execute.py already uses for emdash sessions: never
    assume continuity works, always have a cold-start fallback.
    """
    workdir = cwd if cwd is not None else pathlib.Path(WORK_DIR) / turn_id[:8]
    workdir.mkdir(parents=True, exist_ok=True)
    if resume_session_id and not _resume_target_exists(workdir, resume_session_id):
        _log(f"resume target {resume_session_id!r} not found under {workdir} "
             f"(turn {turn_id[:8]}); treating as a fresh spawn")
        resume_session_id = None
        _starting_fresh()
    cmd = _claude_cmd(prompt, resume_session_id)
    _log(f"exec: claude -p (turn {turn_id[:8]}) in {workdir}"
         + (f" --resume {resume_session_id}" if resume_session_id else ""))
    # stderr goes to a file, not PIPE: a chatty claude can fill the 64KB pipe buffer
    # while we're only reading stdout, deadlocking the process. A file has no such
    # limit; we tail it for the failure path below.
    # A resume-fallback retry (_resume_retried=True) writes to a DIFFERENT file
    # than the original attempt, so a failed --resume's stderr — the only
    # evidence of why it failed — survives the fresh-spawn retry instead of
    # being truncated by its `.open("w")` (review finding M2).
    stderr_path = workdir / ("stderr.resume-retry.log" if _resume_retried else "stderr.log")
    proc, stderr_file = _spawn_cli(turn_id, cmd, workdir, _agent_env(agent_slug), stderr_path)
    # The relay writes the CLI's stderr itself, beside its output.
    stderr_path = getattr(proc, "stderr_path", None) or stderr_path
    # Reachable by a stop from here on (`request_stop`).
    _register_cli_proc(turn_id, proc)
    _lifecycle(turn_id, "started", pid=getattr(proc, "pid", 0), agent=agent_slug or "", executor="cli",
               resume=resume_session_id or "", cwd=str(workdir))
    ok, final_text, cli_session_id, lines_seen, loop_error = _stream_claude(
        proc, turn_id, emit, stderr_path, stderr_file)
    if (resume_session_id and not _resume_retried and lines_seen == 0
            and loop_error is None and proc.returncode != 0
            and not stop_requested(turn_id)):  # a stopped turn is not a failed resume
        # The CLI emitted NOTHING at all before exiting even though the
        # transcript file existed at start (already verified above) — some
        # other resume failure (a corrupt/incompatible file, a CLI version
        # mismatch). Fall back to a fresh spawn rather than surfacing a cold
        # "resume failed" as the turn's result. A failure AFTER real output
        # happened is a genuine task failure and must not retry (that would
        # silently duplicate work/tokens).
        _log(f"resume of session {resume_session_id!r} yielded nothing "
             f"(turn {turn_id[:8]}); falling back to a fresh spawn")
        _starting_fresh()
        return run_claude(prompt, turn_id, emit, cwd=cwd, agent_slug=agent_slug,
                           resume_session_id=None, _resume_retried=True)
    return ok, final_text, cli_session_id


# ── GitHub: the agent owner's identity, one turn at a time ──────────────────
#
# There is no box-wide GitHub credential: a shared fine-grained PAT exported as
# GH_TOKEN into this process (so every turn inherited it) and written to a global
# ~/.git-credentials would make every agent push as whoever made that token, with
# whatever it could do, and unable to open a pull request. Each TURN asks canopy-web for its agent
# owner's token for that agent (delegated in its vault), and it goes into that turn's
# environment and nowhere else, so two concurrent turns for agents with
# different owners cannot see each other's.

#: Variables that may carry a GitHub credential into a turn from anywhere but
#: `_github_turn_env`: this process's own environment, or an agent's rendered
#: `.env`. Stripped from every turn, so a turn with no delegation has NO GitHub
#: identity rather than a leftover one.
_GITHUB_ENV_KEYS = ("GH_TOKEN", "GITHUB_TOKEN", "GH_ENTERPRISE_TOKEN")


def _retire_shared_github_credentials() -> None:
    """Remove what the shared-PAT era left on this box: the global
    `~/.git-credentials` store and the `credential.helper store` pointing at it,
    and any GitHub token in this process's environment. Idempotent; run at every
    start, because a box that updated in place still has them."""
    for key in _GITHUB_ENV_KEYS:
        os.environ.pop(key, None)
    creds = pathlib.Path.home() / ".git-credentials"
    try:
        if creds.exists():
            creds.unlink()
            _log("removed the shared ~/.git-credentials (GitHub is per turn now)")
    except OSError as exc:
        _log(f"warn: could not remove {creds}: {exc}")
    try:
        helper = subprocess.run(["git", "config", "--global", "--get", "credential.helper"],
                                capture_output=True, text=True, timeout=10).stdout.strip()
        if helper == "store":
            subprocess.run(["git", "config", "--global", "--unset", "credential.helper"],
                           capture_output=True, timeout=10)
    except Exception as exc:  # noqa: BLE001
        _log(f"warn: could not unset the global git credential helper: {exc}")


#: The credential helper a turn's git uses. It reads GH_TOKEN from the turn's own
#: environment at the moment git asks, so it holds nothing itself, and the empty
#: first entry clears any helper configured globally for github.com.
_GIT_HELPER = '!f() { test "$1" = get || exit 0; echo username=x-access-token; echo "password=$GH_TOKEN"; }; f'


def github_env(token: str, *, git_name: str = "", git_email: str = "",
               requested_by: str = "") -> dict:
    """The environment that gives a subprocess — and only it — a GitHub identity.

    `gh` reads GH_TOKEN; `git` gets a helper through GIT_CONFIG_COUNT/KEY/VALUE,
    which applies to that process tree and touches no config file. Commits carry
    the owner's identity instead of "Ubuntu <ubuntu@ip-…>". Every key is always
    present, blank when unknown, so a turn's env never inherits a stale one.
    """
    env = {
        "GH_TOKEN": token,
        "GITHUB_TOKEN": token,
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "credential.https://github.com.helper",
        "GIT_CONFIG_VALUE_0": "",
        "GIT_CONFIG_KEY_1": "credential.https://github.com.helper",
        "GIT_CONFIG_VALUE_1": _GIT_HELPER,
        "CANOPY_REQUESTED_BY": requested_by,
    }
    if git_name and git_email:
        env.update({"GIT_AUTHOR_NAME": git_name, "GIT_AUTHOR_EMAIL": git_email,
                    "GIT_COMMITTER_NAME": git_name, "GIT_COMMITTER_EMAIL": git_email})
    return env


#: Where a chat's key (canopy_sessions.ChatKey) is left for the one Claude session
#: driving that chat — see `_chat_key_env`.
CHAT_KEY_ROOT = pathlib.Path.home() / ".canopy" / "chat"
_CHAT_ID = re.compile(r"^[0-9a-fA-F-]{8,64}$")


def _chat_key_env(turn: dict) -> dict:
    """Give this chat turn its chat's key, and only this turn.

    canopy mints a key when a runner claims a chat's turn; presenting it (the
    `X-Canopy-Chat-Key` header) reaches that chat's secrets and page and nothing
    else. `canopy secret` reads it from CANOPY_CHAT_KEY. The MCP headers helper
    cannot — Claude Code strips secret-looking variables from its environment —
    so the key is also written to `~/.canopy/chat/chat/<chat id>.key` (0600) and
    the helper finds it through CANOPY_CHAT_SESSION, which is not a secret."""
    key = str(turn.get("chat_key") or "")
    chat_id = _chat_session_id(turn)
    if not key or not _CHAT_ID.match(chat_id):
        return {}
    try:
        _write_private_text(CHAT_KEY_ROOT / "chat" / f"{chat_id}.key", key)
    except OSError as exc:
        _log(f"warn: could not leave chat {chat_id[:8]}'s key for its MCP helper: {exc}")
    return {"CANOPY_CHAT_KEY": key, "CANOPY_CHAT_SESSION": chat_id}


#: Set for a turn held on a host site's page (canopy-web `ClaimedTurnOut.page_site`):
#: the site's name. Not a secret — it lets the agent's own code (an MCP headers helper)
#: know that here it must not authenticate as the agent at that site.
PAGE_SITE_ENV = "CANOPY_PAGE_SITE"
_ENV_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,100}$")


def page_site(turn: dict) -> tuple[str, frozenset]:
    """(site, withheld credential names) for a turn held on a site's page, else ("", ∅).

    canopy-web decides it (`published_profiles.page_turn`): the conversation is on a site the
    agent serves, so the agent reaches that site only as the person who sent, through
    canopy's gateway — never with its own login there, which this turn must not hold."""
    block = turn.get("page_site")
    if not isinstance(block, dict):
        return "", frozenset()
    site = str(block.get("site") or "").strip()
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,100}", site):
        return "", frozenset()
    names = block.get("withheld") if isinstance(block.get("withheld"), list) else []
    return site, frozenset(str(n) for n in names if _ENV_NAME.match(str(n)))


def _page_site_env(turn: dict) -> dict:
    site, _withheld = page_site(turn)
    return {PAGE_SITE_ENV: site} if site else {}


def _withheld() -> frozenset:
    """This thread's turn's withheld credential names (`page_site`)."""
    return getattr(_TURN_ENV, "withheld", None) or frozenset()


SCOPED_TOKEN_ROOT = pathlib.Path.home() / ".canopy" / "scoped"
_SCOPED_KEEP_SECONDS = 7 * 24 * 3600


def _scoped_token_env(turn: dict) -> dict:
    """A full-profile turn asked by someone who is not the agent's owner, an admin
    or canopy (an editor line on the access list) reaches canopy's MCP as its ASKER, not as
    this box's PAT (who-is-asking phase 5).

    canopy hands such a turn a caller token (`scoped`) with the claim. The MCP
    headers helper cannot read it from the environment — Claude Code strips
    secret-looking variables — so it is written to `~/.canopy/scoped/turn/<id>.token`
    (0600) and the helper finds it through CANOPY_SCOPED_TURN, a turn id, which is
    not a secret. Once that variable is set the helper NEVER falls back to a PAT:
    a missing file makes it send an invalid header. A write that fails refuses the
    turn (ConfineError) rather than run it on the box's credential."""
    token = str(turn.get("mcp_token") or "")
    turn_id = str(turn.get("id") or "")
    if not token:
        return {}
    if not _CHAT_ID.match(turn_id):
        raise ConfineError("this turn's id is not a plain id, so its canopy token cannot be left")
    d = SCOPED_TOKEN_ROOT / "turn"
    try:
        _write_private_text(d / f"{turn_id}.token", token)
        now = time.time()
        for old in d.glob("*.token"):
            try:
                if now - old.stat().st_mtime > _SCOPED_KEEP_SECONDS:
                    old.unlink()
            except OSError:
                continue
    except OSError as exc:
        raise ConfineError(f"could not leave the session's canopy token: {exc}") from exc
    return {"CANOPY_SCOPED_TURN": turn_id}


#: Where a turn's own agent login waits for the MCP headers helper, by turn id.
AGENT_TOKEN_ROOT = pathlib.Path.home() / ".canopy" / "agent-token"
_AGENT_TOKEN_KEEP_SECONDS = 24 * 3600


def _agent_token_env(runner_id: str, turn: dict) -> dict:
    """This turn's OWN canopy login as its agent, from canopy-web — or nothing, and
    the agent acts with its stored `canopy-pat` exactly as before (phase 1 of the
    turn-scoped agent token).

    Asked with this box's runner token (a PAT is refused by design), only for a
    full-profile agent turn — a confined turn never gets here. The token, which
    canopy-web revokes when the turn ends, goes:
      * into the turn's env as CANOPY_WEB_PAT — layered over the agent's own .env,
        so the canopy CLI and the agent's scripts act with it;
      * into `~/.canopy/agent-token/turn/<turn id>.token` (0600) for the canopy-web
        MCP headers helper, which never sees a secret-looking variable but does see
        CANOPY_TURN_ID. Removed when the turn ends (`_remove_agent_token`).
    Any refusal — an older canopy-web, no runner token, an agent with no login —
    is logged and the turn runs as it did before. Opt out: CANOPY_TURN_AGENT_TOKEN=0.

    When it falls back, the env says why in CANOPY_LOGIN_FALLBACK (a short code the canopy
    CLI and MCP headers helper send as `X-Canopy-Login-Fallback`, so canopy-web records why
    each use of the stored login happened); with a turn login it is set empty."""
    slug = _turn_agent_slug(turn)
    turn_id = str(turn.get("id") or "")
    if not slug or not _CHAT_ID.match(turn_id):
        return {}
    if os.environ.get("CANOPY_TURN_AGENT_TOKEN", "1").strip() == "0":
        return {LOGIN_FALLBACK_ENV: "opted-out"}
    if not _bearer().startswith("crt_"):
        _log(f"turn {turn_id[:8]}: no runner token, so no turn-scoped login — {slug} "
             f"acts with its stored canopy-pat")
        return {LOGIN_FALLBACK_ENV: "no-runner-token"}
    status, body = _api("POST", f"/runners/{runner_id}/turns/{turn_id}/agent-token")
    body = body if isinstance(body, dict) else {}
    token = str(body.get("token") or "") if status == 200 else ""
    if not token or body.get("agent_slug") != slug:
        _log(f"turn {turn_id[:8]}: no turn-scoped login (HTTP {status}) — {slug} acts "
             f"with its stored canopy-pat")
        return {LOGIN_FALLBACK_ENV: _login_fallback_reason(status)}
    d = AGENT_TOKEN_ROOT / "turn"
    try:
        _write_private_text(d / f"{turn_id}.token", token)
        now = time.time()
        for old in d.glob("*.token"):
            try:
                if now - old.stat().st_mtime > _AGENT_TOKEN_KEEP_SECONDS:
                    old.unlink()
            except OSError:
                continue
    except OSError as exc:
        # The env still carries it; the MCP helper falls back to the stored PAT.
        _log(f"warn: could not leave turn {turn_id[:8]}'s login for its MCP helper: {exc}")
    _log(f"turn {turn_id[:8]}: {slug} acts with a turn-scoped canopy login "
         f"(expires {body.get('expires_at') or '?'})")
    return {"CANOPY_WEB_PAT": token, LOGIN_FALLBACK_ENV: ""}


#: Why a turn acts with its agent's STORED canopy login rather than its own: the canopy CLI
#: and MCP headers helper send it as `X-Canopy-Login-Fallback` (canopy-web records each use).
LOGIN_FALLBACK_ENV = "CANOPY_LOGIN_FALLBACK"


def _login_fallback_reason(status) -> str:
    """`turn-token-refused-<status>` when canopy-web answered no, else `turn-token-error`."""
    try:
        code = int(status)
    except (TypeError, ValueError):
        code = 0
    return f"turn-token-refused-{code}" if 400 <= code < 500 else "turn-token-error"


def _remove_agent_token(turn_id: str) -> None:
    """The turn's login file goes with the turn (canopy-web revokes the token too)."""
    if not _CHAT_ID.match(turn_id or ""):
        return
    try:
        (AGENT_TOKEN_ROOT / "turn" / f"{turn_id}.token").unlink(missing_ok=True)
    except OSError:
        pass


def _remove_scoped_token(turn_id: str) -> None:
    """The turn's canopy token ends with the turn: nothing it acted with stays on
    the box after it (the week-long prune above only catches a crashed runner)."""
    if not _CHAT_ID.match(turn_id or ""):
        return
    try:
        (SCOPED_TOKEN_ROOT / "turn" / f"{turn_id}.token").unlink(missing_ok=True)
    except OSError as exc:
        _log(f"warn: could not remove turn {turn_id[:8]}'s canopy token: {exc}")


#: The canopy plugin's MCP servers, as Claude Code names them in its needs-auth cache: canopy-web
#: itself and the project gateway (`/api/mcp/projects/`), which authenticates the same way, so a
#: session with no credential marks BOTH "needs auth" for every session that shares the file.
_CANOPY_MCP_SERVERS = ("plugin:canopy:canopy-web", "plugin:canopy:projects")


def _clear_canopy_needs_auth() -> None:
    """Forget a remembered "canopy-web (or projects) needs auth" before a turn starts.

    Claude Code remembers a server that answered 401 in
    `<config>/mcp-needs-auth-cache.json` and, for ~15 minutes, skips connecting
    to it in EVERY session that shares the file — and on a box every login's
    copy is a symlink to the one in `~/.claude`. So a single session that had no
    canopy credential would mark canopy-web "needs auth" for every turn after it,
    agent turns holding a valid PAT included. Each turn brings its own
    credential, so each turn gets a fresh connect. Best effort: a cache we cannot
    rewrite costs one turn its canopy tools, never the turn."""
    path = _login_dir() / "mcp-needs-auth-cache.json"
    try:
        data = json.loads(path.read_text())
    except (OSError, ValueError):
        return
    if not isinstance(data, dict) or not any(name in data for name in _CANOPY_MCP_SERVERS):
        return
    for name in _CANOPY_MCP_SERVERS:
        data.pop(name, None)
    try:
        tmp = path.resolve().with_name(f".{path.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(data))
        os.replace(tmp, path.resolve())
    except OSError as exc:
        _log(f"warn: could not clear canopy-web and projects from the MCP needs-auth cache: {exc}")


def _write_private_text(path: pathlib.Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)


def _requested_by_from(turn: dict) -> str:
    who = ((turn.get("caller_context") or {}).get("who") or {})
    person = who.get("user") or who.get("contact") or {}
    name, email = person.get("name") or "", person.get("email") or ""
    if email and name and name != email:
        return f"{name} <{email}>"
    return email or name


def _github_turn_env(runner_id: str, turn: dict) -> dict:
    """This turn's GitHub identity, from canopy-web — or none.

    canopy-web decides WHOSE (the turn's agent owner, for that agent, or a
    project turn's configured fallback — this box doesn't know which); this
    only names the turn. A refusal (no delegation, expired, no fallback
    configured) is logged, emitted on the turn so its viewer can see why a
    push will fail, and the turn still runs: most turns never touch GitHub,
    and failing them all would be worse."""
    requested_by = _requested_by_from(turn)
    if not _turn_agent_slug(turn) and not turn.get("project"):
        return {"CANOPY_REQUESTED_BY": requested_by}
    if _turn_says_stored(turn):
        # A stored agent has no repo: canopy-web refuses it an identity (409), and the
        # turn needs none — it changes itself through definition drafts, not pushes.
        _is_stored_agent(_turn_agent_slug(turn), turn)
        return {"CANOPY_REQUESTED_BY": requested_by}
    turn_id = str(turn["id"])
    status, body = _api("POST", f"/runners/{runner_id}/turns/{turn_id}/github-token")
    token = str((body or {}).get("token") or "") if status == 200 else ""
    if status == 200 and body and not token and body.get("delegated"):
        # A token a person delegated to the agent: canopy-web hands out no copy, only
        # which vault entry holds it. This box opens it from its own resolve.
        token = _delegated_value(str(body.get("agent") or ""), str(body["delegated"]))
        if token:
            _probe_delegated_github_soon(str(body.get("agent") or ""), str(body["delegated"]), token,
                                         str(body.get("repo") or ""))
    if status == 200 and body and token:
        _log(f"turn {turn_id[:8]}: GitHub as @{body.get('github_login') or '?'}")
        env = github_env(token, git_name=body.get("git_name") or "",
                         git_email=body.get("git_email") or "",
                         requested_by=body.get("requested_by") or requested_by)
        # Which repo the identity is for (`owner/name`, not a secret): an agent this box
        # has no clone of yet is cloned with THIS turn's token (`_ensure_agent_clone`) —
        # canopy-web never hands the agent's GitHub token to a read outside a turn.
        if body.get("repo"):
            env[AGENT_REPO_ENV] = str(body["repo"])
        return env
    _log(f"turn {turn_id[:8]}: no GitHub identity (HTTP {status}) — pushes and pull requests "
         f"will fail; the agent's owner lends one at the agent's Settings → External accounts → GitHub")
    return {"CANOPY_REQUESTED_BY": requested_by}


def _delegated_value(slug: str, name: str) -> str:
    """The plaintext of credential `name` a person delegated to `slug`, opened by the
    canopy CLI from this box's own resolve; "" when this box cannot open it (not sealed to
    it yet — a machine that holds it re-seals it — or a CLI too old to say)."""
    if not slug or not name:
        return ""
    if name not in _AGENT_DELEGATED.get(slug, {}):
        _turn_values(slug)
    value = _AGENT_DELEGATED.get(slug, {}).get(name, "")
    if not value:
        _log(f"{slug}: cannot open the delegated credential {name} on this box — it is sealed to the "
             "machines that run the agent; one that holds it re-seals it for this one "
             "(`canopy vault zk keep`)")
    return value


#: When each delegated GitHub token was last probed from this box: {(slug, name): epoch}.
_DELEGATED_PROBED: dict = {}
#: How often a box re-probes a delegated GitHub token it uses.
DELEGATED_PROBE_SECONDS = 6 * 3600


def _github_probe(token: str, method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
    """One GitHub API call with `token`: `(status, headers)`. Never raises."""
    req = urllib.request.Request(f"https://api.github.com{path}", method=method,
                                 data=json.dumps(body).encode() if body is not None else None)
    req.add_header("Authorization", f"Bearer {token}")
    req.add_header("Accept", "application/vnd.github+json")
    req.add_header("X-GitHub-Api-Version", "2022-11-28")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, dict(resp.headers)
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers or {})
    except Exception:  # noqa: BLE001 - unreachable GitHub is "could not check", not "broken"
        return 0, {}


def probe_github_token(token: str, repo: str) -> dict:
    """What canopy-web's own check found, made here (canopy-web cannot open the token):
    `{checks, error, provider_expires_at}`. The two probes create nothing — a pull request
    from, and a ref at, things that cannot exist (canopy-web `delegations._PROBE_HEAD`)."""
    status, headers = _github_probe(token, "GET", "/user")
    if status == 0:
        return {}
    if status == 401:
        return {"error": "GitHub rejected this token (401) — it is wrong, expired or revoked"}
    raw = str({k.lower(): v for k, v in headers.items()}.get("github-authentication-token-expiration") or "")
    expires = None
    if raw:
        try:
            expires = datetime.datetime.strptime(raw.replace(" UTC", ""), "%Y-%m-%d %H:%M:%S").replace(
                tzinfo=datetime.UTC).isoformat()
        except ValueError:
            expires = None
    checks = []
    if repo:
        head = "canopy-permission-probe/does-not-exist"
        pr, _ = _github_probe(token, "POST", f"/repos/{repo}/pulls",
                              {"title": "canopy permission probe", "head": head, "base": "main"})
        push, _ = _github_probe(token, "POST", f"/repos/{repo}/git/refs",
                                {"ref": f"refs/heads/{head}", "sha": "0" * 39 + "1"})
        if pr != 422:
            checks.append({"repo": repo, "ok": False, "detail": (
                "the token reaches this repo but lacks Pull requests: Read and write" if pr == 403 else
                "the token cannot see this repo" if pr == 404 else f"GitHub answered {pr}")})
        elif push != 422:
            checks.append({"repo": repo, "ok": False, "detail": "the token cannot push here — it needs "
                                                                "Contents: Read and write"})
        else:
            checks.append({"repo": repo, "ok": True, "detail": "can push and open pull requests"})
    return {"checks": checks, "provider_expires_at": expires}


def _probe_delegated_github_soon(slug: str, name: str, token: str, repo: str) -> None:
    """Probe a delegated GitHub token this box opened — at most every
    DELEGATED_PROBE_SECONDS per token, off the turn's thread — and tell canopy-web what it
    found, which is how its person learns it no longer works."""
    key = (slug, name)
    now = time.time()
    if now - _DELEGATED_PROBED.get(key, 0) < DELEGATED_PROBE_SECONDS:
        return
    _DELEGATED_PROBED[key] = now

    def run() -> None:
        found = probe_github_token(token, repo)
        if not found:
            return
        status, _ = _api("POST", f"/runners/{_RUNNER_ID}/delegated-checks",
                         {"agent": slug, "name": name, **found})
        if status != 200:
            _log(f"warn: could not report {slug}'s {name} probe (HTTP {status})")

    if _RUNNER_ID:
        threading.Thread(target=run, name=f"probe-{slug}", daemon=True).start()


# Where a turn's chat attachments land: outside every checkout, so a screenshot
# never shows up as an untracked file in the agent's repo.
ATTACHMENT_DIR = pathlib.Path(WORK_DIR) / "attachments"


def _attachment_name(name: str) -> str:
    """A filename safe to join onto a local path — never trust one handed over
    the wire. Mirrors canopy_runner.execute._safe_name (this file is stdlib-only
    and imports nothing from canopy_runner)."""
    name = (name or "").replace("\\", "/").rsplit("/", 1)[-1]
    cleaned = "".join(c if (c.isalnum() or c in "._-") else "-" for c in name).strip(".-")
    return cleaned[:120] or "attachment"


#: Where a PRIVATE conversation's files land for one turn: inside the turn's own working
#: directory, under `.canopy-attachments/<turn id>/`, readable by that turn alone
#: (`sensitive_data_settings(attachment_dir=…)`, the profile's `attachment_dirs`) and deleted
#: when it ends with the rest of its per-turn state (`_sensitive_data_forget_turn`).
SENSITIVE_ATTACHMENT_DIRNAME = ".canopy-attachments"


def _sensitive_attachment_dir(cwd: pathlib.Path, turn_id: str) -> pathlib.Path:
    return pathlib.Path(cwd) / SENSITIVE_ATTACHMENT_DIRNAME / str(turn_id)


_DISPOSITION_NAME = re.compile(r'filename="([^"]*)"')


def _download_attachment(runner_id: str, turn_id: str, aid: str) -> tuple[bytes, str]:
    """One attachment's bytes, and the name canopy-web gave it (Content-Disposition),
    fetched through the turn this box holds."""
    url = (f"{BASE_URL}/api/harness/runners/{runner_id}/turns/{turn_id}"
           f"/attachments/{aid}/content")
    req = urllib.request.Request(url, method="GET")
    req.add_header("Authorization", f"Bearer {_bearer()}")
    req.add_header("X-Canopy-Client", "canopy-cloud-runner")
    req.add_header("User-Agent", f"canopy-cloud-runner host={socket.gethostname()}")
    with urllib.request.urlopen(req, timeout=60) as resp:
        body = resp.read()
        m = _DISPOSITION_NAME.search(resp.headers.get("Content-Disposition") or "")
    return body, (m.group(1) if m else "")


def _fetch_sensitive_attachments(runner_id: str, turn: dict,
                                 dest: pathlib.Path) -> tuple[list[pathlib.Path], list[str]]:
    """A private conversation's files for this turn (`origin_ref.attachments`, ids
    only), into `dest` — the turn's own directory, owner-only. canopy-web serves each
    ONCE, to the box holding the turn, and deletes it as it does; the name comes with
    the bytes and is never logged (a failure is logged by id). Returns (paths that
    arrived, placeholders for those that did not)."""
    refs = (turn.get("origin_ref") or {}).get("attachments") or []
    turn_id = str(turn.get("id", ""))
    paths: list[pathlib.Path] = []
    missing: list[str] = []
    for n, ref in enumerate(refs, start=1):
        aid = ref.get("id")
        if not aid:
            continue
        try:
            body, served_name = _download_attachment(runner_id, turn_id, str(aid))
            dest.mkdir(parents=True, exist_ok=True, mode=0o700)
            os.chmod(dest, 0o700)
            path = dest / f"{n}-{_attachment_name(served_name)}"
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as fh:
                fh.write(body)
        except Exception as exc:  # noqa: BLE001 — one file must never crash the turn's worker
            _log(f"turn {turn_id[:8]}: attachment {aid} could not be fetched "
                 f"({type(exc).__name__}); continuing without it")
            missing.append(f"attachment {n}")
            continue
        paths.append(path)
    return paths, missing


def _fetch_attachments(runner_id: str, turn: dict) -> tuple[list[pathlib.Path], list[str]]:
    """Download the files a person sent with this turn: (paths that arrived,
    names that did not). The same contract as canopy_runner.execute.
    fetch_attachments — this box used to ignore attachments altogether, so a
    screenshot sent to a cloud-served chat simply never reached the agent.

    Fetched through the turn (`/runners/{rid}/turns/{tid}/attachments/…`):
    canopy-web serves them because this box holds the turn, not because its
    owner can read the chat. Best-effort per file; a failure is named, never
    silent."""
    refs = (turn.get("origin_ref") or {}).get("attachments") or []
    turn_id = str(turn.get("id", ""))
    paths: list[pathlib.Path] = []
    missing: list[str] = []
    for n, ref in enumerate(refs, start=1):
        aid = ref.get("id")
        if not aid:
            continue
        # Numbered by position, as canopy_runner.execute.fetch_attachments: two
        # pasted screenshots are both "image.png" and overwrote each other.
        name = f"{n}-{_attachment_name(ref.get('filename', ''))}"
        dest = ATTACHMENT_DIR / turn_id / name
        url = (f"{BASE_URL}/api/harness/runners/{runner_id}/turns/{turn_id}"
               f"/attachments/{aid}/content")
        try:
            req = urllib.request.Request(url, method="GET")
            req.add_header("Authorization", f"Bearer {_bearer()}")
            req.add_header("X-Canopy-Client", "canopy-cloud-runner")
            req.add_header("User-Agent", f"canopy-cloud-runner host={socket.gethostname()}")
            with urllib.request.urlopen(req, timeout=60) as resp:
                body = resp.read()
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(body)
        except Exception as exc:  # noqa: BLE001 — one file must never crash the turn's worker
            _log(f"turn {turn_id[:8]}: attachment {aid} could not be fetched ({exc}); continuing without it")
            missing.append(name)
            continue
        paths.append(dest)
    return paths, missing


_ATTACHMENT_PLACEHOLDER = re.compile(r"\[(?:Image|File) #(\d+)\]")


def _attachment_lines(prompt: str, paths: list[pathlib.Path]) -> tuple[str, bool]:
    """Mirrors canopy_runner.execute.attachment_lines: each path led by the
    composer's "[Image #N]" when the message has one; the message is untouched."""
    placed = {m.group(1): m.group(0) for m in _ATTACHMENT_PLACEHOLDER.finditer(prompt or "")}
    lines, any_placed = [], False
    for p in paths:
        token = placed.get(p.name.split("-", 1)[0])
        any_placed = any_placed or bool(token)
        lines.append(f"- {token} {p}" if token else f"- {p}")
    return "\n".join(lines), any_placed


#: Why a confined turn's files were not handed over, for the agent to pass on. A
#: turn that withholds files must not say they "could not be downloaded": that
#: reads as a glitch worth retrying, so people re-sent the same CSVs over and over.
WITHHELD_IN_THIS_CHAT = ("this kind of chat runs with restricted file access, so the files "
                         "were not opened for you")
WITHHELD_BY_THIS_BOX = ("the machine serving this chat cannot yet open files in a private "
                        "conversation")


def _with_attachments(prompt: str, paths: list[pathlib.Path], missing: list[str],
                      withheld: list[str] = (), why: str = WITHHELD_IN_THIS_CHAT) -> str:
    """Name the files for the agent to READ, the ones that never arrived, and the
    ones deliberately not handed over (`withheld`, with `why`). Same wording as
    canopy_runner.execute.prompt_with_attachments for the first two, so an agent
    behaves the same whichever box serves it."""
    out = prompt
    if paths:
        lines, placed = _attachment_lines(prompt, paths)
        noun = "file" if len(paths) == 1 else "files"
        out = (f"{out}\n\nThe user attached the following {noun}. "
               f"Read {'it' if len(paths) == 1 else 'them'} with the Read tool before replying:\n{lines}")
        if placed:
            out += "\n([Image #N] in the message marks where the user placed that file.)"
    if missing:
        names = ", ".join(missing[:10]) + (f" and {len(missing) - 10} more" if len(missing) > 10 else "")
        out = (f"{out}\n\n{len(missing)} attached file{'' if len(missing) == 1 else 's'} could not be "
               f"downloaded and {'is' if len(missing) == 1 else 'are'} not available to you: {names}. "
               "Tell the user, rather than answering as if you had seen "
               f"{'it' if len(missing) == 1 else 'them'}.")
    if withheld:
        one = len(withheld) == 1
        names = ", ".join(withheld[:10]) + (f" and {len(withheld) - 10} more" if len(withheld) > 10 else "")
        out = (f"{out}\n\n{len(withheld)} attached file{'' if one else 's'} "
               f"{'was' if one else 'were'} not given to you: {names}. Nothing failed and "
               f"sending {'it' if one else 'them'} again will not help: {why}. Tell the user "
               "that, and ask them to paste what you need as text (a CSV's rows can be "
               "pasted straight into the message), rather than answering as if you had seen "
               f"{'it' if one else 'them'}.")
    return out


def _chat_session_id(turn: dict) -> str:
    """The canopy Session id (origin_ref.chat_session_id) for a SESSION-targeted
    turn, or "" for an agent/project turn. This is the one identity that is
    INVARIANT for the life of a conversation — unlike `thread_key` (see
    `_session_thread_key`), which can take other forms (e.g. "emdash:<task>" for
    a runner-discovered binding) — so it is what `_turn_cwd` keys a session's
    on-disk workdir on, not the turn id and not the thread key."""
    return (turn.get("origin_ref") or {}).get("chat_session_id") or ""


def _turn_agent_slug(turn: dict) -> str:
    """The agent this turn runs AS, or "" — the single place that decision is made.

    A chat WITH an agent is that agent, the same as any other turn for it. This
    used to return "" for a chat, on the theory that a live chat is bridged
    rather than run from a checkout — which made a cloud chat with hal a bare
    Claude in a scratch directory: no hal persona, none of hal's own hooks
    (its gating rails live in the repo's .claude/settings.json), and none of its
    credentials. On a laptop the same chat runs in an emdash worktree of the
    agent's repo; `_turn_cwd` now gives the cloud the same thing. Shared by
    `_turn_cwd` (which clone to run in) and `_agent_env` (whose credentials to
    load) so the two can never disagree about who the turn is.
    """
    return turn.get("agent_slug") or ""


def _safe_session_dirname(session_id: str) -> str:
    """A filesystem-safe basename for a session workdir. `session_id` is normally
    a canopy Session UUID (server-controlled at creation, but a turn payload is
    still data off the wire) — this never trusts it enough to join onto a path
    unsanitized, mirroring runner/canopy_runner/canopy_runner/execute.py's
    `_safe_name` for the same reason."""
    cleaned = "".join(c if (c.isalnum() or c in "._-") else "-" for c in session_id).strip(".-")
    return cleaned[:80] or "unknown-session"


def _git_quiet(*args: str, timeout: float = 60, env: dict | None = None) -> bool:
    try:
        return subprocess.run(["git", *args], capture_output=True, timeout=timeout,
                              env=env).returncode == 0
    except Exception:  # noqa: BLE001
        return False


#: How long a clone may go without a successful fetch before the box says so (the
#: `clones` health check). A session's worktree is cut from the clone's origin/main,
#: so a clone that cannot fetch hands every new conversation the agent's OLD skills
#: and rails (Trellis, 2026-11: PRs merged to main never reached its confined chats).
CLONE_STALE_SECONDS = int(os.environ.get("CLONE_STALE_SECONDS", "1800"))
_CLONE_FETCH: dict[str, dict] = {}   # clone path -> {ok_at, failed_at, error}
_CLONE_FETCH_LOCK = threading.Lock()


_URL_CREDENTIALS = re.compile(r"(?<=://)[^/@\s]+@")
_TOKEN_SHAPES = re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{16,})\b")


def _redact_credentials(text: str, env: dict | None) -> str:
    """`text` with any GitHub token it carries blanked: the exact value in `env`, a GitHub
    token's shape, and the userinfo of a URL (`https://x-access-token:T@github.com/…`)."""
    for key in ("GH_TOKEN", "GITHUB_TOKEN"):
        value = str((env or {}).get(key) or "")
        if len(value) >= 4:
            text = text.replace(value, "***")
    return _TOKEN_SHAPES.sub("***", _URL_CREDENTIALS.sub("***@", text))


def _fetch_clone(clone: pathlib.Path, env: dict | None = None, *, pull: bool = False) -> bool:
    """Bring `clone` up to its origin — `fetch`, or `pull --ff-only` for an agent's own
    checkout — and RECORD how it went. A failed fetch (a private
    repo fetched without a token fails, and a confined turn has none) is logged and turns the `clones` health
    check amber once the clone is older than CLONE_STALE_SECONDS."""
    key = str(clone)
    if _is_stored_clone(clone):
        # A stored agent's clone (canopy's origin): git is never run against it, since it
        # holds no credential for canopy. Its "pull" is `canopy agent sync`
        # (`_sync_stored_clone`, which may raise StoredAgentError); its "fetch" is a
        # no-op — the sync already moved origin/main.
        return _sync_stored_clone(clone.name, clone) if pull else True
    cmd = ["git", "-C", key, *(["pull", "--ff-only", "--quiet"] if pull else ["fetch", "--quiet", "origin"])]
    error = ""
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, timeout=60, env=env)
        if r.returncode != 0:
            error = " ".join((r.stderr or r.stdout or f"exit {r.returncode}").split())[-300:]
    except Exception as exc:  # noqa: BLE001
        error = str(exc)[:300]
    # The error is logged and reported in the `clones` health payload: whatever git
    # echoed, a token the fetch ran with (or one inside a remote URL) never goes out.
    error = _redact_credentials(error, env)
    now = time.time()
    with _CLONE_FETCH_LOCK:
        rec = _CLONE_FETCH.setdefault(key, {"ok_at": 0.0, "failed_at": 0.0, "error": ""})
        if error:
            rec.update(failed_at=now, error=error)
        else:
            rec.update(ok_at=now, error="")
    if error:
        _log(f"warn: could not update {clone} from its origin ({error}); new sessions on it run "
             "the last commit this box fetched")
    return not error


def _clone_age(clone: pathlib.Path, now: float) -> float:
    """Seconds since `clone` last took anything from its origin: our own record, else the
    mtime of .git/FETCH_HEAD (what a fetch or pull from an earlier process left)."""
    with _CLONE_FETCH_LOCK:
        ok_at = float(_CLONE_FETCH.get(str(clone), {}).get("ok_at") or 0.0)
    if not ok_at:
        for head in (clone / ".git" / "FETCH_HEAD", clone / "FETCH_HEAD"):
            try:
                ok_at = max(ok_at, head.stat().st_mtime)
            except OSError:
                pass
    return now - ok_at if ok_at else float("inf")


def _clone_refresh_blocker(slug: str) -> str:
    """Why the runner's own fetch of `slug`'s clone ran WITHOUT the agent owner's GitHub
    delegation, for the `clones` check — "" when nothing here kept it from using one."""
    if _is_stored_agent(slug):
        return ""
    if SENSITIVE_DATA_MODE:
        return "this is a sensitive-data box: it never borrows a GitHub token, so a private repo cannot be fetched here"
    err = _TURN_ENV_ERRORS.get(slug)
    if err:
        return f"this box could not read {slug}'s credentials, where the GitHub delegation is ({err[:160]})"
    if not _AGENT_DELEGATED.get(slug, {}).get("github-token"):
        return f"this box's resolve lists no GitHub delegation for {slug} (not lent, not sealed to this machine, or withdrawn)"
    return ""


def _clones_check(now: float | None = None) -> None:
    """The `clones` health check: amber when a clone whose fetch is FAILING is older than
    CLONE_STALE_SECONDS. Silent (ok) otherwise — a clone nobody has tried to update lately
    is just idle."""
    now = time.time() if now is None else now
    with _CLONE_FETCH_LOCK:
        failing = {k: dict(v) for k, v in _CLONE_FETCH.items() if v.get("error")}
    stale, blocked, stored = [], [], []
    for key, rec in sorted(failing.items()):
        age = _clone_age(pathlib.Path(key), now)
        if age > CLONE_STALE_SECONDS:
            how = "never fetched" if age == float("inf") else f"last fetched {int(age // 60)} min ago"
            if _is_stored_clone(pathlib.Path(key)):
                stored.append(f"{pathlib.Path(key).name} ({how.replace('fetched', 'synced')}): {rec['error']}")
                continue
            stale.append(f"{pathlib.Path(key).name} ({how}): {rec['error']}")
            blocked.append(pathlib.Path(key).name)
    if stored and not stale:
        _set_check("clones", "warn", "new sessions run a STALE revision of a stored agent — "
                   + "; ".join(stored) + ". `canopy agent sync --runner` brings its clone to the live "
                   "revision; its error is above and in this runner's log.")
    elif stale:
        why = [f"{name}: {r}" for name in blocked if (r := _clone_refresh_blocker(name))]
        _set_check("clones", "warn", "new sessions run STALE skills and rails — " + "; ".join(stale) +
                   ". A private repo needs the agent's GitHub token, which its owner lends at the "
                   "agent's Settings → External accounts → GitHub" +
                   (" — " + "; ".join(why) if why else "; one is lent and this box holds it, so the fetch itself failed") + "."
                   + (" Stored agents behind too: " + "; ".join(stored) + "." if stored else ""))
    else:
        _set_check("clones", "ok", "")


def _clone_refresh_env(slug: str, env: dict | None) -> dict | None:
    """The environment for the RUNNER'S OWN `git fetch` of `slug`'s clone — never a turn's.

    A full turn already carries its GitHub identity in `env`. A caller's (confined) turn
    carries none, by design, so its fetch of a private repo failed and its session was
    cut from whatever a full turn last fetched. The runner may use the delegation the
    agent's owner lent THE AGENT (the box opens it from its own resolve; `_delegated_value`)
    to keep the agent's own checkout current: it goes into this one git subprocess,
    read-only in effect, and is never part of the turn's environment (the confined env is an
    allowlist built before and apart from this). Not on a sensitive-data box, which holds
    nothing it need not."""
    if (env or {}).get("GH_TOKEN") or SENSITIVE_DATA_MODE or not slug or _is_stored_agent(slug):
        return env
    # In force NOW, not as last cached: the server's per-turn gate (`…/github-token`, a 409
    # once the delegation is withdrawn or its person stops being an admin) is not asked
    # here, so this box's own resolve (at most `_AGENT_ENV_TTL_SECONDS` old; a failed one
    # counts as no answer) is the only proof the delegation still serves.
    if _turn_values(slug, outside_turn=True) is None or _TURN_ENV_ERRORS.get(slug):
        return env
    token = _AGENT_DELEGATED.get(slug, {}).get("github-token", "")
    if not token:
        return env
    return {**(env if env is not None else _child_safe_env()), **github_env(token)}


def _ensure_session_worktree(clone: pathlib.Path, path: pathlib.Path,
                             env: dict | None = None) -> None:
    """Give an agent chat session its OWN worktree of the agent's repo, at the
    session's stable path — the cloud equivalent of the emdash worktree a laptop
    chat runs in. The path never changes (`--resume` resolves a Claude session
    by cwd), so this only decides what is IN it:

    * absent → a new detached worktree at origin/main (HEAD if a fetch fails);
    * a worktree with no local changes → moved to origin/main, so a week-old
      conversation still runs the agent's current skills and rails;
    * a worktree with local changes → left alone: the agent is mid-work there;
    * a worktree on a BRANCH → left alone too: a clean tree there can still hold
      unpushed commits, and detaching it would pull the agent off its own work;
    * a plain directory → left alone: a session from before this existed, whose
      `--resume` target lives under exactly this path.

    Best-effort throughout; a failure leaves a plain directory, which is what
    every session got before."""
    if path.exists():
        _mark_used(path)
        if not (path / ".git").exists():
            return
        try:
            dirty = subprocess.run(["git", "-C", str(path), "status", "--porcelain"],
                                   capture_output=True, text=True, timeout=30).stdout.strip()
        except Exception:  # noqa: BLE001
            return
        if dirty or _git_quiet("-C", str(path), "symbolic-ref", "-q", "HEAD"):
            return
        _fetch_clone(clone, env)
        _git_quiet("-C", str(path), "checkout", "--quiet", "--detach", "origin/main")
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    _fetch_clone(clone, env)
    for ref in ("origin/main", "HEAD"):
        if _git_quiet("-C", str(clone), "worktree", "add", "--quiet", "--detach", str(path), ref):
            _log(f"session worktree: {path} from {clone.name} {ref}")
            return
    _log(f"warn: could not create a worktree of {clone} at {path}; using a plain directory")
    path.mkdir(parents=True, exist_ok=True)


# ── per-turn worktrees of any repo ───────────────────────────────────────────
# Turns sharing /opt/canopy-web would see a stranded commit, a shared
# stash, branches moving under each other. So a turn gets its own checkout of
# a repo that is not its agent's, rather than finding the box's shared clone with
# `find /`. Every such checkout is a worktree of ONE shared clone per repo,
# keyed by the conversation (or the turn), like the emdash worktree a laptop gives.

#: Where a repo name is fetched from. `{repo}` is the bare name (canopy-web).
REPO_URL_TEMPLATE = os.environ.get("REPO_URL_TEMPLATE",
                                   "https://github.com/dimagi-internal/{repo}.git")
_REPO_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")  # fullmatch: `$` would pass "repo\n"


def _repos_root() -> pathlib.Path:
    return pathlib.Path(WORK_DIR) / "repos"


def _repo_clone(repo: str, env: dict | None = None) -> pathlib.Path:
    """The shared bare clone every worktree of `repo` hangs off, created on first
    use and fetched on every call. Locked with flock, not a thread lock: the
    `canopy-repo-worktree` helper runs in a turn's own process."""
    if not _REPO_NAME.fullmatch(repo) or repo.endswith(".git") or ".." in repo:
        raise ValueError(f"not a repo name: {repo!r}")
    clones = _repos_root() / ".clones"
    clones.mkdir(parents=True, exist_ok=True)
    clone = clones / f"{repo}.git"
    with open(clones / f"{repo}.lock", "w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if not clone.exists():
            url = REPO_URL_TEMPLATE.format(repo=repo)
            if not _git_quiet("clone", "--quiet", "--bare", url, str(clone), timeout=600, env=env):
                shutil.rmtree(clone, ignore_errors=True)
                raise RuntimeError(f"could not clone {url}")
            # A bare clone maps branches onto refs/heads; worktrees want origin/main.
            _git_quiet("-C", str(clone), "config", "remote.origin.fetch",
                       "+refs/heads/*:refs/remotes/origin/*")
        _git_quiet("-C", str(clone), "fetch", "--quiet", "--prune", "origin", env=env)
    return clone


def repo_worktree(repo: str, key: str, env: dict | None = None) -> pathlib.Path:
    """`repo`'s worktree for one conversation or turn: WORK_DIR/repos/<repo>/<key>.
    Same refresh rules as a session's worktree (see `_ensure_session_worktree`):
    created at origin/main, brought forward only when clean and detached."""
    path = _repos_root() / repo / _safe_session_dirname(key)
    _ensure_session_worktree(_repo_clone(repo, env=env), path, env=env)
    return path


def _repo_worktree_key(turn: dict, turn_id: str) -> str:
    """A conversation keeps one checkout across its turns; anything else gets its own."""
    return _chat_session_id(turn) or turn_id[:8]


def _repo_worktree_env(turn: dict, turn_id: str) -> dict:
    """What `canopy-repo-worktree` reads to know whose checkout to hand out."""
    return {"CANOPY_REPO_WORKTREE_KEY": _repo_worktree_key(turn, turn_id)}


# ── plain jobs: read a job's definition, export its repo (Part 3, Tasks 2-3) ──
# A job is a command named in a repo's own `.canopy/jobs.yaml`. canopy-web says only the
# job's name and the repo's name; everything below happens on this box. It reads a job's
# definition, fetches the repo's `main`, says whether the box can run a job at all, and
# runs one (`_run_job`). This process can't become another user (the runner's unit has
# NoNewPrivileges): the root broker, `job_broker.py`, unpacks and starts it as `canopy-job`
# in a sandboxed unit. The rest of the box's half is `setup_jobs`; `job_self_check.sh`
# proves all of it on a real box.

#: Whether this box says it can run plain jobs. An old box must never report a capability
#: before it can honour it, or canopy-web would hand it a job and it would run an empty
#: prompt through a model.
JOBS_ENABLED = True
#: The Unix user a job runs as, and where its folders live (owned by that user, 0700).
JOB_USER = "canopy-job"
JOBS_ROOT = pathlib.Path("/var/lib/canopy-jobs")
JOBS_YAML_MAX_BYTES = 64 * 1024
#: A repo export bigger than this is refused (the archive is held in memory once).
JOB_EXPORT_MAX_BYTES = 256 * 1024 * 1024
JOB_TIMEOUT_DEFAULT, JOB_TIMEOUT_MAX = 15, 120
JOB_SECONDS_PER_MINUTE = 60
#: "A job is running on this box". A flock, because a box of several runners runs one
#: process per runner and they share one `canopy-job`: without it one runner's end-of-job
#: kill would take another's job. Root's and world-readable (`setup_jobs`); the kernel
#: drops it however the holder dies.
JOB_LOCK_FILE = TURN_ENV_BASE / "job.lock"
#: Between processes the flock decides; this keeps two threads of one daemon apart too.
_JOB_LOCK = threading.Lock()
JOB_BUSY_NOTE = "Another job is running on this machine."
JOB_RESTARTED_NOTE = "This machine restarted during the job."
#: The ONE seam between this code and the box's root: the job broker's socket.
JOB_BROKER_SOCKET = os.environ.get("CANOPY_JOB_BROKER_SOCKET", "/run/canopy-jobs/sock")
#: The broker starts with --no-block at boot, so a runner can get there just before its socket.
JOB_BROKER_START_WAIT = (2, 4)
#: On top of the unit's own RuntimeMaxSec: what stops a job if that somehow didn't.
JOB_DEADLINE_SLACK_SECONDS = 60
JOB_POLL_SECONDS = 0.5
JOB_BATCH_SECONDS = 5.0
JOB_TOKEN_TICK_SECONDS = 60.0
#: How often an app job's access is fetched again: its AWS keys last an hour at most.
APP_JOB_REFRESH_SECONDS = 15 * 60.0
JOB_OUTPUT_CAP_BYTES = 1024 * 1024
#: One POST's worth of a job's output, well under the events route's request limit.
JOB_EVENT_CHUNK = 128 * 1024
JOB_NOTE_LINES = 20
JOB_NOTE_CHARS = 1500
#: The job is stopped when the disk it writes to has less than this free. Nothing else
#: bounds what it writes, and a full disk would take every runner on the box with it.
JOB_MIN_FREE_BYTES = 2 * 1024 * 1024 * 1024
_JOB_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")   # all three by fullmatch: `$` would pass "x\n"
#: A turn's id is a uuid as canopy-web writes it; it becomes a folder name.
_JOB_TURN_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


class JobRefused(Exception):
    """A job that cannot run, with the plain sentence a person reads on the failed turn."""


class JobWedged(JobRefused):
    """The broker couldn't confirm a job's processes are gone: this box runs no more jobs."""


class JobSpec(typing.NamedTuple):
    run: list
    timeout_minutes: int


#: `job_repo` of a job whose files are a stored agent's draft: canopy-web's, not GitHub's
#: (canopy-web `apps/agent_definitions/checks.py`). Its tests run before it goes live, so its
#: code is nobody's word yet: it gets no token at all.
DEFINITION_JOB_PREFIX = "canopy:"
#: The job a definition names as its check, and what runs when it names none.
DEFINITION_CHECK_JOB = "check"
DEFINITION_CHECK_MINUTES = 15


def _is_definition_check(turn: dict) -> bool:
    return str(turn.get("job_repo") or "").startswith(DEFINITION_JOB_PREFIX)


def _job_spec(text: str, name: str) -> JobSpec:
    """The job `name` from the text of `.canopy/jobs.yaml`, or `JobRefused`.

    Shape: `version: 1` and `jobs: {name: {run: [argv...], timeout_minutes: n}}`, nothing
    else. `run` is an argv list, never a string: there is no shell. The file is size-capped
    before it is parsed; `safe_load` builds an alias as a shared reference, so what a
    capped file can expand to is bounded too."""
    import yaml  # lazy: apt python3-yaml (runner.cfn.yaml); ships with Ubuntu cloud images

    where = ".canopy/jobs.yaml"
    if not _JOB_NAME.fullmatch(name or ""):
        raise JobRefused(f"The job name {name!r} isn't a valid job name.")
    if len(text.encode("utf-8", "replace")) > JOBS_YAML_MAX_BYTES:
        raise JobRefused(f"{where} is bigger than {JOBS_YAML_MAX_BYTES // 1024} KB, so it wasn't read.")
    try:
        doc = yaml.safe_load(text)
    except (yaml.YAMLError, RecursionError, ValueError):
        raise JobRefused(f"{where} isn't valid YAML.") from None
    if not isinstance(doc, dict):
        raise JobRefused(f"{where} isn't a jobs file: it should hold `version: 1` and a `jobs:` list.")
    if set(doc) - {"version", "jobs"}:
        extra = sorted(str(k) for k in set(doc) - {"version", "jobs"})
        raise JobRefused(f"{where} has a key the box doesn't know: {', '.join(extra)}.")
    if type(doc.get("version")) is not int or doc["version"] != 1:
        raise JobRefused(f"{where} must say `version: 1`.")
    jobs = doc.get("jobs")
    if not isinstance(jobs, dict):
        raise JobRefused(f"{where} must have a `jobs:` section naming each job.")
    if name not in jobs:
        have = ", ".join(sorted(str(k) for k in jobs)[:20]) or "none"
        raise JobRefused(f"{where} has no job named {name!r} (it has: {have}).")
    entry = jobs[name]
    if not isinstance(entry, dict):
        raise JobRefused(f"The job {name!r} in {where} must have a `run:` list.")
    if set(entry) - {"run", "timeout_minutes"}:
        extra = sorted(str(k) for k in set(entry) - {"run", "timeout_minutes"})
        raise JobRefused(f"The job {name!r} has a key the box doesn't know: {', '.join(extra)}.")
    run = entry.get("run")
    if isinstance(run, str):
        raise JobRefused(f"The job {name!r}: `run` must be a list of words, not one string "
                         "(there is no shell, so it can't be a command line).")
    if (not isinstance(run, list) or not run
            or not all(isinstance(a, str) and a and "\0" not in a for a in run)):
        raise JobRefused(f"The job {name!r}: `run` must be a non-empty list of words.")
    first = run[0]
    if first.startswith(("/", "-")) or ".." in first.split("/") or "=" in first:
        # `=`: `env` would read `LD_PRELOAD=x` as a variable, past the six-variable rule.
        raise JobRefused(f"The job {name!r}: the program to run must be a bare name or a path "
                         "inside the repo, with no `..` or `=` and not absolute.")
    minutes = entry.get("timeout_minutes", JOB_TIMEOUT_DEFAULT)
    if isinstance(minutes, bool) or not isinstance(minutes, int) or not 1 <= minutes <= JOB_TIMEOUT_MAX:
        raise JobRefused(f"The job {name!r}: `timeout_minutes` must be a whole number "
                         f"from 1 to {JOB_TIMEOUT_MAX}.")
    return JobSpec(run=list(run), timeout_minutes=minutes)


def _job_broker_connect(op: str, body: bytes = b"", **fields) -> socket.socket:
    """A connection to the job broker with one request sent. Raises OSError if it's not there."""
    conn = socket.socket(socket.AF_UNIX)
    try:
        conn.settimeout(600)
        conn.connect(JOB_BROKER_SOCKET)
    except OSError:
        conn.close()
        raise
    # A refused export closes without reading its body: then its reply still says why.
    with contextlib.suppress(BrokenPipeError, ConnectionResetError):
        conn.sendall(json.dumps({"op": op, **fields}).encode() + b"\n" + body)
    return conn


def _job_broker_reply(conn: socket.socket) -> dict:
    """The reply on `conn`. A refusal, or a broker that can't be reached, is `JobRefused`."""
    try:
        buf = b""
        while b"\n" not in buf:
            chunk = conn.recv(65536)
            if not chunk:
                break
            buf += chunk
        reply = json.loads(buf)
    except (OSError, ValueError):
        raise JobRefused("This machine's job service isn't answering, so the job didn't run.") from None
    if isinstance(reply, dict) and reply.get("wedged"):
        raise JobWedged(str(reply.get("error")))
    if not isinstance(reply, dict) or reply.get("error") or not reply.get("ok"):
        raise JobRefused(str((reply or {}).get("error") or "This machine's job service refused that."))
    return reply


def _job_broker(op: str, body: bytes = b"", **fields) -> dict:
    """One request and its reply."""
    try:
        conn = _job_broker_connect(op, body, **fields)
    except OSError:
        raise JobRefused("This machine's job service isn't answering, so the job didn't run.") from None
    with conn:
        return _job_broker_reply(conn)


def _job_broker_hold(data: bytes, turn_id: str) -> socket.socket:
    """Take the box's one slot and unpack the repo. The connection stays open and IS the hold:
    if this process dies the kernel closes it, and the broker stops the job and clears up."""
    try:
        conn = _job_broker_connect("export", data, turn=turn_id, size=len(data))
    except OSError:
        raise JobRefused("This machine's job service isn't answering, so the job didn't run.") from None
    try:
        _job_broker_reply(conn)
    except BaseException:
        conn.close()
        raise
    return conn


def _job_user_exists() -> bool:
    import pwd
    try:
        pwd.getpwnam(JOB_USER)
        return True
    except KeyError:
        return False


#: What `_job_cap_say` last logged, per topic. A box in a steady state is asked every few minutes
#: for as long as it runs, and one line per change is what a person can read.
_JOB_CAP_SAID: dict[str, str] = {}


def _job_cap_say(topic: str, line: str) -> None:
    """Log `line` only if it isn't what this topic last said. "" means the topic is over, so the
    same line coming back is news."""
    if _JOB_CAP_SAID.get(topic, "") != line:
        _JOB_CAP_SAID[topic] = line
        if line:
            _log(line)


def _job_can_run() -> bool:
    """Whether this box could run a job, each step failing closed: PyYAML is there, it is
    not a sensitive-data box (those never take a job), this runner isn't egress-locked, the
    job user exists, the box's setup made the lock, and the broker answers `status`, saying
    its systemd can run the unit and that no runner on the box is locked: a job can't use a
    runner's proxy, so anywhere a lock holds it would only fail on its first network call.
    The rest is `job_self_check.sh`."""
    try:
        import yaml  # noqa: F401, PLC0415
    except ImportError:
        return False
    if SENSITIVE_DATA_MODE or RUNNER_DATA_MODE or EGRESS_LOCKED:
        return False
    try:
        if not _job_user_exists() or not JOB_LOCK_FILE.is_file():
            return False
    except OSError:
        return False
    for wait in (*JOB_BROKER_START_WAIT, None):
        try:
            status = _job_broker("status")
            break
        except JobRefused as exc:
            if wait is None:
                _job_cap_say("why", f"jobs: this box can't run them: {exc}")
                return False
            time.sleep(wait)
    for key, want, why in (("job_user", True, f"the broker doesn't see {JOB_USER}"),
                           ("supported", True, f"systemd {status.get('systemd')} can't run the unit"),
                           ("locked", False, "a runner on this box is egress-locked"),
                           ("wedged", False, f"a process of {JOB_USER} couldn't be stopped")):
        if status.get(key) is not want:
            _job_cap_say("why", f"jobs: this box can't run them: {why}")
            return False
    if status.get("uncleared"):   # not in the list above: a broker from before this says nothing of it
        _job_cap_say("why", "jobs: this box can't run them: an earlier job's files couldn't be removed")
        return False
    _job_cap_say("why", "")
    return True


#: How often a running daemon asks `_job_can_run` again. Short of five minutes by the main
#: loop's own POLL_SECONDS, so `--setup-runners` by hand or a stopped broker is believed within
#: five minutes of happening, with no restart.
JOB_CAP_TICK_SECONDS = 270
_JOB_CAP_TICK_AT = 0.0
#: What canopy-web last accepted from this daemon, so a refused PATCH is sent again.
_JOB_CAP_REPORTED: bool | None = None


def _set_job_cap(can: bool) -> None:
    """`definition_checks`: this box's code also knows how to test a stored agent's draft
    (`_is_definition_check`), which it can exactly while it can run a job."""
    RUNNER_CAPS["jobs"] = RUNNER_CAPS["definition_checks"] = can


def _apply_job_cap() -> None:
    """Set `RUNNER_CAPS["jobs"]` for this start. Reported only through the box's own
    device-key token (canopy-web drops `jobs` from any other credential), so this runs
    before the capabilities PATCH in `pair_or_load`. Absent while `JOBS_ENABLED` is off."""
    global _JOB_CAP_REPORTED, _JOB_CAP_TICK_AT
    if JOBS_ENABLED:
        _set_job_cap(_job_can_run())
        _JOB_CAP_REPORTED = RUNNER_CAPS["jobs"]
    else:
        RUNNER_CAPS.pop("jobs", None)
        RUNNER_CAPS.pop("definition_checks", None)
    _JOB_CAP_TICK_AT = time.monotonic()


def _send_job_cap() -> None:
    """PATCH the capabilities as they stand, and remember what was accepted."""
    global _JOB_CAP_REPORTED
    said = RUNNER_CAPS.get("jobs")
    status, _ = _api("PATCH", f"/runners/{_RUNNER_ID}",
                     {"capabilities": {k: v for k, v in RUNNER_CAPS.items() if k != "projects"}})
    if status == 200:
        _JOB_CAP_REPORTED = said


def _job_cap_refresh() -> None:
    """Ask `_job_can_run` again, and tell canopy-web only if the answer changed. Only the box's
    own device-key token is believed about `jobs`: with any other credential a PATCH would
    change nothing and look as if it had, so the next tick tries again instead."""
    can = _job_can_run()
    if can == RUNNER_CAPS.get("jobs") and can == _JOB_CAP_REPORTED:
        return
    if can != RUNNER_CAPS.get("jobs"):
        _log(f"jobs: this box {'can run them now' if can else 'stops reporting them'}")
    _set_job_cap(can)
    if not _RUNNER_ID or not _RUNNER_TOKEN["raw"] or _bearer() != _RUNNER_TOKEN["raw"]:
        _job_cap_say("token", "jobs: can't say so without this box's own token; trying again each tick")
        return
    _job_cap_say("token", "")
    _send_job_cap()


def _job_cap_tick() -> threading.Thread | None:
    """The main loop's capability step, at most once per JOB_CAP_TICK_SECONDS. Its own thread:
    a broker that doesn't answer can hold a call for minutes, and this thread is the heartbeat."""
    global _JOB_CAP_TICK_AT
    now = time.monotonic()
    if not JOBS_ENABLED or (_JOB_CAP_TICK_AT and now - _JOB_CAP_TICK_AT < JOB_CAP_TICK_SECONDS):
        return None
    _JOB_CAP_TICK_AT = now
    thread = threading.Thread(target=_job_cap_refresh, daemon=True, name="job-cap")
    try:
        thread.start()
    except RuntimeError as exc:  # no thread to be had: the next tick tries again
        _log(f"warn: could not check whether this box can run jobs: {exc}")
        return None
    return thread


def _check_job_archive(data: bytes) -> None:
    """Refuse an archive that could write outside its directory, before it is unpacked.
    (Unpacked as the job user, so it could only reach what that user can.)

    Refused: an absolute or `..` member name, a `.git` entry, any device/fifo, and any
    symlink or hard link whose target is absolute or contains `..`. A link may only point
    downward or sideways inside the checkout, so it cannot leave it however links chain.
    (Judging a `..` target lexically is not enough: `a -> .` makes `a/a/l -> ../../x`
    look inside while resolving outside.) GNU tar stores a link's target verbatim and does
    not judge it, so this check, not tar, is the rule."""
    try:
        tar = tarfile.open(fileobj=io.BytesIO(data), mode="r:")
        members = tar.getmembers()
    except (tarfile.TarError, EOFError, OSError):
        raise JobRefused("The repo's files couldn't be read as an archive.") from None
    for m in members:
        parts = m.name.split("/")
        if m.name.startswith("/") or ".." in parts or "\0" in m.name:
            raise JobRefused(f"The repo has a file path that leaves its folder ({m.name!r}), "
                             "so the job didn't run.")
        if parts[0] == ".git":
            raise JobRefused("The repo's files include a .git entry, so the job didn't run.")
        if m.issym() or m.islnk():
            target = m.linkname
            if target.startswith("/") or ".." in target.split("/") or "\0" in target:
                raise JobRefused(f"The repo has a link ({m.name!r}) that points outside the "
                                 "checkout, so the job didn't run.")
        elif not (m.isreg() or m.isdir()):
            raise JobRefused(f"The repo has a special file ({m.name!r}), so the job didn't run.")


def _job_fetch_archive(repo: str, turn_id: str, env) -> bytes:
    """`repo`'s `main`, exactly as the remote has it now, as a checked tar with no `.git`.
    `JobRefused` otherwise.

    `main` is fetched by explicit refspec into a ref private to this job, and that sha is
    archived: the bare clone's HEAD or `origin/main` may be stale or point at another
    branch. A fetch that fails fails the job; stale code never runs. A `repo` that fails
    the name rule raises before any git call or path is built."""
    if not _REPO_NAME.fullmatch(repo or "") or repo.endswith(".git") or ".." in repo:
        raise JobRefused(f"{repo!r} isn't a repo name the box will fetch.")
    if not _JOB_TURN_ID.fullmatch(turn_id or ""):
        raise JobRefused("This job's id isn't one the box will use as a folder name.")
    try:
        clone = _repo_clone(repo, env=env)
    except Exception:  # noqa: BLE001
        raise JobRefused(f"Couldn't get the {repo} repo onto the box, so the job didn't run.") from None
    ref = f"refs/jobs/{turn_id}"
    sha = ""
    try:
        fetch = subprocess.run(
            ["git", "-C", str(clone), "fetch", "--quiet", "--no-tags", "origin",
             f"+refs/heads/main:{ref}"], capture_output=True, timeout=300, env=env)
        if fetch.returncode != 0:
            raise JobRefused(f"Couldn't fetch the latest main of {repo}, so the job didn't run "
                             "(it never runs old code).")
        rev = subprocess.run(["git", "-C", str(clone), "rev-parse", "--verify", f"{ref}^{{commit}}"],
                             capture_output=True, text=True, timeout=60, env=env)
        sha = rev.stdout.strip()
        if rev.returncode != 0 or not re.fullmatch(r"[0-9a-f]{40,64}", sha):
            raise JobRefused(f"Couldn't read the latest main of {repo}, so the job didn't run.")
        arc = subprocess.run(["git", "-C", str(clone), "archive", "--format=tar", sha],
                             capture_output=True, timeout=600, env=env)
    except subprocess.TimeoutExpired:
        raise JobRefused(f"Fetching {repo} took too long, so the job didn't run.") from None
    finally:
        subprocess.run(["git", "-C", str(clone), "update-ref", "-d", ref],
                       capture_output=True, timeout=60, env=env)
    if arc.returncode != 0 or not arc.stdout:
        raise JobRefused(f"Couldn't read the files of {repo}'s main, so the job didn't run.")
    if len(arc.stdout) > JOB_EXPORT_MAX_BYTES:
        raise JobRefused(f"{repo} is too large to run a job from.")
    _check_job_archive(arc.stdout)
    _log(f"job fetch: {repo}@{sha[:10]} for {turn_id[:8]}")
    return arc.stdout


def _job_spec_from_archive(data: bytes, name: str) -> JobSpec:
    """The job `name` from the archive's `.canopy/jobs.yaml`, read before anything is unpacked.
    A link there is refused: this file decides what runs, so it is a real file on `main`."""
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as tar:
        try:
            member = tar.getmember(".canopy/jobs.yaml")
        except KeyError:
            raise JobRefused("The repo has no .canopy/jobs.yaml on main, so there is no job to run.") from None
        if not member.isreg():
            raise JobRefused(".canopy/jobs.yaml must be a file, not a link, so the job didn't run.")
        raw = tar.extractfile(member).read(JOBS_YAML_MAX_BYTES + 1)
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        raise JobRefused(".canopy/jobs.yaml isn't valid YAML.") from None
    return _job_spec(text, name)


def _definition_check_archive(slug: str, turn_id: str) -> bytes:
    """The draft this turn tests, from canopy-web, which gives it only to the runner holding
    the turn, as the same plain tar `_job_fetch_archive` returns."""
    url = f"{BASE_URL}/api/agents/{slug}/definition/checks/{turn_id}/archive"
    req = urllib.request.Request(url, method="GET")
    req.add_header("Authorization", f"Bearer {_bearer()}")
    req.add_header("X-Canopy-Client", "canopy-cloud-runner")
    req.add_header("User-Agent", f"canopy-cloud-runner host={socket.gethostname()}")
    try:
        with urllib.request.urlopen(req, timeout=120) as resp, gzip.GzipFile(fileobj=resp) as gz:
            data = gz.read(JOB_EXPORT_MAX_BYTES + 1)
    except (OSError, EOFError, zlib.error) as exc:   # URLError and HTTPError are OSErrors
        raise JobRefused(f"The draft couldn't be read from canopy ({exc}), so its tests didn't run.") from None
    if len(data) > JOB_EXPORT_MAX_BYTES:
        raise JobRefused("The draft is too large to test.")
    _check_job_archive(data)
    return data


def _definition_check_spec(data: bytes) -> JobSpec:
    """The draft's own `check` job, or pytest over its `tests/` when it names none."""
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:") as tar:
        names = set(tar.getnames())
        raw = tar.extractfile(".canopy/jobs.yaml").read() if ".canopy/jobs.yaml" in names else b""
    import yaml  # noqa: PLC0415 — `_job_can_run` asked for it

    try:
        doc = yaml.safe_load(raw)
    except (yaml.YAMLError, UnicodeDecodeError, ValueError):
        doc = {"jobs": {DEFINITION_CHECK_JOB: None}}   # broken: `_job_spec` says how
    jobs = doc.get("jobs") if isinstance(doc, dict) else None
    if isinstance(jobs, dict) and DEFINITION_CHECK_JOB in jobs:
        return _job_spec_from_archive(data, DEFINITION_CHECK_JOB)
    needs = ["--with-requirements", "requirements.txt"] if "requirements.txt" in names else []
    return JobSpec(["uv", "run", "--no-project", "--with", "pytest", "--with", "pyyaml", *needs,
                    "python", "-m", "pytest", "-q", "tests"], DEFINITION_CHECK_MINUTES)


def _job_lock() -> int | None:
    """Take "a job is running on this box": a held file descriptor, or None if another job
    holds it. A missing lock file is a box its setup hasn't reached: JobRefused."""
    if not _JOB_LOCK.acquire(blocking=False):
        return None
    try:
        # Not inherited (PEP 446), so a job's background process can't keep it.
        fd = os.open(JOB_LOCK_FILE, os.O_RDONLY)
    except OSError:
        _JOB_LOCK.release()
        raise JobRefused("This machine isn't set up to run jobs.") from None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        _JOB_LOCK.release()
        return None
    return fd


def _job_unlock(fd: int) -> None:
    os.close(fd)
    _JOB_LOCK.release()


def _job_drop_capability(why: str) -> None:
    """A process of the job user survived: say so now, rather than at the next `_job_cap_tick`,
    or canopy-web would go on handing it jobs that can only fail. The broker says `wedged` until
    the process has gone; then that tick reports jobs again."""
    if RUNNER_CAPS.get("jobs") is False:
        return
    _log(f"jobs: this box stops reporting them: {why}")
    _set_job_cap(False)
    if _RUNNER_ID:
        with contextlib.suppress(Exception):
            _send_job_cap()


def _job_restart_sweep() -> None:
    """Daemon start: whatever a previous daemon's job left is nobody's, so it goes, before
    any held job turn is reported (`_adopt_one`). If another runner's job holds the lock,
    nothing of this runner's can be running and nothing here may touch it."""
    if SENSITIVE_DATA_MODE or RUNNER_DATA_MODE or not _job_user_exists():
        return
    try:
        fd = _job_lock()
    except JobRefused:
        return
    if fd is None:
        _log("jobs: another runner's job is running; leaving it alone")
        return
    try:
        _job_broker("cleanup")
    except JobWedged as exc:
        _job_drop_capability(str(exc))
    except JobRefused as exc:
        _log(f"jobs: could not clear what the last daemon left: {exc}")
    finally:
        _job_unlock(fd)


def _job_token_values(data: bytes) -> list:
    """The secret values in a staged token file, to scrub from a job's output. Anything
    unreadable as JSON is treated as one secret."""
    try:
        doc = json.loads(data)
    except ValueError:
        return [data.strip()] if data.strip() else []
    found = []

    def walk(value, key=""):
        if isinstance(value, dict):
            for k, v in value.items():
                walk(v, str(k).lower())
        elif isinstance(value, list):
            for v in value:
                walk(v, key)
        elif isinstance(value, str) and len(value) >= 8 and any(p in key for p in _SECRET_KEY_PARTS):
            found.append(value.encode())
    walk(doc)
    return found


class _JobOutput:
    """A job's output, on its way out of the box: exact token values replaced, 1 MB at most
    with one line saying so, the last lines kept for the result note whatever the cap cut.

    A value split across two reads is caught by holding back a tail one byte shorter than
    the longest token. Only exact values: a job that encodes a token first (base64, say) is
    printing something this can't recognise, and a job can print anything it can read."""

    _CUT_LINE = "\n[the job's output was cut at 1 MB here; the job kept running]\n"

    def __init__(self, emit):
        self._emit = emit
        self._lock = threading.Lock()
        self._tokens: list = []
        self._held = b""
        self._decode = codecs.getincrementaldecoder("utf-8")("replace")
        self._pending: list = []
        self._sent = 0
        self._cut = False
        self.tail = ""

    def add_tokens(self, values) -> None:
        with self._lock:
            self._tokens = sorted({*self._tokens, *values}, key=len, reverse=True)

    def _accept(self, text: str) -> None:
        if not text:
            return
        self.tail = (self.tail + text)[-8 * JOB_NOTE_CHARS:]
        if self._cut:
            return
        data = text.encode("utf-8", "replace")
        room = JOB_OUTPUT_CAP_BYTES - self._sent
        if len(data) > room:
            self._pending.append(data[:room].decode("utf-8", "ignore") + self._CUT_LINE)
            self._sent, self._cut = JOB_OUTPUT_CAP_BYTES, True
            return
        self._sent += len(data)
        self._pending.append(text)

    def feed(self, chunk: bytes) -> None:
        with self._lock:
            buf = self._held + chunk
            for token in self._tokens:
                buf = buf.replace(token, b"[token]")
            keep = max((len(t) for t in self._tokens), default=1) - 1
            cut = max(len(buf) - keep, 0)
            self._held = buf[cut:]
            self._accept(self._decode.decode(buf[:cut]))

    def close(self) -> None:
        with self._lock:
            buf = self._held
            for token in self._tokens:
                buf = buf.replace(token, b"[token]")
            self._held = b""
            self._accept(self._decode.decode(buf, final=True))

    def take(self) -> str:
        with self._lock:
            text, self._pending = "".join(self._pending), []
        return text

    def flush(self) -> None:
        """Send what has gathered. A canopy-web that can't be reached never costs the job."""
        text = self.take()
        for at in range(0, len(text), JOB_EVENT_CHUNK):
            try:
                self._emit([{"kind": "status",
                             "payload": {"source": "job", "text": text[at:at + JOB_EVENT_CHUNK]}}])
            except Exception as exc:  # noqa: BLE001
                _log(f"warn: could not send a job's output: {exc}")
                return

    def last_lines(self) -> str:
        lines = self.tail.rstrip("\n").split("\n")[-JOB_NOTE_LINES:]
        return "\n".join(lines)[-JOB_NOTE_CHARS:]


def _job_copy_tokens(turn_id: str, slug: str, copied: dict, output: _JobOutput) -> None:
    """Bring the job's copies in line with this turn's staged files: same format, written by
    the broker as the job user, swapped in atomically, refusing a link at any step. A value goes on the scrub list BEFORE
    the job can read it. A staged file that has gone (revoked, no longer for this box) takes
    the job's copy with it. A failed copy is a log line: the next tick tries again."""
    held = _held_connections(turn_id)
    for provider in held:
        try:
            data = _connection_token_path(slug, provider).read_bytes()
        except OSError:
            data = None
        try:
            if not data:
                if provider in copied:
                    _job_broker("write_token", turn=turn_id, provider=provider, size=0)
                    copied.pop(provider, None)
            elif copied.get(provider) != data:
                output.add_tokens(_job_token_values(data))
                _job_broker("write_token", data, turn=turn_id, provider=provider, size=len(data))
                copied[provider] = data
        except JobRefused as exc:   # the broker's sentence: never a token in it
            _log(f"warn: could not copy {provider}'s token for job {turn_id[:8]}: {exc}")
    for provider in set(copied) - set(held):
        with contextlib.suppress(JobRefused):
            _job_broker("write_token", turn=turn_id, provider=provider, size=0)
            copied.pop(provider, None)


class _AppJobAccess:
    """What an approved APP job may use (canopy-web `apps/workspace_apps/jobs.py`), kept in the
    job's `canopy-run.json` while canopy-web still gives it: a token for the app's record, the
    values of its locked vaults, its AWS keys. None of it touches the runner's own disk.

    The first fetch must work or the job doesn't start. Later ones run beside the job every
    `APP_JOB_REFRESH_SECONDS`, because AWS keys last an hour at most: a failed one leaves the
    copy it has and is tried again, and a 404 (the run is over) takes the copy away."""

    PROVIDER = "canopy-run"

    def __init__(self, runner_id: str, turn_id: str, slug: str, output: _JobOutput):
        self._path = f"/runners/{runner_id}/turns/{turn_id}/app-job"
        self._turn_id, self._slug, self._output = turn_id, slug, output
        self._due = 0.0
        self._thread: threading.Thread | None = None

    def _secrets(self, vaults: list) -> dict:
        """The values of the vaults named: canopy-web answers a read in this turn's name with those alone."""
        if not vaults:
            return {}
        try:
            doc = _cred_env_doc(self._slug, self._turn_id)
        except Exception as exc:  # noqa: BLE001
            raise JobRefused(f"This machine couldn't open the job's vault: {str(exc)[:300]}") from None
        layers = doc.get("vault_layers") or []
        if sorted(str(la.get("vault")) for la in layers if la.get("opened")) != sorted(vaults):
            why = "; ".join(str(la.get("why") or la.get("fix")) for la in layers if not la.get("opened"))
            raise JobRefused(f"This machine couldn't open the job's vault ({', '.join(vaults)}): "
                             f"{why or 'canopy did not hand it over'}")
        return {str(k): str(v) for k, v in doc["values"].items()}

    def _fetch(self) -> bytes:
        """The file's bytes, their secrets already on the scrub list; empty once the run is over."""
        status, got = _api("POST", self._path, {})
        if status == 404:
            return b""
        if status != 200 or not isinstance(got, dict):
            raise JobRefused(f"canopy didn't give this job its access (error {status}).")
        secrets = self._secrets(got.get("vaults") or [])
        aws = got.get("aws") or {}
        held = (got["token"], *secrets.values(),
                *(keys[k] for keys in aws.values() for k in ("SecretAccessKey", "SessionToken")))
        # As the value, and as the file spells it (a key of several lines).
        self._output.add_tokens(s.encode() for v in held if len(v) >= 8 for s in {v, json.dumps(v)[1:-1]})
        return json.dumps({"url": got["record_url"], "token": got["token"], "secrets": secrets, "aws": aws,
                           "access_until": got["access_until"]}).encode()

    def refresh(self) -> bool:
        """Bring the job's copy up to date; False once there is nothing more to give."""
        data = self._fetch()
        _job_broker("write_token", data, turn=self._turn_id, provider=self.PROVIDER, size=len(data))
        self._due = time.monotonic() + APP_JOB_REFRESH_SECONDS
        return bool(data)

    def start(self) -> None:
        if not self.refresh():
            raise JobRefused("This job's approval has ended, so it didn't run.")

    def tick(self) -> None:
        """Refresh beside the job when it is due: a slow read never holds up its output or its stop."""
        if time.monotonic() < self._due or (self._thread is not None and self._thread.is_alive()):
            return
        self._due = time.monotonic() + JOB_TOKEN_TICK_SECONDS   # a failure is tried again then

        def run() -> None:
            try:
                self.refresh()
            except Exception as exc:  # noqa: BLE001 — no sentence here holds a value
                _log(f"warn: job {self._turn_id[:8]}: its access was not refreshed: {exc}")

        self._thread = threading.Thread(target=run, daemon=True, name=f"app-job-{self._turn_id[:8]}")
        self._thread.start()


def _job_low_disk() -> bool:
    try:
        return shutil.disk_usage(JOBS_ROOT).free < JOB_MIN_FREE_BYTES
    except OSError:
        return False


def _job_stop_reason(turn_id: str, deadline: float, spec: JobSpec) -> str | None:
    """Why a running job must end now, as the sentence its turn says; None to let it run."""
    if stop_requested(turn_id):
        return "The job was stopped."
    if _stop:
        return JOB_RESTARTED_NOTE
    if time.monotonic() >= deadline:
        return _job_limit_note(spec)
    if _job_low_disk():
        return "The job was stopped because the machine's disk was almost full."
    return None


def _job_limit_note(spec: JobSpec) -> str:
    return f"The job ran past its {spec.timeout_minutes}-minute limit and was stopped."


def _job_read_frames(conn, output: _JobOutput, result: dict, done: threading.Event) -> None:
    """Drain the broker's frames, always: past the cap too, so a loud job can't block on a
    full pipe. `X` is the job's exit, and only the broker can write one."""
    buf = b""
    try:
        while True:
            while len(buf) >= 5:
                size = struct.unpack(">I", buf[1:5])[0]
                if len(buf) < 5 + size:
                    break
                kind, data, buf = buf[:1], buf[5:5 + size], buf[5 + size:]
                if kind == b"O":
                    output.feed(data)
                elif kind == b"X":
                    with contextlib.suppress(ValueError):
                        result.update(json.loads(data))
                    return
            chunk = conn.recv(1 << 20)
            if not chunk:
                return
            buf += chunk
    except OSError:
        return
    finally:
        done.set()


def _job_supervise(turn_id: str, slug: str, spec: JobSpec, output: _JobOutput,
                   access: _AppJobAccess | None = None) -> tuple[bool, str]:
    """Start the unit, stream it, refresh its tokens, and end it. Closing the connection, any
    way this ends, is itself a stop: the broker stops a job whose runner has gone."""
    copied: dict = {}
    _job_copy_tokens(turn_id, slug, copied, output)
    if access is not None:
        access.start()
    seconds =spec.timeout_minutes * JOB_SECONDS_PER_MINUTE
    try:
        conn = _job_broker_connect("start", turn=turn_id, slug=slug, run=spec.run, timeout_seconds=seconds)
    except OSError:
        raise JobRefused("This machine's job service isn't answering, so the job didn't run.") from None
    conn.settimeout(None)
    result: dict = {}
    done = threading.Event()
    reader = threading.Thread(target=_job_read_frames, args=(conn, output, result, done), daemon=True,
                              name=f"job-output-{turn_id[:8]}")
    reader.start()
    reason = None
    try:
        deadline = time.monotonic() + seconds + JOB_DEADLINE_SLACK_SECONDS
        next_batch = time.monotonic() + JOB_BATCH_SECONDS
        next_tick = time.monotonic() + JOB_TOKEN_TICK_SECONDS
        while not done.wait(JOB_POLL_SECONDS):
            now = time.monotonic()
            if reason is None and (reason := _job_stop_reason(turn_id, deadline, spec)) is not None:
                _log(f"job {turn_id[:8]}: {reason}")
                with contextlib.suppress(JobRefused):
                    _job_broker("stop", turn=turn_id)
            if now >= next_batch:
                output.flush()
                next_batch = now + JOB_BATCH_SECONDS
            if now >= next_tick and reason is None:
                _job_copy_tokens(turn_id, slug, copied, output)
                next_tick = now + JOB_TOKEN_TICK_SECONDS
            if access is not None and reason is None:
                access.tick()
    finally:
        with contextlib.suppress(OSError):
            conn.shutdown(socket.SHUT_WR)   # if a raise brought us here: the broker stops the job
        done.wait(timeout=30)
        conn.close()
        reader.join(timeout=5)
        output.close()
        output.flush()
    if result.get("error"):
        raise JobRefused(str(result["error"]))
    last = output.last_lines()
    code = result.get("rc")
    if reason is None:
        if result.get("timed_out"):
            reason = _job_limit_note(spec)
        elif code is None:
            reason = "This machine's job service stopped answering, so the job was ended."
        elif code == 0:
            return True, f"The job finished (exit code 0).\nLast lines:\n{last}" if last else \
                "The job finished (exit code 0)."
        else:
            reason = f"The job failed with exit code {code}."
    return False, f"{reason}\nLast lines:\n{last}" if last else reason


def _run_job(runner_id: str, turn: dict, emit) -> tuple[bool, str]:
    """Run the job `turn` names, in place of `execute_prompt`: (ok, the result note).

    The lock comes first, before anything that could touch a running job. Then whatever a
    previous job left goes, the repo's `main` is fetched, and the broker runs it. However that
    ends, a refusal, a raise, a kill, nothing stays: the unit's cgroup is gone and the broker
    empties the jobs root. `_run_turn`'s `finally` unstages the runner's own copy of the tokens."""
    turn_id, slug = str(turn["id"]), _turn_agent_slug(turn) or ""
    try:
        fd = _job_lock()
    except JobRefused as exc:
        return False, str(exc)
    if fd is None:
        return False, JOB_BUSY_NOTE
    holder = None
    try:
        try:
            _job_broker("cleanup")
            # Agentless: this turn's GitHub identity and no more. The agent's own env would
            # resolve and stage credentials that only this fetch would ever see.
            if _is_definition_check(turn):
                data = _definition_check_archive(slug, turn_id)
                spec = _definition_check_spec(data)
            else:
                data = _job_fetch_archive(str(turn.get("job_repo") or ""), turn_id, _agent_env(None))
                spec = _job_spec_from_archive(data, str(turn.get("job") or ""))
            holder = _job_broker_hold(data, turn_id)
            del data
            output = _JobOutput(emit)
            approved = bool((turn.get("origin_ref") or {}).get("app_job"))
            access = _AppJobAccess(runner_id, turn_id, slug, output) if approved else None
            return _job_supervise(turn_id, slug, spec, output, access)
        except JobWedged as exc:
            _job_drop_capability(str(exc))
            return False, str(exc)
        except JobRefused as exc:
            return False, str(exc)
        finally:
            try:
                _job_broker("cleanup")
            except JobWedged as exc:   # the job's own verdict stands; closing the hold can't free this
                _job_drop_capability(str(exc))
            except JobRefused as exc:
                _log(f"warn: job {turn_id[:8]}'s cleanup was refused: {exc}")
            if holder is not None:
                holder.close()
    finally:
        _job_unlock(fd)


def _repo_worktree_cli(argv: list[str]) -> int:
    """`canopy-repo-worktree <repo>` — print this turn's own worktree of <repo>."""
    if len(argv) != 1:
        print("usage: canopy-repo-worktree <repo>   (e.g. canopy-web)", file=sys.stderr)
        return 2
    key = os.environ.get("CANOPY_REPO_WORKTREE_KEY", "")
    if not key:
        print("canopy-repo-worktree: CANOPY_REPO_WORKTREE_KEY is not set — "
              "only a turn the cloud runner started can ask for a worktree", file=sys.stderr)
        return 2
    try:
        # stdout is the answer (`cd "$(canopy-repo-worktree x)"`): logs go to stderr.
        with contextlib.redirect_stdout(sys.stderr):
            path = repo_worktree(argv[0], key, env=dict(os.environ))
        print(path)
    except (ValueError, RuntimeError) as exc:
        print(f"canopy-repo-worktree: {exc}", file=sys.stderr)
        return 1
    return 0


def _install_repo_worktree_shim(bindir: pathlib.Path | None = None) -> pathlib.Path:
    """Put `canopy-repo-worktree` on every turn's PATH (~/.local/bin is first on
    the unit's PATH, as for gog). It runs THIS file, so it ships with it."""
    bindir = bindir or pathlib.Path.home() / ".local" / "bin"
    bindir.mkdir(parents=True, exist_ok=True)
    shim = bindir / "canopy-repo-worktree"
    shim.write_text("#!/bin/sh\n"
                    "# Installed by cloud_runner.py: this turn's own worktree of a repo.\n"
                    f'exec "{sys.executable}" "{pathlib.Path(__file__).resolve()}" '
                    'repo-worktree "$@"\n')
    shim.chmod(0o755)
    return shim


_SHARED_CLONE_HOOK = """#!/bin/sh
# Installed by cloud_runner.py (#1131). This clone is the box's own: the
# auto-updater reads origin/main from it, and every turn can see it.
repo=$(basename "$(git config --get remote.origin.url)" .git)
echo "This is the cloud box's SHARED $repo clone; turns must not commit here." >&2
echo "Work in your own worktree instead:" >&2
echo "    cd \\"\\$(canopy-repo-worktree $repo)\\"" >&2
exit 1
"""

#: git runs post-checkout in a worktree it has just made, so this speaks before any work
#: is done there. A checkout in the clone itself (the box's own) passes.
_SHARED_CLONE_WORKTREE_HOOK = _SHARED_CLONE_HOOK.replace("#!/bin/sh\n", """#!/bin/sh
[ "$(git rev-parse --absolute-git-dir)" = "$(cd "$(git rev-parse --git-common-dir)" && pwd -P)" ] && exit 0
""", 1)


def _guard_shared_clone(repo_dir: pathlib.Path) -> None:
    """Refuse commits, and worktrees, in a clone turns can find but must not work in. Its
    hooks are its own: worktrees come from WORK_DIR/repos/.clones, never from here."""
    hooks = repo_dir / ".git" / "hooks"
    if not hooks.is_dir() or not os.access(hooks, os.W_OK):
        return   # none, or root's read-only clone, which no turn can commit in anyway
    try:
        for name, body in (("pre-commit", _SHARED_CLONE_HOOK), ("post-checkout", _SHARED_CLONE_WORKTREE_HOOK)):
            hook = hooks / name
            hook.write_text(body)
            hook.chmod(0o755)
    except OSError as exc:
        _log(f"warn: could not guard {repo_dir}: {exc}")


#: One on-demand bootstrap at a time, and not again for the same agent within
#: LAZY_BOOTSTRAP_RETRY seconds — an agent whose clone keeps failing must not make
#: every one of its turns wait out a full bootstrap.
_LAZY_BOOTSTRAP_LOCK = threading.Lock()
_LAZY_BOOTSTRAP_TRIED: dict[str, float] = {}
LAZY_BOOTSTRAP_RETRY = int(os.environ.get("LAZY_BOOTSTRAP_RETRY", "600"))
#: Where bootstrap_agents.sh writes the agents its last full pass could not set up.
UNPREPARED_FILE = ".unprepared"


def agents_unprepared() -> list[str] | None:
    """The agents this box TRIED to set up and has no clone of — reported on the
    heartbeat so canopy-web gives it none of their turns (routing.cannot_serve);
    such a turn would run in a bare scratch dir with none of the agent's plugin
    or credentials, and end having done nothing. None until anything was tried: "unknown", never "all fine"."""
    tried: set[str] = set(_LAZY_BOOTSTRAP_TRIED)
    path = pathlib.Path(AGENT_ROOT) / UNPREPARED_FILE
    known = bool(tried)
    try:
        tried |= {ln.strip() for ln in path.read_text().splitlines() if ln.strip()}
        known = True
    except OSError:
        pass
    if not known:
        return None
    return sorted(s for s in tried if not (pathlib.Path(AGENT_ROOT) / s / ".git").is_dir())


# ── stored agents ────────────────────────────────────────────────────────────
# A STORED agent's definition is a git repository canopy-web hosts, not a GitHub repo
# (canopy-web docs/architecture/runners.md § A stored agent on a runner). The claim says so
# (`turn["definition"]["source"] == "stored"`), and `canopy agent prepare --runner`
# brings its live revision into AGENT_ROOT/<slug> as a git repo whose HEAD is
# `refs/remotes/origin/main` and whose origin is canopy's: the repository's URL,
# `<canopy base>/git/<workspace>/<slug>.git`, which the CLI fetches with the box's own
# token in a header, or `canopy://<workspace>/<slug>` from a CLI that materialized it
# from an archive. So everything downstream of "a clone" — worktrees,
# `_link_clone_state`, the plugin install, `agents_unprepared` — is unchanged. What
# differs is here:
#
#   * no GitHub identity and no CANOPY_AGENT_REPO for its turns (`_github_turn_env`);
#   * `canopy agent sync --runner --slug <slug>` in place of `git pull`
#     (`_fetch_clone`): a plain `git fetch` of canopy's URL has no credential, and the
#     box never hands its token to git itself; never a borrowed GitHub token for it
#     (`_clone_refresh_env`);
#   * a turn never runs WITHOUT the clone, or past a canopy CLI too old to sync one:
#     either fails the turn saying why (`StoredAgentError`), because the alternative is
#     running stale code, or none of the agent at all, without a word;
#   * an agent whose definition moved to GitHub (the claim says `source: "repo"`) while
#     this box holds its canopy clone is cloned again from GitHub (`_retire_stored_clone`).

#: A clone from an archive names this as its origin. git never fetches it.
STORED_ORIGIN_PREFIX = "canopy://"
#: canopy's addresses this box knows: a clone whose origin is `<one of them>/git/…` is
#: a stored agent's.
CANOPY_PUBLIC_HOSTS = ("https://canopy.dimagi.com", "https://labs.connect.dimagi.com/canopy")
STORED_SYNC_TIMEOUT = int(os.environ.get("STORED_SYNC_TIMEOUT", "300"))
#: Agents a claimed turn said are stored (`_is_stored_agent`), by slug.
_STORED_AGENTS: set[str] = set()
#: One sync per agent at a time: two turns claimed together share the first's result.
_STORED_SYNC_LOCKS: dict[str, threading.Lock] = {}
_STORED_SYNC_LOCKS_GUARD = threading.Lock()
UPDATE_CANOPY_HINT = ("update the canopy plugin and CLI on this box (a runner refresh re-bootstraps "
                      "it: the runner's page → Refresh)")


class StoredAgentError(RuntimeError):
    """A stored agent's turn that must not run: its clone could not be materialized, or
    this box's canopy CLI is too old to keep it at the live revision."""


def _turn_says_stored(turn: dict | None) -> bool | None:
    """What the claim says: True (stored), False (`definition` names another source),
    None when it says nothing (a repo agent, or a server from before stored agents)."""
    d = (turn or {}).get("definition")
    if not isinstance(d, dict) or not d.get("source"):
        return None
    return d.get("source") == "stored"


def _is_canopy_origin(url: str) -> bool:
    """Is `url` a stored agent's origin: `canopy://…`, or canopy's git URL
    (`<base>/git/<workspace>/<slug>.git`, for this box's base or canopy's public one)?"""
    url = (url or "").strip()
    if url.startswith(STORED_ORIGIN_PREFIX):
        return True
    if not url.rstrip("/").endswith(".git"):
        return False
    bases = {b.rstrip("/") for b in (BASE_URL, os.environ.get("CANOPY_BASE_URL", ""), *CANOPY_PUBLIC_HOSTS) if b}
    return any(url.startswith(f"{base}/git/") for base in bases)


def _is_stored_clone(clone: pathlib.Path) -> bool:
    """Whether `clone` is a stored agent's: its origin is canopy's (`_is_canopy_origin`)."""
    if not (pathlib.Path(clone) / ".git").exists():
        return False
    url = _git_out("-C", str(clone), "config", "--get", "remote.origin.url", timeout=10)
    return bool(url) and _is_canopy_origin(url)


def _retire_stored_clone(slug: str, clone: pathlib.Path) -> bool:
    """Move a stored agent's clone out of AGENT_ROOT, for an agent that is a repo agent
    now (its definition was exported to GitHub): the next step clones it from GitHub.
    Kept under WORK_DIR/retired-clones rather than deleted — its ignored files (`.env`,
    state) are the agent's. True when it moved."""
    dest = pathlib.Path(WORK_DIR) / "retired-clones" / f"{slug}-{int(time.time())}"
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(clone), str(dest))
    except OSError as exc:
        _log(f"warn: agent {slug}: its definition moved to GitHub, and its canopy clone could not be "
             f"moved aside ({exc}); its turns run the last revision synced from canopy")
        return False
    _log(f"agent {slug}: its definition moved to GitHub — its canopy clone is at {dest}; cloning it again")
    return True


def _is_stored_agent(slug: str, turn: dict | None = None) -> bool:
    """Is `slug` a stored agent? The turn's claim says so when it carries `definition`
    (and is remembered, for the box's own refreshes); else what a claim said before;
    else the clone itself (canopy's origin)."""
    if not slug:
        return False
    said = _turn_says_stored(turn)
    if said is True:
        _STORED_AGENTS.add(slug)
        return True
    if said is False:
        _STORED_AGENTS.discard(slug)
        return False
    return slug in _STORED_AGENTS or _is_stored_clone(pathlib.Path(AGENT_ROOT) / slug)


def _canopy_runner_env() -> dict:
    """The environment `canopy agent prepare|sync --runner` runs in: this box's own token
    (never a person's PAT, never a GitHub token) and AGENT_ROOT."""
    env = _off_disk_env(dict(os.environ))
    for key in _GITHUB_ENV_KEYS:
        env.pop(key, None)
    env.setdefault("AGENT_ROOT", AGENT_ROOT)
    env["CANOPY_TOKEN"] = _bearer(min_life=900)
    return env


def _cli_too_old(returncode: int, said: str) -> bool:
    """A usage error from click: the CLI predates `canopy agent sync --runner` (an older
    `agent sync` is the manager-sync command, which has no `--runner`)."""
    return returncode == 2 or any(m in said for m in ("No such option", "No such command",
                                                       "Missing option", "no such option"))


def stored_sync(slug: str) -> dict:
    """Run `canopy agent sync --runner --slug <slug>` and return the JSON line it prints
    (`{slug, revision, root_sha256, commit, changed}`). Raises StoredAgentError: with the
    update hint when the CLI is too old to have it."""
    try:
        r = subprocess.run([_canopy_cli(), "agent", "sync", "--runner", "--slug", slug],
                           capture_output=True, text=True, timeout=STORED_SYNC_TIMEOUT,
                           env=_canopy_runner_env())
    except (OSError, subprocess.SubprocessError) as exc:
        raise StoredAgentError(f"`canopy agent sync` for stored agent {slug} did not run: {exc}") from exc
    said = " ".join((r.stderr or r.stdout or f"exit {r.returncode}").split())[-300:]
    if r.returncode != 0:
        if _cli_too_old(r.returncode, said):
            raise StoredAgentError(
                f"{slug} is a stored agent, and this box's canopy CLI cannot sync one "
                f"(`canopy agent sync --runner`: {said}); {UPDATE_CANOPY_HINT}")
        raise StoredAgentError(f"`canopy agent sync` for stored agent {slug} failed: {said}")
    for line in reversed((r.stdout or "").splitlines()):
        line = line.strip()
        if line.startswith("{"):
            try:
                doc = json.loads(line)
            except ValueError:
                continue
            if isinstance(doc, dict) and "revision" in doc:
                return doc
    raise StoredAgentError(f"`canopy agent sync` for stored agent {slug} printed no revision ({said})")


#: What `_sync_stored_clone` runs, given the slug. A name of its own so a test swaps in
#: a fake: no test may reach a real canopy-web.
_STORED_SYNCER = stored_sync


def _sync_stored_clone(slug: str, clone: pathlib.Path) -> bool:
    """Bring a stored agent's clone to its live revision — its `git pull` — and RECORD
    how it went for the `clones` check. A sync that fails is logged and the turn runs the
    revision last synced (as a failed pull does), EXCEPT a CLI too old to sync at all,
    which raises StoredAgentError: that box would never move again."""
    key = str(clone)
    with _STORED_SYNC_LOCKS_GUARD:
        lock = _STORED_SYNC_LOCKS.setdefault(slug, threading.Lock())
    error, fatal = "", None
    with lock:
        try:
            doc = _STORED_SYNCER(slug)
            if doc.get("changed"):
                _log(f"stored agent {slug}: synced to revision {doc.get('revision')} "
                     f"({str(doc.get('commit') or '')[:12]})")
        except StoredAgentError as exc:
            error = str(exc)[:300]
            if UPDATE_CANOPY_HINT in str(exc):
                fatal = exc
    now = time.time()
    with _CLONE_FETCH_LOCK:
        rec = _CLONE_FETCH.setdefault(key, {"ok_at": 0.0, "failed_at": 0.0, "error": ""})
        if error:
            rec.update(failed_at=now, error=error)
        else:
            rec.update(ok_at=now, error="")
    if fatal is not None:
        raise fatal
    if error:
        _log(f"warn: {error}; new sessions on {slug} run the revision this box last synced")
    return not error


def _require_stored_clone(slug: str) -> None:
    """A stored agent's turn runs in its materialized clone or not at all: a scratch dir
    would be a turn with none of the agent in it, reporting done."""
    clone = pathlib.Path(AGENT_ROOT) / slug
    if _is_stored_clone(clone):
        return
    why = (_HEALTH.get(f"prepare.{slug}") or {}).get("detail") or ""
    raise StoredAgentError(
        f"{slug} is a stored agent and this box has not materialized it"
        + (f" (canopy agent prepare: {why[:200]})" if why else "")
        + f"; a canopy CLI from before stored agents cannot — {UPDATE_CANOPY_HINT}")


#: The turn env key `_github_turn_env` names the agent's repo under (`owner/name`).
AGENT_REPO_ENV = "CANOPY_AGENT_REPO"
_GITHUB_REPO = re.compile(r"^[\w-][\w.-]*/[\w-][\w.-]*$")


def _clone_agent_repo(slug: str, env: dict | None) -> None:
    """Clone `slug`'s repo into AGENT_ROOT with the TURN's GitHub identity, when the turn
    has one. The agent's GitHub token reaches a box only for a turn
    (`POST …/turns/{id}/github-token`), never from `credentials/resolve`, so the box-wide
    bootstrap cannot clone a private agent repo: its first turn does, here. Best-effort:
    `canopy agent prepare` runs next either way and says what it could not do."""
    env = env or {}
    repo, token = str(env.get(AGENT_REPO_ENV) or ""), str(env.get("GH_TOKEN") or "")
    # Each outcome is a health check (`clone.<slug>`) as well as a log line: the log is
    # on this box only, and a turn whose clone failed ends `done` with nothing to show,
    # so the runner page is the one place the reason can be read.
    if not token:
        _set_check(f"clone.{slug}", "warn",
                   "this turn brought no GitHub token, so its agent repo was not cloned — "
                   "the agent's owner or an admin delegates one (settings → External accounts → GitHub)")
        return
    if not _GITHUB_REPO.match(repo):
        _set_check(f"clone.{slug}", "warn", f"canopy-web named no plain GitHub repo for {slug} ({repo[:80]!r})")
        return
    dest = pathlib.Path(AGENT_ROOT) / slug
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        r = subprocess.run(["git", "clone", "--depth", "1", f"https://github.com/{repo}.git", str(dest)],
                           capture_output=True, text=True, timeout=300,
                           env={**_child_safe_env(), **env})
        if r.returncode != 0:
            why = _git_reason(r.stderr or r.stdout)
            _log(f"warn: agent {slug}: clone of {repo} with the turn's GitHub identity failed: {why}")
            _set_check(f"clone.{slug}", "fail",
                       f"clone of {repo} with the turn's GitHub identity failed: {why}")
        else:
            _set_check(f"clone.{slug}", "ok", f"cloned {repo} with the turn's GitHub identity")
    except Exception as exc:  # noqa: BLE001 — prepare still runs and reports
        _log(f"warn: agent {slug}: clone of {repo} did not run: {exc}")
        _set_check(f"clone.{slug}", "fail", f"clone of {repo} did not run: {exc}")


def _git_reason(text: str) -> str:
    """git's reason, not its progress: the last fatal/error/remote line, else the last."""
    lines = [ln.strip() for ln in (text or "").splitlines() if ln.strip()]
    told = [ln for ln in lines if ln.lower().startswith(("fatal:", "error:", "remote:"))]
    return ((told or lines or ["(no output)"])[-1])[:300]


#: How `prepare_agent` hands the canopy CLI a turn's GitHub token (its agent_prepare.py).
TURN_GITHUB_TOKEN_ENV = "CANOPY_TURN_GITHUB_TOKEN"

#: When each agent was last prepared with a turn's GitHub identity (`_ensure_agent_clone`).
_PREPARED_WITH_GITHUB: dict[str, float] = {}

#: What `_ensure_agent_clone` clones with. A name of its own so the test loader can swap
#: in a no-op: no test may clone a real repo.
_LAZY_CLONER = _clone_agent_repo


def _ensure_agent_clone(slug: str, env: dict | None = None, *, stored: bool = False) -> None:
    """Set an agent up NOW if this box has no clone of it — before its turn runs.

    `env` is the turn's own environment: its GitHub identity clones the agent's
    private repo (`_clone_agent_repo`) before `canopy agent prepare` runs, since the
    box-wide prepare is never given the agent's GitHub token.

    A box clones agents only when it bootstraps (service start, or a refresh it
    acts on when idle). An agent created since then would have its turns run in a bare
    scratch dir: none of its skills, hooks or persona, and the turn still reporting
    `done` (answering with the fleet's plugins only). canopy-web asks the box to refresh when an agent is registered
    (apps/agents/setup.py::request_setup), but a turn can arrive first. Waiting a
    bootstrap here is slower; running as nobody is wrong. It also stamps
    `_BOOTSTRAPPED_AT`, which discharges that pending refresh.

    A STORED agent (`stored`) has no GitHub repo to clone: `canopy agent prepare` clones
    it from canopy. A clone of it that is still a GitHub checkout (an agent converted to
    stored since this box cloned it) is prepared again, which replaces it. The reverse —
    a repo agent whose clone here is still canopy's (exported to GitHub since) — is moved
    aside and cloned again from GitHub."""
    if not slug or _safe_session_dirname(slug) != slug:
        return
    if stored:
        _ensure_stored_clone(slug, env)
        return
    clone = pathlib.Path(AGENT_ROOT) / slug
    if _is_stored_clone(clone):
        with _LAZY_BOOTSTRAP_LOCK:
            if _is_stored_clone(clone):
                _STORED_AGENTS.discard(slug)
                if _retire_stored_clone(slug, clone):
                    _LAZY_BOOTSTRAP_TRIED.pop(slug, None)
    github = bool((env or {}).get("GH_TOKEN"))

    def stale() -> bool:
        # The box-wide pass since this agent was last prepared WITH a GitHub identity
        # had none, so its private plugin repos may be stale or missing: the first turn
        # after each box-wide bootstrap prepares it again with its own token.
        return github and _PREPARED_WITH_GITHUB.get(slug, 0.0) < _BOOTSTRAPPED_AT

    if (pathlib.Path(AGENT_ROOT) / slug / ".git").is_dir() and not stale():
        return
    # A pass running beside the claim loop may be cloning this agent right now: only
    # this turn waits for it to finish, as every turn once did.
    _BOOTSTRAP_DONE.wait(timeout=BOOTSTRAP_TIMEOUT_SECONDS)
    with _LAZY_BOOTSTRAP_LOCK:
        # Re-checked under the lock: a concurrent turn may have just done it.
        if (pathlib.Path(AGENT_ROOT) / slug / ".git").is_dir():
            if not stale():
                return
            _PREPARED_WITH_GITHUB[slug] = time.time()  # first: a failure is not retried every turn
            _log(f"agent {slug}: preparing it again with this turn's GitHub identity")
            _LAZY_BOOTSTRAPPER(slug, env)
            return
        if time.time() - _LAZY_BOOTSTRAP_TRIED.get(slug, 0.0) < LAZY_BOOTSTRAP_RETRY:
            return
        _LAZY_BOOTSTRAP_TRIED[slug] = time.time()
        _log(f"agent {slug}: no clone on this box yet — bootstrapping before its turn runs")
        _LAZY_CLONER(slug, env)
        if github:
            _PREPARED_WITH_GITHUB[slug] = time.time()
        _LAZY_BOOTSTRAPPER(slug, env)


def _ensure_stored_clone(slug: str, env: dict | None) -> None:
    """`_ensure_agent_clone` for a stored agent: prepare it when this box has no
    materialized clone of it, at most once per LAZY_BOOTSTRAP_RETRY."""
    clone = pathlib.Path(AGENT_ROOT) / slug
    if _is_stored_clone(clone):
        return
    _BOOTSTRAP_DONE.wait(timeout=BOOTSTRAP_TIMEOUT_SECONDS)
    with _LAZY_BOOTSTRAP_LOCK:
        if _is_stored_clone(clone):
            return
        if time.time() - _LAZY_BOOTSTRAP_TRIED.get(slug, 0.0) < LAZY_BOOTSTRAP_RETRY:
            return
        _LAZY_BOOTSTRAP_TRIED[slug] = time.time()
        _log(f"agent {slug}: a stored agent with no materialized clone on this box"
             f"{' (its clone is a GitHub checkout)' if (clone / '.git').exists() else ''} "
             "— preparing it before its turn runs")
        # No turn GitHub identity is passed: a stored agent's turn has none.
        _LAZY_BOOTSTRAPPER(slug, {k: v for k, v in (env or {}).items() if k not in _GITHUB_ENV_KEYS})


def _turn_cwd(turn: dict, turn_id: str, env: dict | None = None) -> pathlib.Path:
    """Where claude should run for this turn (runner/ec2 design spec §2:
    'agent turns execute in the agent's clone'). An AGENT turn whose slug has a
    bootstrapped clone under AGENT_ROOT (bootstrap_agents.sh, run once per
    service start — see bootstrap_agent_fleet) runs in its OWN worktree of that
    clone (WORK_DIR/agents/<slug>/<turn>, `_agent_turn_worktree`), so it
    sees the agent's real repo — config, skills, state — and two concurrent
    turns for one agent do not share a working tree. The clone is `git
    pull`ed here at claim; a pull failure logs and the worktree comes from the
    clone as-is (stale beats absent).

    A SESSION turn gets a STABLE per-canopy-Session directory
    (WORK_DIR/sessions/<chat_session_id>), checked BEFORE the agent-clone branch
    and never the turn-id scratch dir: Claude Code resolves a `--resume` target
    by the cwd-derived project directory
    (~/.claude/projects/<cwd with '/','.' -> '-'>/<session-id>.jsonl), so a
    session id captured under one cwd is invisible under a different one. Every
    turn on the same conversation MUST share one cwd or `--resume` can never
    resolve — keying on the turn id (the pre-fix behavior) handed every turn on
    a session its own directory and made resume permanently unresolvable.
    A brand-new-per-turn scratch dir remains correct for project/agent turns
    (each is its own unit of work), just not for a session's ongoing thread.

    An agent this box has no clone of yet is bootstrapped first
    (`_ensure_agent_clone`). Everything else — project turns, or an agent whose
    bootstrap failed — keeps the original scratch-dir behavior.

    A FORKED chat runs in its source's directory (`_worktree_of`, from
    resolve-session), so the two share one worktree and the fork's transcript
    sits beside the one it was cut from.

    `env` is the turn's own environment: its git fetches and pulls use the
    turn's GitHub identity, since this box holds none of its own.

    A STORED agent's clone is materialized by `canopy agent prepare` and synced by
    `canopy agent sync` where a repo agent's is cloned and pulled (`_fetch_clone`); its
    turn raises StoredAgentError rather than run without it."""
    session_id = turn.get("_worktree_of") or _chat_session_id(turn)
    slug = _turn_agent_slug(turn)
    stored = _is_stored_agent(slug, turn)
    if slug:
        _ensure_agent_clone(slug, env, stored=stored)
    if stored:
        _require_stored_clone(slug)
    # A PROJECT turn (a repo, no agent) works in its own worktree of that repo, at
    # (an empty scratch dir would send such turns looking for /opt/canopy-web).
    project = "" if slug else (turn.get("project") or "")
    if session_id:
        path = pathlib.Path(WORK_DIR) / "sessions" / _safe_session_dirname(session_id)
        _mark_used(path)
        clone = pathlib.Path(AGENT_ROOT) / slug if slug else None
        if clone is not None and (clone / ".git").exists() and getattr(_TURN_ENV, "lean", False):
            # A lean page turn loads no agent plugin (nothing to refresh), and trusts a
            # clone fetched lately — by a `prepare` (`_prepare_session`) or another turn.
            with _session_prep_lock(session_id):
                fetch_env = _clone_refresh_env(slug, env)
                if not path.exists() and _clone_age(clone, time.time()) > LEAN_FETCH_FRESH_SECONDS:
                    _fetch_clone(clone, fetch_env, pull=True)
                if not path.exists():
                    _ensure_session_worktree(clone, path, env=fetch_env)
        elif clone is not None and (clone / ".git").exists():
            # Fetched with the runner's own refresh identity when the turn has none (a
            # caller's confined turn): the session is cut from origin/main, so a fetch that
            # fails leaves it on the agent's old skills. Never put in the turn's env.
            fetch_env = _clone_refresh_env(slug, env)
            _fetch_clone(clone, fetch_env, pull=True)
            _refresh_agent_plugin(slug, clone)
            _ensure_session_worktree(clone, path, env=fetch_env)
        elif project:
            _project_worktree(project, path, env)
        return path
    if slug:
        agent_dir = pathlib.Path(AGENT_ROOT) / slug
        if (agent_dir / ".git").is_dir() and _safe_session_dirname(slug) == slug:
            # The clone is still pulled: the agent's plugin is installed from it.
            _fetch_clone(agent_dir, _clone_refresh_env(slug, env), pull=True)
            _refresh_agent_plugin(slug, agent_dir)
            return _agent_turn_worktree(slug, agent_dir, turn_id, env=env)
    path = pathlib.Path(WORK_DIR) / turn_id[:8]
    if project:
        _project_worktree(project, path, env)
    return path


def _project_worktree(project: str, path: pathlib.Path, env: dict | None) -> None:
    """Best-effort, like the agent clone's pull: a repo that cannot be fetched
    leaves the plain directory every project turn got before."""
    try:
        _ensure_session_worktree(_repo_clone(project, env=env), path, env=env)
    except (ValueError, RuntimeError, OSError) as exc:
        _log(f"warn: no worktree of {project!r} at {path} ({exc}); using a plain directory")


# ── per-turn worktrees of an AGENT's repo ────────────────────────────────────
# An agent turn does not run IN the agent's one clone, AGENT_ROOT/<slug>: two
# concurrent turns for the same agent would share a working tree, with stranded
# commits and moving branches. Each agent turn
# gets its own worktree of that clone at WORK_DIR/agents/<slug>/<turn>.
#
# What does NOT move: the clone stays where bootstrap put it, pulled at claim,
# because the agent's own plugin is installed FROM it (skills, hooks, MCP
# servers). Its git-ignored state — .env, node_modules, local settings — is not
# in a fresh checkout, so it is linked in (see `_link_clone_state`). Anything an
# agent wants to keep across turns that is neither tracked nor ignored belongs in
# ~/.<slug>/, not the clone.

#: Most ignored entries linked into one worktree — a guard against a clone whose
#: ignore rules match thousands of files, never reached in practice.
_LINK_LIMIT = 200
#: A turn worktree left behind (a crashed worker) is swept after this long. Far
#: longer than any turn runs, so a sweep never pulls a tree from under one.
AGENT_WORKTREE_MAX_AGE = 24 * 3600
#: Session-id → cwd records kept; the oldest go first.
_SESSION_CWDS_KEEP = 2000
_SESSION_CWDS_LOCK = threading.Lock()


def _agent_turns_root(slug: str) -> pathlib.Path:
    return pathlib.Path(WORK_DIR) / "agents" / slug


def _session_cwds_file() -> pathlib.Path:
    return pathlib.Path(WORK_DIR) / "agents" / ".session-cwds.json"


def _git_out(*args: str, timeout: float = 30) -> str | None:
    # No optional locks: a plain `git status` rewrites `.git/index`, and the disk sweep
    # reads mtimes to tell an idle checkout from one in use.
    try:
        r = subprocess.run(["git", *args], capture_output=True, text=True, timeout=timeout,
                           env={**os.environ, "GIT_OPTIONAL_LOCKS": "0"})
    except Exception:  # noqa: BLE001
        return None
    return r.stdout if r.returncode == 0 else None


def _link_clone_state(clone: pathlib.Path, worktree: pathlib.Path) -> None:
    """Symlink the clone's git-IGNORED files into a fresh worktree of it: the
    rendered .env, node_modules, local settings — what bootstrap and the agent's
    installer put in the clone and a checkout does not carry. Shared, exactly as
    they were when every turn ran in the clone; only the tracked tree and git
    state are per turn.

    Each link is also added to the clone's info/exclude (which every worktree
    shares): git matches a `dir/` ignore rule against directories only, so a
    symlinked node_modules would otherwise show as untracked — and be one
    `git add -A` away from a commit."""
    out = _git_out("-C", str(clone), "ls-files", "--others", "--ignored",
                   "--exclude-standard", "--directory", "-z")
    if not out:
        return
    linked: list[str] = []
    for entry in out.split("\0"):
        rel = entry.rstrip("/")
        if not rel or rel.startswith("/") or ".." in rel.split("/") or rel.split("/")[0] == ".git":
            continue
        if len(linked) >= _LINK_LIMIT:
            _log(f"warn: {clone.name}: more than {_LINK_LIMIT} ignored entries; linked the first")
            break
        dst = worktree / rel
        if dst.exists() or dst.is_symlink() or not dst.parent.is_dir():
            continue
        try:
            dst.symlink_to(clone / rel)
        except OSError as exc:
            _log(f"warn: could not link {rel} into {worktree}: {exc}")
            continue
        linked.append(rel)
    common = _git_out("-C", str(worktree), "rev-parse", "--path-format=absolute", "--git-common-dir")
    if not linked or not common:
        return
    exclude = pathlib.Path(common.strip()) / "info" / "exclude"
    try:
        have = set(exclude.read_text().splitlines()) if exclude.exists() else set()
        add = [f"/{rel}" for rel in linked if f"/{rel}" not in have]
        if add:
            exclude.parent.mkdir(parents=True, exist_ok=True)
            with exclude.open("a") as fh:
                fh.write("\n# linked into turn worktrees by cloud_runner.py (#1141)\n")
                fh.write("".join(f"{line}\n" for line in add))
    except OSError as exc:
        _log(f"warn: could not update {exclude}: {exc}")


def _agent_turn_worktree(slug: str, clone: pathlib.Path, turn_id: str,
                         env: dict | None = None) -> pathlib.Path:
    """This agent turn's own worktree of `clone`, or the clone itself when one
    cannot be made — a turn in the shared clone (what every turn got before)
    beats a turn in an empty directory with none of the agent in it."""
    _sweep_agent_worktrees(slug, clone)
    path = _agent_turns_root(slug) / _safe_session_dirname(turn_id[:8])
    _ensure_session_worktree(clone, path, env=env)
    if not (path / ".git").exists():
        with contextlib.suppress(OSError):
            path.rmdir()  # the plain-dir fallback, still empty
        _log(f"warn: no worktree of {slug} for turn {turn_id[:8]}; running in the shared clone")
        return clone
    _link_clone_state(clone, path)
    return path


def _is_agent_worktree(path: pathlib.Path) -> bool:
    try:   # its own name is not resolved: one the turn broker adopted is a link, out of WORK_DIR
        path = pathlib.Path(path)
        rel = (path.parent.resolve() / path.name).relative_to((pathlib.Path(WORK_DIR) / "agents").resolve())
    except (OSError, ValueError, TypeError):
        return False
    return len(rel.parts) == 2


def _release_agent_worktree(path: pathlib.Path) -> bool:
    """Remove a finished agent turn's worktree if nothing in it could be lost:
    no uncommitted change, and HEAD either detached or already on a remote
    branch. Anything else is kept, and said. The turn's transcript is not in the
    worktree (it lives under ~/.claude/projects), so a resume is unaffected.
    True if removed."""
    if not _is_agent_worktree(path) or not (path / ".git").exists():
        return False
    status = _git_out("-C", str(path), "status", "--porcelain")
    if status is None:
        return False
    if status.strip():
        _log(f"kept {path}: it has uncommitted changes")
        return False
    if _git_out("-C", str(path), "symbolic-ref", "-q", "HEAD") is not None:
        if not (_git_out("-C", str(path), "branch", "-r", "--contains", "HEAD") or "").strip():
            _log(f"kept {path}: its branch has commits on no remote")
            return False
    if _adopted_link(path):
        # Its folder is the turn broker's to remove, a day after the link goes (`_reap`).
        common = (_git_out("-C", str(path), "rev-parse", "--path-format=absolute", "--git-common-dir") or "").strip()
        if not _reap(path):
            return False
        if common:
            _git_quiet("-C", common, "worktree", "prune")
        return True
    if _git_out("-C", str(path), "worktree", "remove", str(path)) is None:
        _log(f"warn: could not remove the turn worktree {path}")
        return False
    return True


def _sweep_agent_worktrees(slug: str, clone: pathlib.Path) -> None:
    """Release the worktrees of this agent's turns that ended without doing it
    themselves (a crash, a restart) — only ones old enough that no turn can
    still be in them."""
    root = _agent_turns_root(slug)
    if not root.is_dir():
        return
    cutoff = time.time() - AGENT_WORKTREE_MAX_AGE
    busy = _adopted_cwds()
    for child in root.iterdir():
        try:
            if str(child) in busy:
                continue  # an adopted turn is still working in it
            if child.is_dir() and child.stat().st_mtime < cutoff:
                _release_agent_worktree(child)
        except OSError:
            continue
    _git_quiet("-C", str(clone), "worktree", "prune")


def _record_session_cwd(cli_session_id: str, cwd: pathlib.Path) -> None:
    """Remember where an agent turn's CLI session ran, so a chat reply's resume
    and the stream tail can find its transcript without re-deriving a path that
    is now per turn. Only agent-turn worktrees are recorded: every other cwd is
    still derivable from the session itself."""
    if not cli_session_id or not _is_agent_worktree(cwd):
        return
    path = _session_cwds_file()
    with _SESSION_CWDS_LOCK:
        try:
            data = json.loads(path.read_text()) if path.exists() else {}
            if not isinstance(data, dict):
                data = {}
        except (OSError, ValueError):
            data = {}
        data.pop(cli_session_id, None)
        data[cli_session_id] = str(cwd)
        while len(data) > _SESSION_CWDS_KEEP:
            data.pop(next(iter(data)))
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps(data))
            os.replace(tmp, path)
        except OSError as exc:
            _log(f"warn: could not record session {cli_session_id[:8]}'s cwd: {exc}")


def _agent_session_transcript(slug: str, cli_session_id: str) -> pathlib.Path | None:
    """Where an agent turn's CLI session wrote its transcript, or None.

    The recorded cwd first; then any of this agent's turn worktrees (a record
    lost with WORK_DIR, e.g. on a reboot — the transcripts outlive it); then the
    shared clone, where agent turns once ran."""
    if not (slug and cli_session_id) or _safe_session_dirname(slug) != slug:
        return None
    name = f"{cli_session_id}.jsonl"
    try:
        recorded = json.loads(_session_cwds_file().read_text()).get(cli_session_id)
    except (OSError, ValueError, AttributeError):
        recorded = None
    candidates = []
    if recorded:
        candidates.append(CLAUDE_PROJECTS_HOME / _encode_project_dir(pathlib.Path(recorded)) / name)
    prefix = _encode_project_dir(_agent_turns_root(slug)) + "-"
    try:
        candidates += sorted(CLAUDE_PROJECTS_HOME.glob(f"{glob.escape(prefix)}*/{glob.escape(name)}"))
    except OSError:
        pass
    candidates.append(CLAUDE_PROJECTS_HOME / _encode_project_dir(pathlib.Path(AGENT_ROOT) / slug) / name)
    for c in candidates:
        try:
            if c.is_file():
                return c
        except OSError:
            continue
    return None


def sync_runner_src() -> bool:
    """Bring RUNNER_SRC_DIR to the commit this runner was installed from and
    expose its packages.

    The commit is build-info.json's `sha` — the deployed cloud sha, whose path
    list (deploy-labs.yml `cloud_sha`, update_runner.sh SHA_PATHS) covers every
    package imported from this clone. So the packages are the SAME commit as the
    cloud_runner.py running them: a restart never pulls undeployed main into a
    box, and a rollback rolls the packages back with it. Only a box with no
    stamp (a hand install) tracks origin/main, and says so loudly.

    Only main is fetched (MAIN_REFSPEC), and the sha is checked out only when main
    contains it (`_commit_on_main`): a sha that is not on main is REFUSED, the clone
    stays as it was, and the `code_clone` check fails saying so.

    Reset, not merged: this clone belongs to the runner alone, so there is no
    local work to protect, and `pull --ff-only` is exactly what fails on a
    clone left on a local branch. The packages are exposed WHENEVER the clone exists — a stale
    clone beats a disabled feature — and the outcome lands in the `code_clone`
    health check instead of one journald line."""
    repo_dir = pathlib.Path(RUNNER_SRC_DIR)
    pinned = build_info().get("sha") or ""
    label = f"deployed sha {pinned[:12]}" if pinned else "origin/main"
    if not pinned:
        _log(f"WARNING: {BUILD_INFO_FILE} names no sha — syncing {repo_dir} to origin/main, "
             "which may be code no deploy has shipped (and a rollback will not undo it)")

    def git(*args: str, check: bool = False, timeout: int = 120) -> subprocess.CompletedProcess:
        return subprocess.run(["git", "-C", str(repo_dir), *args], check=check, timeout=timeout,
                              capture_output=True, text=True)

    synced = refused = False
    try:
        if not (repo_dir / ".git").is_dir():
            repo_dir.parent.mkdir(parents=True, exist_ok=True)
            subprocess.run(["git", "clone", "--quiet", "--depth", "1", "--single-branch",
                            "--branch", "main", CANOPY_WEB_REPO_URL, str(repo_dir)],
                           check=True, timeout=180)
        git("fetch", "--quiet", CANOPY_WEB_REPO_URL, MAIN_REFSPEC, check=True)
        target = MAIN_REF
        if pinned:
            on_main = _commit_on_main(git, pinned)
            # The clone is shallow: deepen MAIN until it reaches the sha, never fetch the sha.
            for deepen in (["--deepen=200"], ["--unshallow"]):
                if on_main or git("rev-parse", "--is-shallow-repository").stdout.strip() != "true":
                    break
                git("fetch", "--quiet", *deepen, CANOPY_WEB_REPO_URL, MAIN_REFSPEC, check=True,
                    timeout=600)
                on_main = _commit_on_main(git, pinned)
            refused = not on_main
            target = pinned
        if not refused:
            git("checkout", "--quiet", "--force", "--detach", target, check=True, timeout=60)
            synced = True
    except Exception as exc:  # noqa: BLE001
        _log(f"warn: could not sync {repo_dir} to {label}: {exc}")
        _set_check("code_clone", "fail" if not (repo_dir / ".git").is_dir() else "warn",
                   f"could not sync {repo_dir} to {label} ({exc}); "
                   + ("using the clone as it was" if (repo_dir / ".git").is_dir() else "no clone"))
    if refused:
        _log(f"REFUSING to check {repo_dir} out at {pinned[:64]!r}: not a commit on canopy-web's main")
        _set_check("code_clone", "fail", f"refused {label}: not a commit on canopy-web's main; "
                   f"{repo_dir} left as it was")
    if not (repo_dir / ".git").is_dir():
        return False
    if synced:
        sha = git("rev-parse", "--short", "HEAD", timeout=10).stdout.strip()
        if pinned:
            _set_check("code_clone", "ok", f"{repo_dir} at {label}")
        else:
            _set_check("code_clone", "warn", f"{repo_dir} at origin/main {sha}: no build-info "
                       "sha to pin it to, so it may be ahead of what is deployed")
    _install_transcript_core(repo_dir)
    return True


def _expose_repo_package(
    repo_dir: pathlib.Path, name: str, purpose: str, *, parent: str = "packages", folder: str = ""
) -> None:
    """Put one in-repo package on `sys.path`, straight from the freshly-cloned repo. `folder` is where the package
    sits, when that is not `<parent>/<name>`.

    Taken from the clone rather than an index so it is always the same commit as
    the rest of this deploy.

    It does not `uv pip install --system` (or `python3 -m pip`). Both are dead on
    this AMI, and silently so — the failure would be swallowed into
    one `warn:` line while every dependent feature turned itself off:

      * Ubuntu 24.04's system Python is PEP 668 externally-managed, so
        `uv pip install --system` REFUSES ("hint: Virtual environments were not
        considered due to the `--system` flag").
      * `python3 -m pip` does not exist — the AMI ships no pip, and cloud-init's
        apt list never adds python3-pip.

    With `canopy_transcript` not importable, every session turn would write no
    durable rows at all.

    `sys.path` rather than a venv or `--target` because these packages are
    stdlib-only BY CONTRACT — canopy_transcript declares `dependencies = []`
    with a comment explaining that this box has to resolve every dep it adds at
    boot, and canopy_acp depends on nothing but canopy_transcript. So there is
    nothing to resolve, and an installer is machinery in front of a path append.
    A package here that grows a third-party dependency needs a deliberate
    install strategy, and will announce itself as an ImportError in the named
    degradation below rather than failing quietly.

    Best-effort by design: every caller degrades to a named disabled feature if
    the import later fails, and the turn still runs and still finishes. A
    bootstrap step that could brick execution is worse than a missing feature.
    """
    pkg = repo_dir / (folder or f"{parent}/{name}")
    if not (pkg / name).is_dir():
        _log(f"warn: {pkg} not in the clone; {purpose} disabled")
        return
    entry = str(pkg)
    if entry not in sys.path:
        sys.path.insert(0, entry)
    _log(f"exposed {name} from {pkg}")


def _install_transcript_core(repo_dir: pathlib.Path) -> None:
    """The packages this runner imports off the clone.

    `canopy_acp` is exposed unconditionally rather than only when
    RUNNER_EXECUTOR=acp, so flipping the executor is an env change and a restart
    rather than a redeploy — the point of a switch you can actually use.
    """
    _expose_repo_packages(repo_dir)
    _executor().prepare()


def _expose_repo_packages(repo_dir: pathlib.Path) -> None:
    """Only the sys.path half of `_install_transcript_core` — cheap, no network,
    no install — so `main()` can run it before the startup credential probes."""
    _expose_repo_package(repo_dir, "canopy_transcript", "transcript rows")
    # canopy_acp lives beside the runner programs (runner/canopy_acp), not in
    # packages/ — looking for it there disabled the ACP executor on every boot.
    _expose_repo_package(repo_dir, "canopy_acp", "the ACP executor", parent="runner")
    # The SAME inbox reader the laptop runs, imported rather than reimplemented.
    # `canopy_runner.inbox` and `.inbox_due` are stdlib-only and its package
    # __init__ is a version string, so this costs nothing and — more to the point
    # — means the doorbell, the (thread, messageCount) idempotency key, the
    # own-reply skip and the CloudWatch alarm coalescing have ONE implementation
    # and one set of tests. A second copy of that logic would drift the way
    # `encode_project_dir` already has (three files, "keep the two in step").
    _expose_repo_package(repo_dir, "canopy_runner", "the shared inbox reader",
                         parent="runner")
    # Its error reports only: what it imports of the SDK needs nothing but the stdlib
    # (sdk/python/tests/test_stdlib_only.py), though the SDK as a whole has dependencies.
    _expose_repo_package(repo_dir, "canopy_sdk", "error reports", folder="sdk/python/src")


#: Turn id -> the live AcpAgent driving it, for the WS thread to reach into.
#:
#: A turn runs on a worker thread blocked inside `run_acp`'s pump; the cancel
#: control frame arrives on the WS thread and must reach that agent without
#: waiting for the pump. `AcpConnection._send` is lock-guarded, so a call from
#: another thread is safe by construction.
_ACP_LIVE: dict = {}
_ACP_LIVE_LOCK = threading.Lock()


def _acp_register(turn_id: str, agent) -> None:
    with _ACP_LIVE_LOCK:
        _ACP_LIVE[turn_id] = agent
    _note_acp_steering(agent)
    with _TURN_MEMORY_LOCK:
        watched = turn_id in _TURN_MEMORY
    if not watched:   # not under a relay (a confined turn): the adapter is this process's child
        _watch_turn_memory(turn_id, getattr(getattr(agent, "proc", None), "pid", 0) or 0)


# ── A follow-up delivered INTO a running turn (a "rider") ──────────────────
#
# canopy-web hands a box a queued message for a conversation whose turn the box is
# running now, claimed with `rides_turn_id` naming that turn (`routing_orders.may_ride`),
# but only a box that reports `midturn` on its heartbeat. Without it, a message sent
# to a busy session waited for the whole turn to end: a managing agent's "stop, the
# plan changed" was read two hours late. This box delivers the rider through the
# adapter's steering request (`AcpAgent.steer`): the model reads it at its next step,
# and the running turn's reply waits for it to be answered, so that reply carries
# both. canopy-web closes the rider with the turn it rode
# (`turn_close.close_riders`). A rider that could not be delivered is finished
# `failed` before anything reached the session; canopy-web then queues it again,
# marked so it waits for the running turn to end (`MIDTURN_FAILED`): late, never lost.

#: Reported on the heartbeat as `midturn` (`midturn_version`).
MIDTURN_VERSION = 1
#: How long the adapter gets to take a steer. It answers once the message is queued
#: for the model, not when the model has read it.
RIDER_STEER_TIMEOUT_SECONDS = 30
#: Whether this box's adapter takes `steer`, as the last one that started said in its
#: `initialize`. None until an adapter has started here.
_ACP_STEERING: bool | None = None


#: claude-agent-acp's steering request (`canopy_acp.client.STEER_METHOD`). Named here
#: too because the canopy_acp this daemon imported can be a start older than this file:
#: a new daemon imports it for the turns it adopts BEFORE its bootstrap moves the clone
#: to the deployed sha, so the module it holds is the previous deploy's until it restarts.
STEER_METHOD = "_session/steering"


def _keeping_initialize(agent):
    """`agent`, with its `initialize` result kept on it as `init_result` (which a
    canopy_acp older than steering does not keep), so `_note_acp_steering` can read it."""
    start = agent.start

    def start_and_keep():
        init = start()
        agent.init_result = init if isinstance(init, dict) else {}
        return init

    agent.start = start_and_keep
    return agent


def _advertises_steering(init: dict) -> bool:
    """The adapter's `initialize` result says it takes the steering request."""
    meta = (init or {}).get("_meta") or {}
    return bool(isinstance(meta, dict) and (meta.get("steering") or {}).get("supported"))


def _note_acp_steering(agent) -> None:
    """Remember whether the adapter that just started advertises steering. One attached
    after a restart did not initialize here: `_adopt_acp` gives it what its log says."""
    global _ACP_STEERING  # noqa: PLW0603 — one fact about this box, read by the heartbeat
    init = getattr(agent, "init_result", None)
    if init:
        _ACP_STEERING = _advertises_steering(init)


def _acp_steer(agent, text: str):
    """Send `text` into `agent`'s running turn: `AcpAgent.steer` where the imported
    canopy_acp has it, else the same request over its connection."""
    if hasattr(agent, "steer"):
        return agent.steer(text)
    return agent.conn.request(STEER_METHOD, {
        "sessionId": agent.session_id,
        "prompt": [{"type": "text", "text": text}],
        "_meta": {"steering": {"idleBehavior": "promptRequired"}},
    })


def midturn_version() -> int:
    """`midturn` for the heartbeat: MIDTURN_VERSION when this box can deliver a rider,
    else 0 and canopy-web never hands it one. Only turns on the ACP executor can take
    one (`claude -p` reads no input once started), only with an adapter that said it
    steers, and never on a sensitive-data box, whose every turn is confined (and a
    confined turn never rides: `may_ride`)."""
    ok = (_executor().name == AcpExecutor.name and not SENSITIVE_DATA_MODE
          and _ACP_STEERING is True)
    return MIDTURN_VERSION if ok else 0


def _rider_prompt(turn: dict) -> str:
    """What the model reads: the message, after one line naming who sent it. The
    running turn's caller envelope is its own asker's, so the sender is said here.
    canopy-web takes this line off again to match the transcript's row to its send
    (`apps/canopy_sessions/authorship._RIDER_NOTE`): change the two together."""
    ini = turn.get("initiator") or {}
    person = ini.get("user") or ini.get("contact") or {}
    who = " ".join(x for x in (person.get("name") or "",
                               f"<{person['email']}>" if person.get("email") else "") if x)
    who = who or str(ini.get("agent") or "") or "someone in this conversation"
    return (f"[canopy] A message from {who}, sent into this conversation while you were "
            f"working. Take it into account now:\n\n{turn.get('prompt', '')}")


def _rider_refusal(turn: dict, agent) -> str:
    """Why `turn` cannot ride its running turn on this box, or ""."""
    if agent is None:
        return "its running turn is not running on this box's ACP executor"
    if not (hasattr(agent, "steer") or hasattr(agent, "conn")) or not getattr(agent, "session_id", ""):
        return "the running turn's session cannot take a follow-up"
    if any(r.get("id") for r in (turn.get("origin_ref") or {}).get("attachments") or []):
        # Attachments are fetched into a turn's own directory as it starts.
        return "it carries attachments"
    return ""


def deliver_rider(turn: dict) -> bool:
    """Deliver a claimed rider into its running turn. True if it was delivered.

    Never raises. A rider not delivered is finished `failed` with nothing reported
    as typed, which canopy-web reads as "run it when the turn ends"."""
    turn_id = str(turn["id"])
    host = str(turn.get("rides_turn_id") or "")
    agent = _acp_agent_for(host)
    reason = _rider_refusal(turn, agent)
    if not reason:
        try:
            outcome = (_acp_steer(agent, _rider_prompt(turn))
                       .result(timeout=RIDER_STEER_TIMEOUT_SECONDS) or {}).get("outcome")
        except Exception as exc:  # noqa: BLE001 — any failure leaves the message for later
            outcome, reason = None, f"the adapter did not take it ({str(exc)[:160]})"
        if outcome != "injected" and not reason:
            reason = "the running turn had just ended"
    if reason:
        _log(f"rider {turn_id[:8]} not delivered into turn {host[:8]}: {reason}")
        _post_finish(turn_id, {"status": "failed",
                               "result_note": f"Not delivered mid-turn ({reason}); it runs "
                                              "when the running turn ends."})
        return False
    _log(f"rider {turn_id[:8]} delivered into turn {host[:8]} {_provenance_brief(turn)}")
    with _STOP_LOCK:
        session = _TURN_SESSIONS.get(host, "")
    _api("POST", f"/turns/{turn_id}/start", {"session_id": session})
    _api("POST", f"/turns/{turn_id}/events", {"events": [{"kind": "status", "payload": {
        "status": "delivered_midturn", "rides_turn": host}}]})
    return True


def _take_rider(turn: dict) -> bool:
    """A claimed turn that rides a running one is delivered here, on its own thread
    (the steer waits on the adapter), and takes no turn slot. False for any other turn."""
    if not turn.get("rides_turn_id"):
        return False
    threading.Thread(target=deliver_rider, args=(turn,), daemon=True,
                     name=f"rider-{str(turn['id'])[:8]}").start()
    return True


#: Limits that stop a box starting a turn, and not a message for one it already runs.
RIDER_OK_REASONS = frozenset({"turn_cap", "memory", "disk"})


def _claim_rider(runner_id: str, reason: str) -> bool:
    """On a box that may not start a turn now (`reason`, from `claim_gate`): take a message
    for a conversation it is already running, if there is one, and deliver it. It starts no
    process and takes no slot, so a full box need not keep a person's message waiting.
    Over REST from both loops: a canopy-web without the route answers 404."""
    if reason not in RIDER_OK_REASONS or not midturn_version() or not _in_flight_ids():
        return False
    paused = backed_off_slugs()
    status, turn = _api("POST", f"/runners/{runner_id}/claim-riders"
                        + (f"?paused={','.join(paused)}" if paused else ""), quiet=True)
    if status != 200 or not turn:
        return False
    _log(f"claimed turn {turn['id'][:8]} target={turn.get('target')} (rider, box at its "
         f"{reason} limit) {_provenance_brief(turn)}")
    return _take_rider(turn)


def _acp_unregister(turn_id: str) -> None:
    with _ACP_LIVE_LOCK:
        _ACP_LIVE.pop(turn_id, None)


def _acp_agent_for(turn_id: str):
    with _ACP_LIVE_LOCK:
        return _ACP_LIVE.get(turn_id)


def stop_turn(turn_id: str) -> bool:
    """`session/cancel` — the Escape equivalent. Verified on cloud-ec2-1:
    stopReason `cancelled`, same second."""
    agent = _acp_agent_for(turn_id)
    if agent is None:
        return False
    try:
        agent.cancel()
        return True
    except Exception as exc:  # noqa: BLE001
        _log(f"stop turn={turn_id[:8]} failed: {exc}")
        return False


# ── A person's stop ─────────────────────────────────────────────────────────
#
# canopy-web asks a runner to stop a turn three ways: a `cancel` frame
# (turn-shaped), a `session_interrupt` frame (session-shaped) and — the durable
# one — `cancel_turn_ids` on every heartbeat reply. The WS loop must branch on
# both frames and read the reply, or `stop_turn` is never called and a stopped
# turn keeps running.
#
# All three land on `request_stop`, from whichever thread heard them (the
# WS thread, the REST loop, a turn's lease renewer). It must never block: it
# records the stop, signals the executor, and returns. The turn's own worker
# notices on its way out and finishes it CANCELLED.

#: Turn ids a person asked to stop, and when the stop first arrived.
_STOP_REQUESTED: dict[str, float] = {}
_STOP_LOCK = threading.Lock()
#: Turn id -> the live `claude -p` process (the cli executor's handle).
_CLI_PROCS: dict = {}
#: Turn id -> the CLI session id it drives, for a session-shaped stop.
_TURN_SESSIONS: dict[str, str] = {}
#: A stop re-delivered this long after the first one escalates: SIGTERM for
#: `claude -p` (SIGKILL at twice this), closing the adapter for ACP. Every
#: heartbeat re-delivers a stop the server still sees running, so this is reached
#: only by a turn that ignored the polite one.
STOP_ESCALATE_SECONDS = float(os.environ.get("STOP_ESCALATE_SECONDS", "30"))


def stop_requested(turn_id: str) -> bool:
    with _STOP_LOCK:
        return turn_id in _STOP_REQUESTED


def _clear_stop(turn_id: str) -> None:
    with _STOP_LOCK:
        _STOP_REQUESTED.pop(turn_id, None)
        _CLI_PROCS.pop(turn_id, None)
        _TURN_SESSIONS.pop(turn_id, None)


def _register_cli_proc(turn_id: str, proc) -> None:
    """Make a `claude -p` process stoppable — and stop it at once if the stop
    beat the spawn (it arrived while the worktree was still being prepared)."""
    with _STOP_LOCK:
        _CLI_PROCS[turn_id] = proc
        early = turn_id in _STOP_REQUESTED
    if early:
        _signal_cli(turn_id, proc, waited=0.0, first=True)


def _signal_cli(turn_id: str, proc, *, waited: float, first: bool) -> bool:
    """Stop `claude -p` in three steps, by how long the stop has been ignored.

    SIGINT first, once: the CLI ends the turn and still writes its `result`
    (text, cost, permission denials) and closes the transcript for the next
    `--resume`. SIGTERM leaves the turn unfinished with no result, so it is only
    the second step; SIGKILL is the last. Docs: code.claude.com/docs/en/headless
    ("Stop a run with SIGTERM"); audit finding 3.
    """
    try:
        if proc.poll() is not None:
            return False
        if waited >= 2 * STOP_ESCALATE_SECONDS:
            proc.kill()
        elif waited >= STOP_ESCALATE_SECONDS:
            proc.terminate()
        elif first:
            proc.send_signal(signal.SIGINT)
        else:
            return False  # the SIGINT is out; give it time before escalating
        return True
    except Exception as exc:  # noqa: BLE001
        _log(f"stop turn={turn_id[:8]}: could not signal claude: {exc}")
        return False


def _close_acp_later(turn_id: str, agent) -> None:
    """Close an ACP agent that ignored `session/cancel` — on its own thread,
    because `close()` waits on the adapter and the caller may be the WS thread."""
    def _close():
        try:
            agent.close()
        except Exception as exc:  # noqa: BLE001
            _log(f"stop turn={turn_id[:8]}: could not close the ACP agent: {exc}")
    threading.Thread(target=_close, daemon=True, name=f"stop-{turn_id[:8]}").start()


def request_stop(turn_id: str, why: str = "") -> bool:
    """A person asked to stop this turn. True if it is running HERE.

    Idempotent and cheap, because it is called again on every heartbeat until
    the server sees the turn finish: the first call interrupts politely (ACP
    `session/cancel`, SIGINT to `claude -p`); one arriving STOP_ESCALATE_SECONDS
    later escalates (close the adapter, SIGTERM, then SIGKILL at twice that).
    Never raises, never blocks.
    """
    turn_id = str(turn_id or "")
    with _TURNS_LOCK:
        if turn_id not in _IN_FLIGHT:
            return False
    now = time.time()
    with _STOP_LOCK:
        first_at = _STOP_REQUESTED.setdefault(turn_id, now)
        # Every executor, not only this box's: one may hand a turn to another
        # (ACP without canopy_acp runs it as `claude -p`).
        held = [(ex, ex.live(turn_id)) for ex in _EXECUTORS.values()]
    escalate = now - first_at >= STOP_ESCALATE_SECONDS
    if first_at == now:
        _log(f"stop requested for turn {turn_id[:8]}" + (f" ({why})" if why else ""))
    for ex, handle in held:
        if handle is not None:
            ex.interrupt(turn_id, handle, escalate=escalate, waited=now - first_at)
    return True


def stop_session(session_key: str, why: str = "") -> list[str]:
    """A session-shaped stop: stop whichever in-flight turn drives that CLI
    session. Returns the turn ids it reached."""
    if not session_key:
        return []
    with _STOP_LOCK:
        hits = [tid for tid, sid in _TURN_SESSIONS.items() if sid == session_key]
    return [tid for tid in hits if request_stop(tid, why or "session stop")]


def _drain_session_interrupts(runner_id: str) -> int:
    """Carry out every session-shaped stop the server holds for this runner
    (`GET /session-interrupts`, the durable twin of the `session_interrupt` frame)
    and retire each by id. Returns how many reached a running turn. Never raises."""
    try:
        status, payload = _api("GET", f"/runners/{runner_id}/session-interrupts")
    except Exception as exc:  # noqa: BLE001 — the poll loop must survive
        _log(f"session interrupt poll failed: {exc}")
        return 0
    if status != 200 or not isinstance(payload, dict):
        return 0
    return _carry_out_interrupts(runner_id, payload.get("interrupts") or [])


def _carry_out_interrupts(runner_id: str, items: list) -> int:
    """Stop each session named in `items` (a `/session-interrupts` or `/sync` list)
    and retire its record. Returns how many reached a running turn."""
    reached = 0
    for item in items:
        sid, iid = item.get("session_id") or "", item.get("interrupt_id") or ""
        if not iid:
            continue
        hits = stop_session(str(item.get("session_key") or ""), "session interrupt")
        reached += bool(hits)
        try:
            _api("POST", f"/runners/{runner_id}/session-interrupt-result",
                 {"session_id": sid, "interrupt_id": iid,
                  "outcome": "interrupted" if hits else "idle"})
        except Exception as exc:  # noqa: BLE001 — the server's TTL retires it anyway
            _log(f"session interrupt result failed: {exc}")
    return reached


def honour_stops(reply) -> None:
    """Act on `cancel_turn_ids` in a heartbeat reply (REST RunnerOut or WS ack)."""
    if not isinstance(reply, dict):
        return
    for tid in reply.get("cancel_turn_ids") or []:
        request_stop(str(tid), "heartbeat")


#: The adapter's binary and package names. `find_adapter` in canopy_acp resolves
#: the binary off PATH first, so having it there is the whole success condition.
ACP_ADAPTER_BIN = "claude-agent-acp"
ACP_ADAPTER_PACKAGE = "@agentclientprotocol/claude-agent-acp"


def _clone_adapter_pin() -> str:
    """The ADAPTER_VERSION the synced clone pins, "" when it cannot be read."""
    path = pathlib.Path(RUNNER_SRC_DIR) / "runner" / "canopy_acp" / "canopy_acp" / "client.py"
    try:
        pin = _ADAPTER_PIN.search(path.read_text())
    except (OSError, UnicodeDecodeError):
        return ""
    return pin.group(1) if pin else ""


def _install_acp_adapter() -> None:
    """Put the Node ACP adapter on PATH, if it is not already there.

    Skipped entirely unless RUNNER_EXECUTOR=acp: it costs an npm install and a
    Node dependency on every boot, and the `claude -p` path needs neither.
    `run_acp` falls back to `claude -p` when the adapter is missing, so a failure
    here degrades rather than breaks.

    Two things to get right, both also handled for `tsx` in
    bootstrap_agents.sh's `ensure_plugin_runtime`:

    * **A bare `npm install -g` cannot work here.** This runs as the SERVICE user
      (ubuntu), which cannot write /usr/lib/node_modules, so npm exits 243
      (EACCES). `$HOME/.local/bin` is already first on the unit's PATH
      (runner.cfn.yaml), so `--prefix "$HOME/.local"` installs somewhere the
      adapter is actually found.
    * **An adapter that is already there is not reinstalled.** One on PATH
      outside the prefix (e.g. /usr/bin/claude-agent-acp) is left alone, and
      one under the prefix is replaced only when it is not the pinned
      `ADAPTER_VERSION`. A warning that names the wrong outcome is worse than
      silence: it sends the next person debugging in the opposite direction.
    """
    if not isinstance(_executor(), AcpExecutor):
        return
    core = _acp_core()
    if core is None:
        _log("warn: canopy_acp unavailable; the ACP executor will fall back to claude -p")
        return
    # The install itself is canopy_acp's, shared with the laptop runner. A start that
    # adopted running turns imported canopy_acp BEFORE the clone was synced, so its pin
    # is the last version's: the synced clone's is the one to install.
    client = sys.modules[core.install_adapter.__module__]
    client.ADAPTER_VERSION = _clone_adapter_pin() or client.ADAPTER_VERSION
    prefix = pathlib.Path.home() / ".local"
    outcome = core.install_adapter(prefix)
    if outcome == "installed" or outcome.startswith("upgraded"):
        _log(f"{outcome}: {ACP_ADAPTER_PACKAGE}@{client.ADAPTER_VERSION} into {prefix}")
    elif outcome == "present":
        _log(f"ACP adapter already present ({shutil.which(ACP_ADAPTER_BIN) or prefix})")
    elif outcome == "no-node":
        _log("warn: node/npm not on PATH; the ACP executor will fall back to claude -p")
    else:
        _log(f"warn: could not install the ACP adapter ({outcome}); "
             "the ACP executor will fall back to claude -p")


#: The whole agent bootstrap (bootstrap_agents.sh) may take this long.
BOOTSTRAP_TIMEOUT_SECONDS = 900
#: How long the bootstrap waits for canopy-web to accept this box's token before it
#: goes ahead anyway (a refusal a person must fix — a revoked key — would otherwise
#: hold the box forever), and how often it asks meanwhile.
BOOTSTRAP_AUTH_WAIT_SECONDS = int(os.environ.get("BOOTSTRAP_AUTH_WAIT_SECONDS", "1800"))
BOOTSTRAP_AUTH_POLL_SECONDS = 30


def _signed_in() -> bool:
    """Does canopy-web accept this box's token right now? One cheap runner-protocol
    read (`_api` already retries a 401 once with a fresh runner token). Anything but
    a refusal — a network blip, a 5xx — is not a reason to hold the bootstrap."""
    if not _RUNNER_ID:
        return True
    status, _ = _api("GET", f"/runners/{_RUNNER_ID}/agents")
    return status not in (401, 403)


def _await_signed_in(why: str, *, max_wait: float | None = None,
                     poll: float | None = None) -> bool:
    """Block until canopy-web accepts this box's token, or `max_wait` passes. True
    when accepted. Logs once on entering the wait and once on leaving it."""
    max_wait = BOOTSTRAP_AUTH_WAIT_SECONDS if max_wait is None else max_wait
    poll = BOOTSTRAP_AUTH_POLL_SECONDS if poll is None else poll
    if _signed_in():
        return True
    _log(f"canopy-web refuses this box's token — waiting up to {int(max_wait // 60)} min "
         f"for it {why} (a device key waiting on approval, or a deploy in progress)")
    deadline = time.monotonic() + max_wait
    while not _stop and time.monotonic() < deadline:
        time.sleep(poll)
        if _signed_in():
            _log(f"canopy-web accepts this box's token — going on {why}")
            return True
    _log(f"canopy-web still refuses this box's token — going on {why} anyway")
    return False


def bootstrap_agent_fleet() -> None:
    """Clone/pull canopy-web to CANOPY_WEB_REPO_DIR and run its
    runner/ec2/bootstrap_agents.sh — the agent-fleet provisioning step
    (design spec §2). Runs once per service start, here in main(), and
    DELIBERATELY NOT from the systemd unit's ExecStartPre / cloud-init:

    bootstrap_agents.sh clones PRIVATE per-agent repos (needs the GITHUB_TOKEN
    this process just staged into the git credential store) and runs `canopy
    agent prepare` (needs the credential bundle fetch_and_stage_credential
    just put in os.environ). Neither exists until an operator has staged this
    runner's credential bundle via wire.sh — which can only happen AFTER the
    runner has paired and appeared in the fleet. An ExecStartPre fires on
    EVERY service start, including the very first one (no credential yet), so
    it would either wedge the unit waiting on a chicken-and-egg secret or
    silently skip cloning the private repos — this call site is the earliest
    point at which the credentials are guaranteed to exist.

    On a box that has bootstrapped before this runs BESIDE the claim loop
    (`start_bootstrap_beside_claims`), so a restart does not stop the box taking
    work; only a box's first pass holds its claims back.

    Best-effort end to end: a failure here (network hiccup, one agent's
    manifest broken) is logged loudly and the runner proceeds to claim turns
    anyway — whatever DID bootstrap clean (canopy-web itself, other agents,
    or just project/session turns with no agent clone at all) still works;
    see bootstrap_agents.sh step 5 for the same policy one level down.
    """
    global _BOOTSTRAPPED_AT, _HEALTH_SLOW_AT
    try:
        # Every agent's prepare reads its credentials and posts its report as this
        # box, so a bootstrap run while canopy-web refuses the box's token fails for
        # the WHOLE fleet at once (every agent's prepare inside the refused window).
        # Wait for a token canopy-web accepts first; and
        # if it was refused DURING the pass, run the pass again once it is back.
        _await_signed_in("before the agent bootstrap")
        _run_bootstrap()
        if not _signed_in():
            _log("canopy-web refused this box's token during the agent bootstrap — "
                 "every agent's prepare may have failed; re-running it once the token is "
                 "accepted again")
            _set_check("bootstrap", "warn", "canopy-web refused this box's token during the "
                       "agent bootstrap; waiting to re-run it")
            if _await_signed_in("to re-run the agent bootstrap"):
                _run_bootstrap()
        _github_readiness()
        _install_repo_worktree_shim()
        _guard_shared_clone(pathlib.Path(CANOPY_WEB_REPO_DIR))
        if secrets_off_disk():
            # The bootstrap above wrote no secret files; the ones an older runner
            # wrote are only a liability now (spec §4).
            remove_legacy_secret_files([s for s in _known_agent_slugs() if off_disk_proven(s)])
    finally:
        # Stamped however it went, except cut short by this daemon leaving: this is
        # "a bootstrap was ATTEMPTED at", which is what discharges a refresh request
        # and tells `--fleet-ready` and the next start this box has been set up. The
        # checks say how it went.
        if not _stop:
            _BOOTSTRAPPED_AT = time.time()
            # And on disk, for root's `--fleet-ready`: a fleet member is put in service
            # (or into its warm pool) only once every runner has bootstrapped this boot.
            try:
                BOOTSTRAPPED_MARKER.write_text(f"{_BOOTSTRAPPED_AT:.0f}\n")
            except OSError as exc:
                _log(f"could not write {BOOTSTRAPPED_MARKER}: {exc}")
        # The bootstrap may have installed a newer canopy CLI (the off-disk gate).
        _forget_cli_version()
        # Versions may have just moved (bootstrap updates Claude Code and the
        # canopy CLI): re-read them on the next beat rather than in 10 minutes.
        _HEALTH_SLOW_AT = 0.0


# -- taking turns while setting up -------------------------------------------------
# A restart is routine: canopy releases on every merge and a box behind the release
# refreshes, so a busy day restarts a box many times. Its tools, clones and plugins are
# all still on disk from the last pass, and the turns it adopts already run beside the
# new one, so a new turn can too. It waited out the whole pass only because `main()`
# ran the pass first: 1-2 minutes on a good day, 6 on a loaded box, while every status
# said it was claiming.
#
# So a box that has bootstrapped before starts claiming at once and runs the pass on a
# thread, at low priority so it does not slow the turns beside it. A box's FIRST pass
# still comes first: until it ends there is nothing to run a turn with. Claims are held
# only while what a starting turn needs is being replaced (`setting_up`).

#: Why this daemon may not claim yet, by who holds it. Empty once it may.
_CLAIM_HOLDS: dict[str, str] = {}
#: `SETUP_HOLD_FILE`'s form for one agent: only that agent's turns wait.
AGENT_HOLD_PREFIX = "agent:"
#: Clear while a pass runs beside the claim loop.
_BOOTSTRAP_DONE = threading.Event()
_BOOTSTRAP_DONE.set()
#: True once this daemon's pass runs beside the claim loop (`_run_bootstrap`'s priority).
_BOOTSTRAP_BESIDE = False
#: The running bootstrap script, which must not outlive this daemon (`stop_bootstrap`).
_BOOTSTRAP_PROC: dict = {"proc": None}


def _hold_claims(key: str, why: str) -> None:
    _CLAIM_HOLDS[key] = why


def _release_claims(key: str) -> None:
    _CLAIM_HOLDS.pop(key, None)


def _setup_hold_file() -> str:
    """What bootstrap_agents.sh says it is replacing ("" = nothing, or a stale file)."""
    try:
        if time.time() - SETUP_HOLD_FILE.stat().st_mtime > SETUP_HOLD_MAX_SECONDS:
            return ""
        return SETUP_HOLD_FILE.read_text().strip()
    except OSError:
        return ""


def setting_up() -> str:
    """Why this box is not asking for work just now, in words a status can repeat;
    "" when setup is not what stops it. One agent's prepare is not a reason: the box
    still claims every other agent's turns."""
    for why in list(_CLAIM_HOLDS.values()):
        return why
    hold = _setup_hold_file()
    if hold and not hold.startswith(AGENT_HOLD_PREFIX):
        return "installing updated tools"
    return ""


def bootstrap_running() -> bool:
    return not _BOOTSTRAP_DONE.is_set()


def may_bootstrap_beside_claims() -> bool:
    """Has this box been set up, so a turn can start before this pass ends? The marker
    says a pass finished on this box, however it went; one that failed leaves the box
    claiming with what it has, as it always has. `BOOTSTRAP_BESIDE_CLAIMS=0` goes back
    to the pass first."""
    return os.environ.get("BOOTSTRAP_BESIDE_CLAIMS", "1") != "0" and BOOTSTRAPPED_MARKER.is_file()


def start_bootstrap_beside_claims(enrollment: threading.Thread) -> threading.Thread:
    """The slow half of a restart, on its own thread: the credential probes, waiting on
    the device key, and the pass. The probes can go here because a credential not yet
    asked counts as one that may work (`_credential_readiness`), and before the pass
    because it may be replacing the CLI they run."""
    global _BOOTSTRAP_BESIDE
    _BOOTSTRAP_BESIDE = True
    _BOOTSTRAP_DONE.clear()

    def _pass() -> None:
        try:
            _probe_all()
            enrollment.join(timeout=60)
            if not _stop:
                bootstrap_agent_fleet()
                _claude_cli_check()  # the bootstrap may have just updated it
        except Exception as exc:  # noqa: BLE001 — never takes the claim loop with it
            _log(f"warn: the bootstrap beside the claim loop failed: {exc}")
            _set_check("bootstrap", "fail", f"the bootstrap failed: {exc}")
        finally:
            _BOOTSTRAP_DONE.set()

    thread = threading.Thread(target=_pass, daemon=True, name="bootstrap")
    thread.start()
    return thread


def stop_bootstrap() -> None:
    """A daemon that leaves takes its script with it. A handoff leaves the unit's cgroup
    running, so the script would go on beside the next daemon's own pass. Cutting one
    short mid-install is safe: the next daemon's pass starts at once and repairs it."""
    proc = _BOOTSTRAP_PROC["proc"]
    if proc is None or proc.poll() is not None:
        return
    _log("stopping the bootstrap this daemon started")
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except OSError as exc:
        _log(f"warn: could not stop the bootstrap: {exc}")


def _low_priority_prefix() -> list[str]:
    """Run a pass beside live turns at the back of the CPU and disk queues: `ionice`
    best-effort lowest, not idle, which a busy disk could starve for its whole timeout."""
    out = ["ionice", "-c", "2", "-n", "7"] if shutil.which("ionice") else []
    return out + (["nice", "-n", "10"] if shutil.which("nice") else [])


#: Where the auto-updater learns this runner keeps secrets off disk, so its
#: credentials pass runs `canopy agent prepare` the same way (no env files).
TURN_ENV_ROOT_MARKER = pathlib.Path(os.environ.get(
    "TURN_ENV_ROOT_MARKER", str(IN_FLIGHT_FILE.with_name("turn-env-root"))))


def _off_disk_env(env: dict) -> dict:
    """`env` for a child that prepares agents: with secrets off disk, the tmpfs root
    (`CANOPY_TURN_ENV_ROOT`) that makes `canopy agent prepare --runner` write no
    `~/.<slug>/.env`, `<clone>/.env` or `.gws-sa-key.json`. Records the root for the
    updater. Unchanged on the legacy path."""
    if not secrets_off_disk():
        try:
            TURN_ENV_ROOT_MARKER.unlink(missing_ok=True)
        except OSError:
            pass
        return env
    root = _turn_env_root()
    if root is None:
        return env
    try:
        TURN_ENV_ROOT_MARKER.parent.mkdir(parents=True, exist_ok=True)
        TURN_ENV_ROOT_MARKER.write_text(str(root) + "\n")
    except OSError:
        pass
    return {**env, "CANOPY_TURN_ENV_ROOT": str(root)}


def _canopy_cli() -> str:
    """The canopy CLI bootstrap installs with `uv tool` (~/.local/bin), even when the
    service's PATH does not carry that directory."""
    local = str(pathlib.Path.home() / ".local" / "bin")
    path = os.environ.get("PATH", "")
    return shutil.which("canopy", path=f"{path}:{local}" if path else local) or f"{local}/canopy"


def prepare_agent(slug: str, turn_env: dict | None = None) -> None:
    """Prepare ONE agent with `canopy agent prepare --runner` — the lazy path for an agent
    this box has never seen. Only that agent, not the fleet: a new agent's first turn waits
    for itself, not for every other agent's clone, plugins and Gmail check. Best-effort,
    like the fleet bootstrap; the agent's readiness report says what it could do.

    `turn_env` is the turn's own environment: its GitHub token goes to the CLI as
    CANOPY_TURN_GITHUB_TOKEN, which it uses for its own `git` calls only (cloning and
    pulling the agent's private plugin repos) and drops from its environment — so no
    other child it runs inherits it. `credentials/resolve` never hands the CLI that
    token."""
    env = _off_disk_env(dict(os.environ))
    for key in _GITHUB_ENV_KEYS:
        env.pop(key, None)
    token = str((turn_env or {}).get("GH_TOKEN") or "")
    if token:
        env[TURN_GITHUB_TOKEN_ENV] = token
    env.setdefault("AGENT_ROOT", AGENT_ROOT)
    # bootstrap_agents.sh and `canopy agent prepare --runner` read the agent
    # roster and credentials AS THIS BOX: hand them its own token, not a PAT.
    env["CANOPY_TOKEN"] = _bearer(min_life=900)
    try:
        rc, tail = _run_teed([_canopy_cli(), "agent", "prepare", "--runner", "--slug", slug],
                             env=env, timeout=900)
        _set_check(f"prepare.{slug}", "ok" if rc == 0 else "warn",
                   "" if rc == 0 else f"canopy agent prepare exited {rc}: " + " | ".join(tail))
    except Exception as exc:  # noqa: BLE001 — never block the claim loop
        _log(f"warn: canopy agent prepare {slug} did not run: {exc}")
        _set_check(f"prepare.{slug}", "fail", f"canopy agent prepare did not run: {exc}")


#: What `_ensure_agent_clone` runs, given the agent's slug. A name of its own so the
#: test loader can swap in a no-op: no test may start a real bootstrap (it clones
#: private repos).
_LAZY_BOOTSTRAPPER = prepare_agent


#: This box's runner id, once paired — for the few calls made outside a loop
#: that already carries it (the GitHub readiness check after a bootstrap).
_RUNNER_ID = ""


def _github_readiness() -> None:
    """Can each agent this box serves open a pull request? Asked of canopy-web,
    which checks the owner's token against GitHub right now — so a missing,
    expired or under-scoped grant turns a health check red at boot instead of
    surfacing as a 403 halfway through a turn. One check per agent."""
    if not _RUNNER_ID:
        return
    status, rows = _api("GET", f"/runners/{_RUNNER_ID}/github-readiness")
    if status != 200 or not isinstance(rows, list):
        _set_check("github", "warn", f"could not ask canopy-web about GitHub (HTTP {status})")
        return
    for row in rows:
        slug = row.get("agent_slug") or "?"
        _set_check(f"github.{slug}", row.get("status") or "warn", row.get("detail") or "")
        _log(f"github {slug}: {row.get('status')} — {row.get('detail')}")


def _run_teed(cmd: list[str], *, env: dict, timeout: float, keep: int = 4,
              on_start=None) -> tuple[int, list[str]]:
    """Run `cmd`, passing every output line through to our own stdout (so it
    still lands in `journalctl -u canopy-runner` exactly as before) while
    keeping the last `keep` non-empty lines for the health check. `cmd` leads its
    own process group; `on_start` is handed the process."""
    import collections

    tail: collections.deque = collections.deque(maxlen=keep)
    proc = subprocess.Popen(cmd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            text=True, errors="replace", start_new_session=True)
    if on_start is not None:
        on_start(proc)
    # A watchdog rather than a check per line: a bootstrap that hangs SILENTLY
    # never yields a line to check on.
    timed_out = threading.Event()

    def _kill() -> None:
        timed_out.set()
        # The group: a child left holding our stdout would keep the read below open.
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()

    watchdog = threading.Timer(timeout, _kill)
    watchdog.daemon = True
    watchdog.start()
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            sys.stdout.write(line)
            sys.stdout.flush()
            if line.strip():
                tail.append(line.strip()[:300])
        rc = proc.wait()
    finally:
        watchdog.cancel()
    if timed_out.is_set():
        tail.append(f"killed after {int(timeout)}s")
    else:
        _sweep_group(proc.pid, os.path.basename(str(cmd[0])))
    return rc, list(tail)


def ensure_updater_clone() -> bool:
    """Make sure CANOPY_WEB_REPO_DIR is a clone: the auto-updater reads
    update_runner.sh from it (`git show origin/main:...` in the cloud-init shim).

    The runner has its own clone (RUNNER_SRC_DIR), so nothing else creates this one:
    cloud-init only makes the empty directory, and a box without the clone would log
    "no update_runner.sh in /opt/canopy-web yet; skipping" on every tick and
    stay on its build-day code while looking current enough. Reported as
    the `updater_clone` check, so a box that cannot update says so."""
    repo = pathlib.Path(CANOPY_WEB_REPO_DIR)
    if (repo / ".git").is_dir() and not os.access(repo / ".git", os.W_OK):
        # Root's clone, read-only to this runner (a box with the shared toolchain points its
        # runners at it, `runner_env`): the box's updater moves it, and no runner keeps one.
        _set_check("updater_clone", "ok", f"{repo} (the box's, kept current by its updater)")
        return True
    if (repo / ".git").is_dir():
        # Move origin/main, which is what the shim runs (as root, on a box of
        # several runners): only refs/heads/main, by an explicit refspec. The
        # runner restarts on every update, so this keeps the updater current too.
        try:
            subprocess.run(["git", "-C", str(repo), "fetch", "--quiet", "origin", MAIN_REFSPEC],
                           check=True, timeout=120, capture_output=True)
        except Exception as exc:  # noqa: BLE001 — a stale updater beats no runner
            _log(f"warn: could not refresh origin/main in {repo}: {exc}")
        _set_check("updater_clone", "ok", f"{repo}")
        return True
    if repo.exists() and any(repo.iterdir()):
        _set_check("updater_clone", "fail",
                   f"{repo} is not a clone and not empty — the auto-updater cannot run")
        return False
    repo.parent.mkdir(parents=True, exist_ok=True)
    try:
        subprocess.run(["git", "clone", "--quiet", CANOPY_WEB_REPO_URL, str(repo)],
                       check=True, timeout=300)
    except Exception as exc:  # noqa: BLE001
        _log(f"warn: could not clone {CANOPY_WEB_REPO_URL} to {repo}: {exc}")
        _set_check("updater_clone", "fail", f"no clone at {repo} ({exc}); this box will not auto-update")
        return False
    _log(f"cloned {CANOPY_WEB_REPO_URL} to {repo} for the auto-updater")
    _set_check("updater_clone", "ok", f"{repo} (cloned)")
    return True


def _run_bootstrap() -> None:
    ensure_updater_clone()
    # A turn starting now imports its packages from this clone: not mid-checkout.
    _hold_claims("code", "updating its code")
    try:
        synced = sync_runner_src()
    finally:
        _release_claims("code")
    _report_errors(_RUNNER_ID)
    if not synced:
        _set_check("bootstrap", "fail", f"no runner clone at {RUNNER_SRC_DIR}; agent bootstrap skipped")
        return
    script = pathlib.Path(RUNNER_SRC_DIR) / "runner" / "ec2" / "bootstrap_agents.sh"
    if not script.exists():
        _log(f"warn: {script} not found — skipping agent bootstrap")
        _set_check("bootstrap", "fail", f"{script} not found")
        return
    env = _off_disk_env(dict(os.environ))
    env.setdefault("AGENT_ROOT", AGENT_ROOT)
    # The roster read and every `canopy agent prepare` it runs act AS THIS BOX, as
    # prepare_agent's do — including each agent's readiness report, a WRITE that
    # canopy does not retry as the box. Inheriting os.environ would hand them
    # runner.env's PAT; once revoked, the roster comes back empty and every
    # report 401s. The child cannot renew the token, so it gets one that outlives it.
    bearer = _bearer(min_life=BOOTSTRAP_TIMEOUT_SECONDS)
    if bearer:
        env["CANOPY_TOKEN"] = bearer
    env["CANOPY_SETUP_HOLD_FILE"] = str(SETUP_HOLD_FILE)
    cmd = [*(_low_priority_prefix() if _BOOTSTRAP_BESIDE else []), "bash", str(script)]
    _log(f"running {script}")
    try:
        rc, tail = _run_teed(cmd, env=env, timeout=BOOTSTRAP_TIMEOUT_SECONDS,
                             on_start=lambda proc: _BOOTSTRAP_PROC.update(proc=proc))
        _log(f"bootstrap_agents.sh exited {rc}")
        # The last lines carry the reason. "exited 1" alone sends someone
        # to journald (e.g. `line 1024: ace: unbound variable`), which
        # is the trip this check exists to save.
        _set_check("bootstrap", *(("ok", "") if rc == 0 else
                   ("fail", f"bootstrap_agents.sh exited {rc}: " + " | ".join(tail))))
    except Exception as exc:
        _log(f"warn: bootstrap_agents.sh failed to run: {exc}")
        _set_check("bootstrap", "fail", f"bootstrap_agents.sh did not run: {exc}")


# ── Claude credential cascade ───────────────────────────────────────────────
# Ordered as a person set it on canopy-web; the box uses the first that works.
# Stepping onto an API key notifies a human (it bills per token).
# Each entry is (label, env_var, value). The two auth env vars are MUTUALLY
# EXCLUSIVE: claude prefers CLAUDE_CODE_OAUTH_TOKEN when both are set, so
# selecting a credential must CLEAR the other or the API key can never take over.
_CLAUDE_CREDS: list[tuple[str, str, str]] = []
_CLAUDE_CRED_I = 0
_CLAUDE_CRED_RUNNER_ID = ""   # set at staging; lets an exhausted cascade re-read
_CLAUDE_AUTH_VARS = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY")

#: The box's OWN full Claude login — `claude auth login`, kept in the CLI's
#: credentials file on this box. It is the only kind of login that carries the
#: claude.ai connectors (Claude Docs and the rest): a setup-token is
#: inference-only by design (the CLI says so — "Long-lived tokens … are limited
#: to inference-only"), so a turn running on one cannot see a connector at all,
#: however the doc is shared. In `claude` 2.1.300 the
#: connector loader refuses with "Missing user:mcp_servers scope".
#:
#: It is NOT a value in the bundle. The entry carries no env var; selecting it
#: CLEARS both auth vars, so the CLI falls through to its stored login. Its
#: refresh token rotates on every refresh, so it lives on exactly this box and
#: never travels to canopy-web — a copied rotating token breaks both copies.
BOX_LOGIN_LABEL = "box-login"
_BOX_LOGIN_SCOPE = "user:mcp_servers"


#: A box holds as many full logins as a person adds on its credentials page,
#: each in ITS OWN config directory: the CLI keeps one login per directory, and
#: turns run concurrently, so swapping one credentials file in and out would hand
#: a running turn's refresh to the wrong account. `default` is the CLI's own
#: directory (where the one login lived before there was a list); every other
#: login is `~/.claude-logins/<key>`, with everything but its credentials and
#: state symlinked back to the default directory, so transcripts, plugins and
#: settings stay in one place whichever login a turn ran on.
DEFAULT_LOGIN = "default"
#: The CLI's own config dir as this process found it — the default login's home.
#: Captured once: selecting a login rewrites CLAUDE_CONFIG_DIR in this process.
_BASE_CONFIG_DIR = os.environ.get("CLAUDE_CONFIG_DIR", "")
_LOGINS_ROOT = pathlib.Path(
    os.environ.get("CLAUDE_LOGINS_ROOT") or (pathlib.Path.home() / ".claude-logins"))
#: Written once canopy-web holds the default login in its list. After that, the
#: default login missing from the list means a person REMOVED it — before, it
#: means the list has not heard of it yet.
_DEFAULT_ADOPTED_MARKER = ".default-adopted"
_LOGIN_KEY_RE = re.compile(r"^[a-z0-9]{1,32}$")
#: Not ours to link into a login's directory: its own login and its own state.
_LOGIN_PRIVATE = (".credentials.json", ".claude.json")


def _login_dir(key: str = DEFAULT_LOGIN) -> pathlib.Path:
    if key == DEFAULT_LOGIN:
        return pathlib.Path(_BASE_CONFIG_DIR) if _BASE_CONFIG_DIR else pathlib.Path.home() / ".claude"
    return _LOGINS_ROOT / key


def _login_config_env(key: str = DEFAULT_LOGIN) -> str:
    """CLAUDE_CONFIG_DIR for a login; "" means unset (the CLI's own default,
    whose state file sits BESIDE ~/.claude, not in it)."""
    return _BASE_CONFIG_DIR if key == DEFAULT_LOGIN else str(_login_dir(key))


def _login_label(key: str) -> str:
    return BOX_LOGIN_LABEL if key == DEFAULT_LOGIN else f"{BOX_LOGIN_LABEL}:{key}"


def _is_login(label: str) -> bool:
    return label == BOX_LOGIN_LABEL or label.startswith(BOX_LOGIN_LABEL + ":")


#: The cascade label of each kind in canopy-web's credential list (`cascade`):
#: `box-login[:<key>]`, `token:<key>`, `api-key:<key>`. A probe is reported
#: under its label, which is how the credentials page finds each entry's.
TOKEN_LABEL = "token"
_LIST_KINDS = {"token": (TOKEN_LABEL, "CLAUDE_CODE_OAUTH_TOKEN"),
               "api_key": (ZDR_KEY_LABEL, "ANTHROPIC_API_KEY")}


def _is_api_key(label: str) -> bool:
    return label == ZDR_KEY_LABEL or label.startswith(ZDR_KEY_LABEL + ":")


def _login_key_of(label: str) -> str:
    return label.partition(":")[2] or DEFAULT_LOGIN


def _claude_credentials_file(key: str = DEFAULT_LOGIN) -> pathlib.Path:
    """Where the CLI keeps a stored login on Linux (no keychain on the box)."""
    return _login_dir(key) / ".credentials.json"


def _prepare_login_dir(key: str) -> pathlib.Path:
    """Make a login's directory: its own credentials and state, the rest linked.

    Re-run on every reconcile, so something the default directory grows later (a
    new plugin cache) shows up in every login. `projects` is made first: it is
    where transcripts land, and a login that made its own would put a turn's
    transcript where nothing reads it.
    """
    d = _login_dir(key)
    if key == DEFAULT_LOGIN:
        return d
    base = _login_dir(DEFAULT_LOGIN)
    base.mkdir(parents=True, exist_ok=True)
    (base / "projects").mkdir(exist_ok=True)
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    for entry in base.iterdir():
        link = d / entry.name
        if entry.name in _LOGIN_PRIVATE or link.exists() or link.is_symlink():
            continue
        link.symlink_to(entry)
    state = d / ".claude.json"
    if not state.exists():
        # Onboarding, trust and MCP config carry over; whose login it is does not.
        try:
            data = json.loads(_claude_state_file().read_text())
        except (OSError, ValueError):
            data = {}
        if isinstance(data, dict):
            data.pop("oauthAccount", None)
        else:
            data = {}
        state.write_text(json.dumps(data))
        state.chmod(0o600)
    return d


def box_login_ready(path: pathlib.Path | None = None, *, key: str = DEFAULT_LOGIN) -> bool:
    """True when this box holds a full Claude login that carries the connectors.

    Both halves matter: a refresh token (so it survives its first hour) and the
    connector scope (an older or narrower login would sit first in the cascade
    and still not see Claude Docs, which is the only reason it is first).
    """
    try:
        data = json.loads((path or _claude_credentials_file(key)).read_text())
    except (OSError, ValueError):
        return False
    oauth = data.get("claudeAiOauth") if isinstance(data, dict) else None
    if not isinstance(oauth, dict) or not oauth.get("refreshToken"):
        return False
    return _BOX_LOGIN_SCOPE in (oauth.get("scopes") or [])


def _claude_state_file(key: str = DEFAULT_LOGIN) -> pathlib.Path:
    """The CLI's state file: `$CLAUDE_CONFIG_DIR/.claude.json`, else `~/.claude.json`
    (beside `~/.claude/`, not in it)."""
    root = _login_config_env(key)
    return pathlib.Path(root) / ".claude.json" if root else pathlib.Path.home() / ".claude.json"


def box_login_account(path: pathlib.Path | None = None, *, key: str = DEFAULT_LOGIN) -> str:
    """The account the box's own login belongs to, as `claude auth login` recorded it.

    This is what the credentials page shows on the sign-in row INSTEAD of a name
    an operator types: the box knows who it signed in as, and a hand-typed label
    is exactly how a row comes to say one account while holding another. Empty when the CLI has not recorded one.
    """
    try:
        data = json.loads((path or _claude_state_file(key)).read_text())
    except (OSError, ValueError):
        return ""
    acct = data.get("oauthAccount") if isinstance(data, dict) else None
    email = acct.get("emailAddress") if isinstance(acct, dict) else None
    return email.strip() if isinstance(email, str) else ""


def _default_adopted() -> bool:
    return (_LOGINS_ROOT / _DEFAULT_ADOPTED_MARKER).exists()


#: A token or API key whose value lives in a vault serving this runner
#: is read from there, with this box's own device key: `canopy vault runner-credentials` asks canopy-web for the
#: ciphertext and opens it here. What it opened is kept until the bundle changes or an
#: hour passes, so the five-minute bundle re-read is not a vault read (each is logged).
VAULT_REREAD_SECONDS = int(os.environ.get("VAULT_REREAD_SECONDS", "3600"))
#: A read that found a vault this box holds no key to is kept only this long: the
#: grant that gives it the key changes nothing in the bundle, so the hour above
#: would leave a new fleet's first member waiting an hour after its grant.
VAULT_SHUT_REREAD_SECONDS = int(os.environ.get("VAULT_SHUT_REREAD_SECONDS", "60"))
_VAULT_VALUES: dict = {"stamp": None, "at": 0.0, "values": {}, "shut": False}


def _run_vault_cli(runner_id: str) -> dict:
    """`canopy vault runner-credentials`, as this box: `{values, vault_layers}`. Raises
    with the CLI's own words when it cannot."""
    env = _child_safe_env()
    env.update(CANOPY_TOKEN=_bearer(min_life=300), **_cli_base_env())
    res = subprocess.run([_canopy_cli(), "vault", "runner-credentials", "--runner", runner_id,
                          "--print-json"], env=env, capture_output=True, text=True, timeout=120)
    lines = (res.stdout or "").strip().splitlines()
    doc = json.loads(lines[-1]) if res.returncode == 0 and lines else None
    if not isinstance(doc, dict) or not isinstance(doc.get("values"), dict):
        raise _cli_failure(res)
    return doc


def _vault_values(runner_id: str, stamp: tuple, now: float | None = None) -> dict:
    """The values this box opened from its vault: cached while `stamp` (the bundle's
    `updated_at` and the names it points at) is unchanged and younger than
    VAULT_REREAD_SECONDS (VAULT_SHUT_REREAD_SECONDS while a vault stayed shut); the
    last good ones when a read fails."""
    now = time.time() if now is None else now
    keep = VAULT_SHUT_REREAD_SECONDS if _VAULT_VALUES["shut"] else VAULT_REREAD_SECONDS
    if _VAULT_VALUES["stamp"] == stamp and now - _VAULT_VALUES["at"] < keep:
        return _VAULT_VALUES["values"]
    try:
        doc = _run_vault_cli(runner_id)
    except Exception as exc:  # noqa: BLE001 — a vault hiccup must not take the box down
        _set_check("claude.vault", "warn", f"could not open this runner's vault ({exc}); "
                   "using what it last opened")
        _log(f"warn: could not open this runner's vault ({exc})")
        return _VAULT_VALUES["values"]
    values = {str(k): str(v) for k, v in doc["values"].items()}
    shut = [layer for layer in doc.get("vault_layers") or []
            if isinstance(layer, dict) and not layer.get("opened")]
    _VAULT_VALUES.update(stamp=stamp, at=now, values=values, shut=bool(shut))
    if shut:
        # The CLI says WHY each did not open (no copy for the key this box signs in with, a
        # copy it could not decrypt, canopy-web's own diagnosis); "no copy, grant it" is only
        # one of those, and the runner's Vault diagnosis (`…/vault-diagnosis`) says which.
        why = "; ".join(f"{layer.get('vault')}: {str(layer.get('why') or 'not opened')[:200]}" for layer in shut)
        _set_check("claude.vault", "warn", f"{len(values)} credential(s) opened from the vault; could not open "
                   f"{why} — see the runner's vault diagnosis")
    else:
        _set_check("claude.vault", "ok", f"{len(values)} credential(s) opened from the vault")
    return values


#: Whether the runner's last bundle said it has a vault with a key (`vault_open`): a
#: token this box signs in is then sealed there rather than sent to canopy-web.
_VAULT_STATE: dict = {"open": False}
def _run_seal_cli(runner_id: str, values: dict) -> dict:
    """`canopy vault runner-seal`, as this box: the values go in on stdin, never argv."""
    env = _child_safe_env()
    env.update(CANOPY_TOKEN=_bearer(min_life=300), **_cli_base_env())
    res = subprocess.run([_canopy_cli(), "vault", "runner-seal", "--runner", runner_id],
                         input=json.dumps(values), env=env, capture_output=True, text=True, timeout=120)
    lines = (res.stdout or "").strip().splitlines()
    doc = json.loads(lines[-1]) if res.returncode == 0 and lines else None
    if not isinstance(doc, dict) or not isinstance(doc.get("names"), list):
        raise _cli_failure(res)
    return doc


def _seal_minted(runner_id: str, mint: dict, token: str, mint_id: str) -> None:
    """A setup-token this box just minted goes into the runner's vault — never to
    canopy-web — and the sign-in is reported only once it is there: name the entry (the
    sign-in's own, else a new key this box chooses), seal the token under it, then
    report it; canopy-web calls it done only if its vault holds the value. Anything that
    stops that reports a failed sign-in with why, so nobody is told a token works when
    it was never kept."""
    if not _VAULT_STATE["open"]:
        _log(f"mint {mint_id[:8]}: the runner has no vault this box can seal into — not kept")
        _api("POST", f"/runners/{runner_id}/mint/result", {"detail": NO_VAULT_COPY})
        return
    key = str(mint.get("login_key") or "") or secrets.token_hex(4)
    status, body = _api("POST", f"/runners/{runner_id}/mint/entry", {"vault_key": key})
    if status != 200:
        why = (body or {}).get("detail") if isinstance(body, dict) else ""
        _log(f"mint {mint_id[:8]}: canopy-web did not take the entry ({status}) — not kept")
        _api("POST", f"/runners/{runner_id}/mint/result",
             {"detail": f"canopy-web would not name an entry for the token ({why or status})"[:900]})
        return
    try:
        _run_seal_cli(runner_id, {f"{_VAULT_PREFIX['token']}{key}": token})
    except Exception as exc:  # noqa: BLE001 — say why, never claim success
        _log(f"mint {mint_id[:8]}: could not seal the new token ({exc}) — not kept")
        _api("POST", f"/runners/{runner_id}/mint/result", {
            "vault_key": key,
            "detail": f"the sign-in completed, but this box could not seal the token into its vault: {exc}"[:900]})
        return
    _api("POST", f"/runners/{runner_id}/mint/result", {"vault_key": key})
    _log(f"mint {mint_id[:8]}: signed in; new token sealed into the runner's vault "
         f"(format {token[:12]}…, {len(token)} chars)")
    if _reload_claude_credentials():
        _log("picked up the freshly minted credential")


#: What a sign-in says when this box cannot keep its token (canopy-web's NO_VAULT_COPY).
NO_VAULT_COPY = ("the sign-in completed, but this runner holds no copy of its vault's key, so it "
                 "could not keep the token — make the vault's key (or give this box its copy) on "
                 "the runner's Credentials tab, then sign in again")


#: The vault secret a list entry's value lives under, by kind (canopy-web's
#: `RunnerLogin.vault_secret_name`).
_VAULT_PREFIX = {"token": "claude-token:", "api_key": "anthropic-api-key:"}


def _with_vault_values(runner_id: str, cred):
    """`cred` with every cascade entry that names a vault secret given the value opened
    from the vault. An entry the vault did not open has no value, and the box moves on
    to the next credential — never a failed box."""
    if not isinstance(cred, dict) or not isinstance(cred.get("cascade"), list):
        return cred
    _VAULT_STATE["open"] = bool(cred.get("vault_open"))
    names = sorted({str(e.get("vault_secret")) for e in cred["cascade"]
                    if isinstance(e, dict) and e.get("vault_secret")})
    if not names:
        with _HEALTH_LOCK:
            _HEALTH.pop("claude.vault", None)
        return cred
    values = _vault_values(runner_id, (str(cred.get("updated_at") or ""), tuple(names)))
    return {**cred, "cascade": [
        {**e, "value": values[e["vault_secret"]]} if isinstance(e, dict) and e.get("vault_secret") in values
        else e for e in cred["cascade"]]}


def _cascade_from(cred: dict | None) -> list[tuple[str, str, str]]:
    """The ordered credential list, as a person set it on canopy-web (`cascade`):
    logins, tokens and API keys in any order. A login counts only once it is
    signed in on this box; a token or key only once its value came out of the vault.

    In sensitive-data mode, only API keys: no box login, no subscription."""
    if isinstance(cred, dict) and isinstance(cred.get("cascade"), list):
        return _cascade_from_list(cred)
    return []


def _cascade_from_list(cred: dict) -> list[tuple[str, str, str]]:
    out: list[tuple[str, str, str]] = []
    listed = [e for e in cred["cascade"] if isinstance(e, dict)]
    # The CLI's own login, signed in before there was a list: first, where it
    # always sat, until the list adopts it.
    if (not SENSITIVE_DATA_MODE and not _default_adopted()
            and not any(e.get("kind") == "login" and e.get("key") == DEFAULT_LOGIN for e in listed)
            and box_login_ready()):
        out.append((_login_label(DEFAULT_LOGIN), "CLAUDE_CONFIG_DIR", _login_config_env()))
    for e in listed:
        kind, key, value = e.get("kind"), str(e.get("key") or ""), str(e.get("value") or "")
        if kind == "login":
            if (not SENSITIVE_DATA_MODE and (key == DEFAULT_LOGIN or _LOGIN_KEY_RE.match(key))
                    and box_login_ready(key=key)):
                out.append((_login_label(key), "CLAUDE_CONFIG_DIR", _login_config_env(key)))
        elif kind in _LIST_KINDS and value and (kind == "api_key" or not SENSITIVE_DATA_MODE):
            prefix, var = _LIST_KINDS[kind]
            out.append((f"{prefix}:{key}", var, value))
    return out


def _adopt_box_login() -> bool:
    """Put a freshly signed-in DEFAULT login at the head of the live cascade
    (an older canopy-web, which has no list to re-read it from). Never in sensitive-data mode."""
    if SENSITIVE_DATA_MODE or not box_login_ready():
        return False
    if not any(c[0] == BOX_LOGIN_LABEL for c in _CLAUDE_CREDS):
        _CLAUDE_CREDS.insert(0, (BOX_LOGIN_LABEL, "CLAUDE_CONFIG_DIR", _login_config_env()))
    _apply_claude_credential(0)
    _reprobe([BOX_LOGIN_LABEL])
    return True


#: What this box last told canopy-web about its logins, so an unchanged state
#: is not re-posted every re-read.
_LAST_LOGIN_REPORT: object = None
#: The login a sign-in is filling right now — never cleaned up mid-sign-in.
_MINT_LOGIN_KEY = ""


def _reconcile_logins(runner_id: str, cred: dict | None) -> None:
    """Make the box's logins match canopy-web's list, then say how they stand.

    A login a person removed is signed out here: its directory is deleted (the
    default login keeps its directory, which holds everything else, and loses
    only its credentials). Then the box reports which listed logins are signed
    in and as whom, which is all the credentials page knows about them.
    """
    global _LAST_LOGIN_REPORT
    if not isinstance(cred, dict) or "logins" not in cred:
        return  # an older canopy-web: no list to reconcile against
    listed = [str(lg.get("key", "")) for lg in cred.get("logins") or [] if isinstance(lg, dict)]
    listed = [k for k in listed if k == DEFAULT_LOGIN or _LOGIN_KEY_RE.match(k)]
    try:
        _LOGINS_ROOT.mkdir(parents=True, exist_ok=True, mode=0o700)
        marker = _LOGINS_ROOT / _DEFAULT_ADOPTED_MARKER
        if DEFAULT_LOGIN in listed:
            marker.touch()
        elif marker.exists() and _MINT_LOGIN_KEY != DEFAULT_LOGIN:
            creds = _claude_credentials_file(DEFAULT_LOGIN)
            if creds.exists():
                creds.unlink()
                _log("removed on canopy-web: signed the default login out of this box")
        for d in _LOGINS_ROOT.iterdir():
            if d.name.startswith(".") or d.name in listed or d.name == _MINT_LOGIN_KEY:
                continue
            if d.is_dir() and not d.is_symlink():
                shutil.rmtree(d, ignore_errors=True)
            else:
                d.unlink()
            _log(f"removed on canopy-web: signed login {d.name} out of this box")
        for k in listed:
            if k != DEFAULT_LOGIN and _login_dir(k).is_dir():
                _prepare_login_dir(k)
    except OSError as exc:
        _log(f"warn: could not reconcile this box's logins ({exc})")
    adopt = DEFAULT_LOGIN not in listed and not _default_adopted() and box_login_ready()
    report = {
        "adopt_default": adopt,
        "logins": [{"key": k, "signed_in": box_login_ready(key=k),
                    "account": box_login_account(key=k)}
                   for k in ([DEFAULT_LOGIN] if adopt else []) + listed],
    }
    if report == _LAST_LOGIN_REPORT:
        return
    try:
        status, _ = _api("POST", f"/runners/{runner_id}/logins/report", report)
    except Exception as exc:  # noqa: BLE001 — a report is never worth a turn
        _log(f"warn: could not report this box's logins ({exc})")
        return
    if status == 200:
        _LAST_LOGIN_REPORT = report
        if adopt:
            (_LOGINS_ROOT / _DEFAULT_ADOPTED_MARKER).touch()

#: A usage cap, matched by SHAPE rather than by phrase.
#:
#: Anthropic ships session (5-hour), daily and weekly caps and words each one a
#: little differently — "hit your session limit", "reached your weekly usage
#: limit" — and adds to the set over time. A list enumerating the
#: phrasings known would miss a new one, and a turn would re-queue repeatedly against the
#: same capped credential and report a bare failure. So match the shape a cap
#: message always has — a hit/reached verb, then "limit" close behind — and keep
#: an explicit list only for the phrasings that never say "limit".
_USAGE_CAP_RE = re.compile(
    r"\b(?:hit|reached)\b[^.\n]{0,40}?\blimits?\b"
    r"|\blimits?\s+reached\b",
    re.IGNORECASE,
)

_USAGE_CAP_MARKERS = (
    "out of usage",
    "rate limit exceeded",
)

#: Substrings that mean an API key's account has run out of prepaid credit. Not a
#: cap: nothing resets it — a person adds credit (or replaces the key) — so the box
#: moves on and pauses like a cap, AND tells the runner's owner (`_notify_out_of_credit`).
_OUT_OF_CREDIT_MARKERS = (
    "credit balance is too low",
    "insufficient credit",
)

#: Substrings that mean "this credential is DEAD and a human must sign in".
#:
#: A cap and an expired token both stop the box, and the runner used to have a
#: name for only one of them. The difference is the whole point: a cap fixes
#: itself when the clock runs out, a subscription token never does. Read out of
#: the shipped `claude` binary; deliberately narrow, because turn text is AGENT
#: output and an agent that merely writes about `/login` must not mark the fleet
#: dead. Unlike the caps there is no shape to match here — these are fixed
#: sentences, not a family that grows a new adjective each release.
_AUTH_REQUIRED_MARKERS = (
    "not logged in",
    "please run /login",
    "auth token expired or invalid",
    "refresh token expired",
    "invalid api key",
    # The CLI's wording when its stored claude.ai login can no longer refresh.
    # Without this marker none of the above match: the box sends no auth-required
    # alert, the turn note never says "not signed in", and the only trace is a
    # bare "Authentication required".
    "oauth session expired",
)

#: The ACP executor's own failure note when the adapter refuses the session with
#: ACP's `auth_required` error. It is matched with the runner's prefix, never as
#: a bare phrase: "authentication required" is ordinary prose an agent writes
#: about any API, and that must not mark a box dead. The prefixed form is written
#: only by `_execute_once_acp`'s except branch, never by an agent (investigation 5).
_ACP_AUTH_REQUIRED_NOTE = "runner error (acp): authentication required"


def _is_usage_cap(text: str) -> bool:
    low = (text or "").lower()
    return bool(_USAGE_CAP_RE.search(low)) or any(m in low for m in _USAGE_CAP_MARKERS)


def _is_out_of_credit(text: str) -> bool:
    low = (text or "").lower()
    return any(m in low for m in _OUT_OF_CREDIT_MARKERS)


def _is_auth_required(text: str) -> bool:
    """True when the credential needs a human to sign in again.

    Checked ALONGSIDE `_is_usage_cap`, never instead of it — the two states are
    disjoint and want opposite responses (wait vs. fetch a person).
    """
    low = (text or "").lower()
    return (any(m in low for m in _AUTH_REQUIRED_MARKERS)
            or low.lstrip().startswith(_ACP_AUTH_REQUIRED_NOTE))


def _is_bare_acp_refusal(text: str) -> bool:
    """True when the only sign of a dead credential is ACP's bare `auth_required`.

    The ACP adapter answers it for a token that is out of usage as well as for one
    that is signed out, so on its own it does not say which (investigation 9). The
    CLI's own sentences (`_AUTH_REQUIRED_MARKERS`) do say, and win.
    """
    low = (text or "").lower()
    return (low.lstrip().startswith(_ACP_AUTH_REQUIRED_NOTE)
            and not any(m in low for m in _AUTH_REQUIRED_MARKERS))


#: The CLI's own error categories (an assistant message's `error`, a
#: `system/api_retry`'s `error`) that mean a person has to sign in again. Read
#: from the stream, not the text: an invalid setup-token ends its
#: turn with "Failed to authenticate. API Error: 401 OAuth access token is
#: invalid.", which no text marker matches, so the box would neither fail over nor
#: alert.
_DEAD_ERRORS = frozenset({"authentication_failed", "oauth_org_not_allowed",
                          "account_on_hold"})
#: The categories that mean the credential is out of usage until its reset.
_CAP_ERRORS = frozenset({"rate_limit"})
#: The categories that mean the credential's account is out of credit: no reset,
#: a person has to add credit (`_is_out_of_credit` is the text form).
_CREDIT_ERRORS = frozenset({"billing_error"})


def _credential_fault(evt: dict) -> tuple[str | None, float | None]:
    """What one stream-json event says about the credential that ran it:
    ("capped" | "dead" | "no_credit" | None, the cap's reset as epoch seconds or None).

    A `rate_limit_event` arrives on every turn, so only a `rejected` one counts.
    A `system/api_retry` counts only for a dead login: the CLI retries a rate
    limit or an overload on its own, and a retry that then succeeds is not a cap.
    """
    if not isinstance(evt, dict):
        return None, None
    etype, error = evt.get("type"), evt.get("error")
    if etype == "rate_limit_event":
        info = evt.get("rate_limit_info") or {}
        if isinstance(info, dict) and info.get("status") == "rejected":
            resets = info.get("resetsAt")
            ok_reset = isinstance(resets, (int, float)) and resets > 0
            return "capped", float(resets) if ok_reset else None
        return None, None
    if etype == "system" and evt.get("subtype") == "api_retry":
        return ("dead" if error in _DEAD_ERRORS else None), None
    if etype == "assistant":
        return _error_fault(error), None
    if etype == "result" and evt.get("is_error") and evt.get("api_error_status") == 401:
        return "dead", None
    return None, None


def _transcript_fault(cwd, session_id: str, since: float) -> str | None:
    """What the API said about the credential, if the turn that started at
    `since` ENDED on Claude Code's own API-error record in its transcript
    (`isApiErrorMessage`, `error: "authentication_failed"`/`"rate_limit"`/
    `"billing_error"`): the structured fault an ACP turn's adapter does not pass
    on. None when the turn's last record is anything else, or it wrote none."""
    ct = _transcript_core()
    if ct is None or not session_id or cwd is None:
        return None
    try:
        path = ct.resolve_cli_transcript(cwd, session_id, claude_home=CLAUDE_PROJECTS_HOME)
        records = ct.read_tail_records(path) if path is not None else []
    except Exception:  # noqa: BLE001 — a read that fails knows nothing
        return None
    for rec in reversed(records):
        if not isinstance(rec, dict) or rec.get("isSidechain") or rec.get("type") in (
                "system", "queue-operation", "summary"):
            continue
        if _record_epoch(rec) < since - 1:
            return None  # an earlier turn's ending, not this one's
        if rec.get("type") != "assistant" or not rec.get("isApiErrorMessage"):
            return None
        fault = _error_fault(rec.get("error"))
        if fault is None:
            text = " ".join(b.get("text", "") for b in ((rec.get("message") or {}).get("content") or [])
                            if isinstance(b, dict) and isinstance(b.get("text"), str))
            fault = ("no_credit" if _is_out_of_credit(text) else "capped" if _is_usage_cap(text)
                     else "dead" if _is_auth_required(text) else None)
        return fault
    return None


def _record_epoch(rec: dict) -> float:
    """A transcript record's timestamp as epoch seconds; 0 when it has none."""
    try:
        return datetime.datetime.fromisoformat(
            str(rec.get("timestamp") or "").replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


def _error_fault(error) -> str | None:
    """The fault one of the CLI's error categories names — the `error` of an
    assistant event in the stream, or of an `isApiErrorMessage` transcript record."""
    if error in _DEAD_ERRORS:
        return "dead"
    if error in _CAP_ERRORS:
        return "capped"
    if error in _CREDIT_ERRORS:
        return "no_credit"
    return None


#: turn id -> "capped" | "dead" | "no_credit", what the CLI itself said about a
#: failed turn's credential. Popped by `execute_prompt`, which falls back to the
#: text matchers only when a turn left nothing here.
_CREDENTIAL_FAULT: dict[str, str] = {}

#: turn id -> the reset (epoch s) the ACP adapter reported in `_claude/rateLimit`
#: meta, or the `claude -p` stream in a rejected `rate_limit_event`. Exact where
#: the text form is a parse; popped by `execute_prompt`.
_CAP_RESET_HINT: dict[str, float] = {}

#: How long to park when no cap named a reset we could read. Short on purpose: a
#: box parked too long is idle for nothing, one parked too briefly just caps again
#: on its next turn and re-parks — with, by then, a message we may be able to read.
CAP_PAUSE_FALLBACK_SECONDS = 30 * 60


def _cap_reset_epoch(text: str) -> float | None:
    """The reset a cap message names, as epoch seconds — or None. The parser lives
    in canopy_transcript (shared with the laptop runner); without it this box
    still parks, for the fallback window."""
    core = _transcript_core()
    if core is None:
        return None
    try:
        from canopy_transcript.usage_limit import reset_at  # noqa: PLC0415
        when = reset_at(text)
    except Exception:  # noqa: BLE001 — a misread reset must not fail the turn
        return None
    return when.timestamp() if when else None


def _park_until_cap_resets(resets: list[float], text: str, turn_id: str,
                           why: str = "Claude usage cap") -> str:
    """Every credential on this box is capped: pause the runner on canopy-web and
    schedule the unpause for the EARLIEST reset among them — the first moment any
    login can work again. Routing then sends this box's work elsewhere instead of
    feeding turns into the wall. Returns the reset as text for the turn's note.

    The cascade goes back to the primary: when the pause lifts, the login that
    capped first is the likeliest to have reset, and starting from the last one
    would only rediscover its cap.
    """
    until = min(resets) if resets else time.time() + CAP_PAUSE_FALLBACK_SECONDS
    stamp = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(until))
    first = next((ln.strip() for ln in (text or "").splitlines() if _is_usage_cap(ln)), "")
    note = (f"{SELF_PAUSE_PREFIX}{why} — resumes {stamp}"
            + ("" if resets else " (reset unreadable; retrying then)")
            + (f": {first}" if first else ""))[:200]
    if _RUNNER_ID:
        try:
            status, _ = _api("POST", f"/runners/{_RUNNER_ID}/pause",
                             {"note": note, "until": stamp})
            if status == 200:
                _SELF_PAUSED["set"] = True
                _log(f"turn {turn_id[:8]}: every credential capped — paused until {stamp}")
            else:
                _log(f"warn: pausing for the usage cap returned {status}")
        except Exception as exc:  # noqa: BLE001 — the turn's failure still reports
            _log(f"warn: could not pause for the usage cap ({exc})")
    if _CLAUDE_CREDS:
        _apply_claude_credential(0)
    return stamp


def _claude_cred_label() -> str:
    if _CLAUDE_CRED_I < len(_CLAUDE_CREDS):
        return _CLAUDE_CREDS[_CLAUDE_CRED_I][0]
    return "none"


#: The API key this process last told a human it is billing on ("" = none in use),
#: so re-applying the same key (every re-read, every park) does not tell them again.
_API_KEY_NOTICE = {"label": ""}


def _apply_claude_credential(index: int, *, turn_id: str = "") -> None:
    """Point the environment at credential `index`, clearing the other auth var.

    Landing on an API key tells a human, because it bills per token — wherever
    it sits in the list. A key a person put first, or one that is first because
    the logins above it are not signed in, bills from the first turn. Not on a
    sensitive-data box, which runs on keys by design."""
    global _CLAUDE_CRED_I
    _CLAUDE_CRED_I = index
    label, var, value = _CLAUDE_CREDS[index]
    for other in _CLAUDE_AUTH_VARS:
        os.environ.pop(other, None)
    # Every entry starts from the CLI's own directory; a login entry then points
    # it at that login's. "" is the default directory, which means UNSET.
    if _BASE_CONFIG_DIR:
        os.environ["CLAUDE_CONFIG_DIR"] = _BASE_CONFIG_DIR
    else:
        os.environ.pop("CLAUDE_CONFIG_DIR", None)
    if var and value:
        os.environ[var] = value
    _log(f"claude credential: using {label} ({var or 'the stored login on this box'})")
    if var != "ANTHROPIC_API_KEY":
        _API_KEY_NOTICE["label"] = ""
    elif not SENSITIVE_DATA_MODE and _API_KEY_NOTICE["label"] != label:
        _API_KEY_NOTICE["label"] = label
        _notify_api_key_fallback(label, turn_id)


# ── the credential probe ─────────────────────────────────────────────────────
# "Ready" cannot mean just "a value is stored": a box with one setup-token at its
# weekly cap would read ready while every turn it took failed as "not signed in".
# So each credential is asked one short question with
# no tools, and what it answers is what the runner page and readiness report.
#
# Probes spend real usage, so they run only when a credential is staged or
# changes, when a capped one's reset has passed, and when a turn's own failure is
# ambiguous (a bare ACP refusal). Never on a plain heartbeat.

#: How long one probe may take. A hung CLI gives `unknown`, which counts as
#: possibly-working: a probe must never be what keeps a box from serving.
PROBE_TIMEOUT_SECONDS = 90
PROBE_PROMPT = "Reply with OK"
#: Off switch for an operator (CLAUDE_PROBE=0): every probe answers `unknown`.
PROBE_ENABLED = _bool_env("CLAUDE_PROBE", True)
#: The latest probe per credential label: {label, status, detail, reset, at}.
_PROBES: dict[str, dict] = {}
_PROBES_LOCK = threading.Lock()


def _env_for_credential(entry: tuple[str, str, str]) -> dict:
    """The environment `_apply_claude_credential` would give this credential, as
    a COPY. Turns run concurrently, so a probe must never touch `os.environ`."""
    _label, var, value = entry
    env = _child_safe_env()
    for other in _CLAUDE_AUTH_VARS:
        env.pop(other, None)
    if _BASE_CONFIG_DIR:
        env["CLAUDE_CONFIG_DIR"] = _BASE_CONFIG_DIR
    else:
        env.pop("CLAUDE_CONFIG_DIR", None)
    if var and value:
        env[var] = value
    return env


def _credential_env(index: int) -> dict:
    return _env_for_credential(_CLAUDE_CREDS[index])


def _probe_entry(entry: tuple[str, str, str]) -> dict:
    """Ask one credential one question. Never raises."""
    label = entry[0]
    out = {"label": label, "status": "unknown", "detail": "", "reset": None, "at": time.time()}
    if not PROBE_ENABLED:
        out["detail"] = "probing is off on this box (CLAUDE_PROBE=0)"
        return out
    try:
        with tempfile.TemporaryDirectory(prefix="claude-probe-") as scratch:
            proc = subprocess.run(
                [CLAUDE_BIN, "-p", PROBE_PROMPT, "--output-format", "json", "--max-turns", "1"],
                cwd=scratch, env=_env_for_credential(entry), stdin=subprocess.DEVNULL,
                capture_output=True, text=True, timeout=PROBE_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        out["detail"] = f"no answer within {PROBE_TIMEOUT_SECONDS}s"
        return out
    except Exception as exc:  # noqa: BLE001 — a probe that cannot run is unknown
        out["detail"] = f"the probe could not run ({exc})"[:300]
        return out
    stdout, stderr = proc.stdout or "", proc.stderr or ""
    result, is_error, fault = "", True, None
    try:
        doc = json.loads(stdout)
        if isinstance(doc, dict):
            result = str(doc.get("result") or "")
            is_error = bool(doc.get("is_error"))
            # The result's own `api_error_status`: a 401 here is a dead token
            # whatever the sentence says (audit finding 1).
            fault, _ = _credential_fault(doc)
    except ValueError:
        pass
    text = "\n".join(t for t in (result, stdout, stderr) if t)
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    if fault == "no_credit" or (fault is None and _is_out_of_credit(text)):
        out["status"] = "no_credit"
        out["detail"] = _fault_line(text, _is_out_of_credit)
    elif fault == "capped" or (fault is None and _is_usage_cap(text)):
        out["status"] = "capped"
        out["detail"] = _fault_line(text, _is_usage_cap)
        out["reset"] = _cap_reset_epoch(text)
    elif fault == "dead" or (fault is None and _is_auth_required(text)):
        out["status"] = "dead"
        out["detail"] = _fault_line(text, _is_auth_required)
    elif proc.returncode == 0 and not is_error:
        out["status"] = "ok"
        out["detail"] = "answered a prompt"
    else:
        out["detail"] = (f"exit {proc.returncode}: " + (lines[-1] if lines else "no output"))[:300]
    return out


def _probe_credential(index: int) -> dict:
    return _probe_entry(_CLAUDE_CREDS[index])


def _iso(epoch: float) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(epoch))


def _record_probe(result: dict) -> None:
    """Keep a probe's answer and publish it as the `claude.probe.<label>` check."""
    label, status = result["label"], result["status"]
    with _PROBES_LOCK:
        _PROBES[label] = dict(result)
    # When it was asked, at the end of every detail: wire.sh waits for a probe
    # taken after it staged, so a result left from an earlier staging cannot pass.
    when = f" · probed {_iso(result.get('at') or time.time())}"
    if status == "ok":
        _set_check(f"claude.probe.{label}", "ok", "answered a prompt" + when)
    elif status == "capped":
        reset = result.get("reset")
        _set_check(f"claude.probe.{label}", "warn",
                   (f"at its usage cap — resets {_iso(reset)}" if reset
                    else "at its usage cap (reset unreadable)") + when)
    elif status == "dead":
        _set_check(f"claude.probe.{label}", "fail",
                   "not signed in — someone has to sign it in again" + when)
    elif status == "no_credit":
        # The wording canopy-web's `runner_credential` alert reads (OUT_OF_CREDIT_MARKERS).
        _set_check(f"claude.probe.{label}", "fail",
                   "out of credit — someone has to add credit to its account" + when)
    else:
        _set_check(f"claude.probe.{label}", "warn",
                   f"could not check: {result.get('detail') or 'no answer'}" + when)


def _record_outcome(label: str, status: str, *, detail: str = "", reset: float | None = None) -> None:
    """A turn's own outcome is a probe that cost nothing extra."""
    if label and label != "none":
        _record_probe({"label": label, "status": status, "detail": detail,
                       "reset": reset, "at": time.time()})


def _probe_all(labels: list[str] | None = None) -> None:
    """Probe the named credentials (all when None), one after another."""
    for entry in list(_CLAUDE_CREDS):
        if labels is None or entry[0] in labels:
            result = _probe_entry(entry)
            _record_probe(result)
            _log(f"claude credential probe: {entry[0]} {result['status']}"
                 + (f" ({result['detail']})" if result["detail"] else ""))


#: One probe thread at a time: two would spend usage asking the same question.
_PROBE_RUNNING = threading.Lock()


#: Labels waiting for the background prober. A request made while it runs is
#: queued here and picked up by the same thread, never dropped.
_PROBE_PENDING: set = set()


def _probe_job() -> None:
    while True:
        try:
            while True:
                with _PROBES_LOCK:
                    labels = sorted(_PROBE_PENDING)
                    _PROBE_PENDING.clear()
                if not labels:
                    break
                _probe_all(labels)
        except Exception as exc:  # noqa: BLE001 — a probe never takes the box down
            _log(f"warn: credential probe failed ({exc})")
        finally:
            _PROBE_RUNNING.release()
        # Something queued between the last drain and the release: go again.
        with _PROBES_LOCK:
            more = bool(_PROBE_PENDING)
        if not more or not _PROBE_RUNNING.acquire(blocking=False):
            return


def _probe_in_background(labels: list[str]) -> None:
    with _PROBES_LOCK:
        _PROBE_PENDING.update(labels)
    if not _PROBE_RUNNING.acquire(blocking=False):
        return   # the running prober drains the queue
    threading.Thread(target=_probe_job, daemon=True, name="claude-probe").start()


def _reprobe(labels: list[str]) -> None:
    """Forget what these credentials last proved and ask them again — after a
    person signs one in anew, which leaves its value (a config dir) unchanged.

    Readiness forgets the old answer (`_PROBES`); the `claude.probe.<label>`
    CHECK stays in the heartbeat until the new answer overwrites it. canopy-web's
    `runner_credential` alert resolves when the box stops reporting a failing
    check, and a dropped check reads exactly like a passing one. A replaced token's
    alert would otherwise resolve right after the save, before the probe finds the
    new token dead, then reopen a minute later — "it said it worked, then that it
    didn't"."""
    with _PROBES_LOCK:
        for label in labels:
            _PROBES.pop(label, None)
    _probe_in_background(labels)


def _probe_reset(p: dict) -> float:
    """When a capped credential is worth asking again: its reset, or the fallback
    window after the probe when the reset was unreadable."""
    return p.get("reset") or (p.get("at", 0.0) + CAP_PAUSE_FALLBACK_SECONDS)


def _credential_readiness(now: float | None = None) -> tuple[bool, str]:
    """(ready, note). Not ready only when EVERY staged credential has been probed
    and none is `ok`, `unknown`, or capped with its reset already passed — a box
    that might work is never held back on a guess."""
    now = time.time() if now is None else now
    staged = [c[0] for c in _CLAUDE_CREDS]
    if not staged:
        return True, ""
    with _PROBES_LOCK:
        probes = {lb: dict(_PROBES[lb]) for lb in staged if lb in _PROBES}
    if len(probes) < len(staged):
        return True, ""
    parts, resets = [], []
    for lb in staged:
        p = probes[lb]
        if p["status"] in ("ok", "unknown"):
            return True, ""
        if p["status"] == "capped":
            reset = _probe_reset(p)
            if reset <= now:
                return True, ""
            resets.append(reset)
            parts.append(f"{lb}: at its usage cap until {_iso(reset)}")
        elif p["status"] == "no_credit":
            parts.append(f"{lb}: out of credit")
        else:
            parts.append(f"{lb}: not signed in")
    note = "no working Claude credential — " + "; ".join(parts)
    if len(resets) == len(staged):
        note += f"; earliest reset {_iso(min(resets))}"
    return False, note


#: Marks a pause THIS box set (credentials, or the usage-cap park). The box lifts
#: only a pause whose note starts with it; a person's pause is theirs to lift.
SELF_PAUSE_PREFIX = "[box] "
#: Whether the runner is under a pause this box set, as the last heartbeat reply
#: said (so a server-side scheduled wake clears it too).
_SELF_PAUSED = {"set": False}
#: The last heartbeat reply (REST RunnerOut or the WS ack): pause state rides it.
#: Empty when the last beat got no usable reply — then the pause is not touched.
_LAST_BEAT: dict = {}
#: The pause state the box last saw, and when it last saw it CHANGE. A pause or
#: unpause by anyone (a person included) is a decision; the box re-pauses only on
#: probe evidence newer than it.
_PAUSE_SEEN: dict = {"paused": None, "at": 0.0}
#: How often a credential proven dead is asked again — the only way a dead
#: credential fixed out of band (a token rotated by hand) is noticed on a box
#: that, being paused, runs no turns.
DEAD_REPROBE_SECONDS = int(os.environ.get("DEAD_REPROBE_SECONDS", "600"))
#: How often a CAPPED credential is asked again before the reset its cap named.
#: The named reset is not the only way a cap ends: the account's plan or extra
#: usage changes, or the limit lifts early. Waiting for the named reset parked
#: dimagi-fleet-1-0c9d… for two days (19 Dec 2026) while the same login answered
#: prompts on a sibling box that had restarted and asked again. A probe of a
#: capped login is one tiny prompt; an hour keeps that cost negligible.
CAPPED_REPROBE_SECONDS = int(os.environ.get("CAPPED_REPROBE_SECONDS", "3600"))


def _observe_beat(reply) -> None:
    """Take in one heartbeat reply. A reply without pause state (none, an error,
    an older server) leaves `_LAST_BEAT` empty, so the pause is left alone."""
    _LAST_BEAT.clear()
    if isinstance(reply, dict):
        # `v` on a socket ack, `sync_version` on a REST reply; neither (an older
        # server, a slim reply without it) makes `/sync` due, behind its ETag.
        note_version(reply.get("v", reply.get("sync_version")))
    if isinstance(reply, dict) and "expected_canopy_version" in reply:
        _CANOPY_RELEASE["v"] = str(reply.get("expected_canopy_version") or "")
    if not isinstance(reply, dict) or "paused" not in reply:
        return
    _LAST_BEAT.update(reply)
    paused = bool(reply.get("paused"))
    _SELF_PAUSED["set"] = paused and str(reply.get("paused_note") or "").startswith(SELF_PAUSE_PREFIX)
    if _PAUSE_SEEN["paused"] is not None and _PAUSE_SEEN["paused"] != paused:
        _PAUSE_SEEN["at"] = time.time()
    _PAUSE_SEEN["paused"] = paused


def _sync_self_pause(beat: dict | None = None) -> None:
    """Step aside when no credential works; step back when one does.

    `ready` alone does not stop claims (it only lets a lower-ranked box go
    first), so a box whose probes find nothing working PAUSES itself — what the
    claim, the chat banner and turn_reach already understand. Until the earliest
    reset when every credential is capped; open-ended when any is dead.
    """
    if not _RUNNER_ID:
        return
    beat = _LAST_BEAT if beat is None else (beat or {})
    if "paused" not in beat:
        return   # no reply this beat: never guess at the pause
    paused = bool(beat.get("paused"))
    mine = str(beat.get("paused_note") or "").startswith(SELF_PAUSE_PREFIX)
    ready, note = _credential_readiness()
    try:
        if not ready:
            if paused:
                return   # already parked — by itself, or by a person whose note stays
            with _PROBES_LOCK:
                probes = [dict(_PROBES[c[0]]) for c in _CLAUDE_CREDS if c[0] in _PROBES]
            if any(p.get("at", 0.0) <= _PAUSE_SEEN["at"] for p in probes):
                # Someone (a person, or the clock) changed the pause after this
                # evidence was taken: their decision stands until a probe newer
                # than it says otherwise.
                return
            body: dict = {"note": (SELF_PAUSE_PREFIX + note)[:200]}
            if probes and all(p["status"] == "capped" for p in probes):
                body["until"] = _iso(min(_probe_reset(p) for p in probes))
            status, _ = _api("POST", f"/runners/{_RUNNER_ID}/pause", body)
            if status == 200:
                _SELF_PAUSED["set"] = True
                _log(f"paused: {note}")
            else:
                _log(f"warn: pausing for credentials returned {status}")
            return
        with _PROBES_LOCK:
            proven = any(p["status"] == "ok" for p in _PROBES.values())
        if paused and mine and proven:
            status, _ = _api("POST", f"/runners/{_RUNNER_ID}/unpause")
            if status == 200:
                _SELF_PAUSED["set"] = False
                _log("unpaused: a Claude credential answered a prompt again")
            else:
                _log(f"warn: unpausing after a working probe returned {status}")
    except Exception as exc:  # noqa: BLE001 — never take the main loop down
        _log(f"warn: could not sync the credential pause ({exc})")


_CRED_TICK_AT = 0.0


def _credential_tick(beat: dict | None = None) -> None:
    """The main loop's credential step, at most once per POLL_SECONDS: ask a
    capped credential again once its reset has passed (or every
    CAPPED_REPROBE_SECONDS before it), then pause or unpause."""
    global _CRED_TICK_AT
    now = time.monotonic()
    if _CRED_TICK_AT and now - _CRED_TICK_AT < POLL_SECONDS:
        return
    _CRED_TICK_AT = now
    wall = time.time()
    with _PROBES_LOCK:
        due = [lb for lb, p in _PROBES.items()
               if (p["status"] == "capped"
                   and ((_probe_reset(p) <= wall and p.get("at", 0.0) < _probe_reset(p))
                        or wall - p.get("at", 0.0) >= CAPPED_REPROBE_SECONDS))
               or (p["status"] in ("dead", "no_credit")
                   and wall - p.get("at", 0.0) >= DEAD_REPROBE_SECONDS)]
    if due:
        _probe_in_background(due)
    _sync_self_pause(beat)


def _advance_claude_credential(*, turn_id: str = "") -> bool:
    """Move to the next credential. False when the cascade is exhausted.
    Landing on an API key notifies (`_apply_claude_credential`)."""
    nxt = _CLAUDE_CRED_I + 1
    if nxt >= len(_CLAUDE_CREDS):
        return False
    _apply_claude_credential(nxt, turn_id=turn_id)
    return True


def _notify_api_key_fallback(label: str, turn_id: str) -> None:
    """Tell canopy-web we have fallen back to metered billing.

    Best-effort by design (a failed notify must never take down the turn that
    triggered it) but NOT silent: a failure to notify is logged, because the
    whole point of this call is that a human finds out money is being spent.
    """
    body = {
        "items": [{
            "source": "runner.credential",
            "kind": "claude_api_key_fallback",
            "level": "warn",
            "summary": (f"{RUNNER_NAME or 'This runner'} is running on an API key ({label}): "
                        "turns now bill per token. Anything above it on the runner's "
                        "credentials is at its usage cap or not working."),
            # Coalescing key: one row per runner per day, not one per turn. The
            # fallback is a STATE a human needs to know about once, not a stream.
            "key": f"api-key-fallback:{RUNNER_NAME}",
        }],
    }
    try:
        status, _ = _api("POST", "/", body, prefix="/api/events")
        if status not in (200, 201):
            _log(f"warn: API-key fallback notify returned {status} — a human may not know "
                 "that metered billing has started")
    except Exception as exc:  # noqa: BLE001 — notifying must never break the turn
        _log(f"warn: could not notify about API-key fallback ({exc}) — metered billing "
             "has started and nobody has been told")


def _notify_out_of_usage(capped: list[str], dead: list[str], until: str,
                         turn_id: str) -> None:
    """Tell canopy-web that every Claude credential on this box is out of usage.

    Running out is expected and clears on its own, but nothing on this box runs
    until it does, and before this the only sign was the runner quietly pausing.
    So it is an alert with the reset time in it: a person can see why the work
    stopped and when it starts again, without reading a turn's note
    (investigation 9). Best-effort and logged on failure, like its siblings.
    """
    summary = (f"{RUNNER_NAME or 'This runner'} is out of Claude usage: every "
               f"credential is at its cap ({', '.join(capped)}). It has paused itself "
               f"and resumes on its own at {until}.")
    if dead:
        summary += f" {', '.join(dead)} is also not signed in and needs a person."
    body = {
        "items": [{
            "source": "runner.credential",
            "kind": "claude_usage_exhausted",
            "level": "error",
            "summary": summary,
            # One row per runner per day, like the other credential alerts.
            "key": f"usage-exhausted:{RUNNER_NAME}",
        }],
    }
    try:
        status, _ = _api("POST", "/", body, prefix="/api/events")
        if status not in (200, 201):
            _log(f"warn: out-of-usage notify returned {status} — a human may not know "
                 "that this box has stopped until its caps reset")
    except Exception as exc:  # noqa: BLE001 — notifying must never break the turn
        _log(f"warn: could not notify that the box is out of usage ({exc})")


def _notify_out_of_credit(label: str, turn_id: str) -> None:
    """Tell canopy-web, and through it the runner's owner and admins, that a
    credential's account is out of credit. Like a dead login it never clears on
    its own, so a person hears about it the first time, not after a day of
    paused work. Best-effort and logged on failure, like its siblings."""
    body = {
        "items": [{
            "source": "runner.credential",
            "kind": "claude_credit_exhausted",
            "level": "error",
            "summary": (f"The Claude credential ({label}) on {RUNNER_NAME or 'this runner'} "
                        f"is out of credit. The runner moved on to its next credential, and "
                        f"pauses itself when none is left. Add credit to its account, or "
                        f"replace it — this does NOT reset on its own like a usage cap."),
            "key": f"credit-exhausted:{RUNNER_NAME}",
        }],
    }
    try:
        status, _ = _api("POST", "/", body, prefix="/api/events")
        if status not in (200, 201):
            _log(f"warn: out-of-credit notify returned {status} — the runner's owner may "
                 "not know this credential needs credit")
    except Exception as exc:  # noqa: BLE001 — notifying must never break the turn
        _log(f"warn: could not notify about the out-of-credit credential ({exc})")


def _notify_auth_required(label: str, turn_id: str) -> None:
    """Tell canopy-web that a credential needs a human to sign in again.

    The sibling of `_notify_api_key_fallback`, and the more urgent of the two:
    a fallback means money is being spent, this means nothing is running at all
    and no amount of waiting will change that. Best-effort like its sibling, and
    logged when it fails for the same reason — the entire point is that a person
    finds out.
    """
    body = {
        "items": [{
            "source": "runner.credential",
            "kind": "claude_auth_required",
            "level": "error",
            "summary": (f"The Claude credential ({label}) on "
                        f"{RUNNER_NAME or 'this runner'} is no longer signed in. "
                        f"Turns will keep failing until someone re-authenticates it "
                        f"— this does NOT reset on its own like a usage cap."),
            # One row per runner per day: a dead token is a STATE a human acts on
            # once, not a stream of one row per failed turn.
            "key": f"auth-required:{RUNNER_NAME}",
        }],
    }
    try:
        status, _ = _api("POST", "/", body, prefix="/api/events")
        if status not in (200, 201):
            _log(f"warn: auth-required notify returned {status} — a human may not know "
                 "that this box needs to be signed in again")
    except Exception as exc:  # noqa: BLE001 — notifying must never break the turn
        _log(f"warn: could not notify about the dead credential ({exc}) — the box is "
             "unauthenticated and nobody has been told")


#: The bundle's `updated_at` as last read: a write that changes no value still
#: moves it, and is a request to prove the bundle again.
_BUNDLE_STAMP = {"updated_at": ""}


def _reload_claude_credentials() -> bool:
    """Re-read the credential bundle mid-run. True when it yielded something new.

    Only called once the in-memory cascade is spent, so the cost is paid exactly
    when a box is otherwise dead. Compares VALUES, not just count: rotating a
    capped subscription in place is the common rescue, and that leaves the length
    unchanged.
    """
    if not _CLAUDE_CRED_RUNNER_ID:
        return False
    before = [(c[0], c[2]) for c in _CLAUDE_CREDS]
    try:
        status, cred = _api("GET", f"/runners/{_CLAUDE_CRED_RUNNER_ID}/credential")
    except Exception as exc:  # noqa: BLE001 — a failed reload must not mask the cap
        _log(f"warn: could not re-read credentials ({exc})")
        return False
    if status != 200 or not cred:
        return False
    _reconcile_logins(_CLAUDE_CRED_RUNNER_ID, cred)
    cred = _with_vault_values(_CLAUDE_CRED_RUNNER_ID, cred)
    fresh = _cascade_from(cred)
    restaged = (cred.get("updated_at") or "") != _BUNDLE_STAMP["updated_at"]
    _BUNDLE_STAMP["updated_at"] = cred.get("updated_at") or ""
    if not fresh or [(c[0], c[2]) for c in fresh] == before:
        if restaged and fresh and before:
            # Someone wrote the bundle again with the same values (wire.sh on a
            # running box): they are waiting to hear whether it works.
            _reprobe([c[0] for c in fresh])
        return False
    changed = [c[0] for c in fresh if (c[0], c[2]) not in before]
    with _PROBES_LOCK:
        for label in changed:
            _PROBES.pop(label, None)     # what the old value proved says nothing of the new
    # The `claude.probe.<label>` CHECK stays until the new probe replaces it:
    # see `_reprobe`.
    _CLAUDE_CREDS.clear()
    _CLAUDE_CREDS.extend(fresh)
    _apply_claude_credential(0)
    _log("re-read credential bundle: " + ", ".join(c[0] for c in _CLAUDE_CREDS))
    if changed:
        # In the background: this runs on the main loop, or mid-turn.
        _probe_in_background(changed)
    return True


#: What a box waiting for a Claude credential says on the runner page.
WAITING_FOR_CLAUDE_NOTE = (
    "needs a Claude sign-in: no long-lived token, and no working Claude login on this "
    "box. Sign in with Claude (or create a long-lived token) on the runner's credentials.")


def _beat_while_waiting(runner_id: str) -> None:
    """Heartbeat from the credential wait, as online but NOT ready.

    Silence here reads as "stale" on the runner page,
    which says the box is down — when it was up and needed one thing, a sign-in.
    Not ready keeps routing off it; the note says what to do.
    """
    try:
        _api("POST", f"/runners/{runner_id}/heartbeat",
             _heartbeat_body([], ready=False, ready_note=WAITING_FOR_CLAUDE_NOTE))
    except Exception as exc:  # noqa: BLE001 — the wait itself must go on
        _log(f"warn: heartbeat while waiting for a credential failed ({exc})")


def fetch_and_stage_credential(runner_id: str, *, probe: bool = True) -> bool:
    """A CLOUD runner owns no secrets at boot beyond its PAT — it fetches its
    credential bundle from canopy-web (the per-runner hub) and stages it into the
    environment. Blocks (polling) until the Claude token is set, so the operator can
    provision the runner AFTER it has paired and appeared in the fleet. A laptop
    runner never does this — it uses emdash's ambient auth. `probe=False` leaves
    asking the credentials to the caller (`start_bootstrap_beside_claims`).
    """
    while not _stop:
        status, cred = _api("GET", f"/runners/{runner_id}/credential")
        if status == 200:
            _reconcile_logins(runner_id, cred)
            cred = _with_vault_values(runner_id, cred)
        if status == 200 and _cascade_from(cred):
            global _CLAUDE_CRED_RUNNER_ID
            _CLAUDE_CRED_RUNNER_ID = runner_id
            _BUNDLE_STAMP["updated_at"] = (cred or {}).get("updated_at") or ""
            _CLAUDE_CREDS.clear()
            _CLAUDE_CREDS.extend(_cascade_from(cred))
            _apply_claude_credential(0)
            _log(f"claude credential cascade: {', '.join(c[0] for c in _CLAUDE_CREDS)}")
            # No box-wide vault key is staged here: it would sit in this process's
            # environment, which every turn inherits. Each agent's values are
            # opened per turn by the canopy CLI (`_turn_values`).
            _log("staged credential bundle from canopy-web (claude)")
            # Before the first ready heartbeat, so "ready" means a credential
            # answered. A new box is not serving yet, so nothing waits on this; a
            # hung CLI costs PROBE_TIMEOUT_SECONDS and reads `unknown`.
            if probe:
                _probe_all()
            # Report them now. The next beat is otherwise the first after the
            # bootstrap (up to 40 min), and wire.sh is waiting on these checks.
            try:
                _, reply = _api("POST", f"/runners/{runner_id}/heartbeat", _heartbeat_body([]))
                _observe_beat(reply)
            except Exception as exc:  # noqa: BLE001 — the beat is a report, not a gate
                _log(f"warn: heartbeat after the credential probe failed ({exc})")
            return True
        _log("waiting for this runner's credential bundle to be set on canopy-web…")
        _beat_while_waiting(runner_id)
        # The browser sign-in is how a person gives this box a credential, and it
        # is served here too. A box whose only credential was its own login, and
        # whose login expired, restarts into this loop (an auto-update restart can leave it dark for hours); if only the main loop
        # drained sign-ins, the one fix would never reach it. A finished sign-in
        # makes `box_login_ready` true, and the next pass stages it.
        _drain_mint(runner_id)
        time.sleep(POLL_SECONDS)
    return False


# ── browser-driven re-authentication (`claude setup-token` under a pty) ─────
# A cloud runner's subscription token expires often, and when one does the box
# does not slow down — it stops, and stays stopped until a person signs in again.
# The sign-in runs from the browser, with no terminal on the box.
#
# It cannot be done in canopy-web: `setup-token` runs PKCE with a verifier
# generated by whoever starts it, so canopy-web cannot exchange a code a browser
# collected — it is not the OAuth client and must not pretend to be. So the REAL
# CLI runs here, under a pty, and canopy-web relays only a URL out to a human and
# a code back. `claude` stays the OAuth client; the verifier never leaves the box.
#
# INLINE, and that is not a style choice: the deploy ships cloud_runner.py as a
# SINGLE file (up.sh publishes one gzip blob; update_runner.sh copies one path),
# so a sibling module (e.g. a separate runner/ec2/claude_mint.py) is never delivered
# at all and would be dead code on every box.
#
# `setup-token` is an Ink TUI: with no tty it prints nothing and waits forever,
# so it cannot be driven with pipes. It does render the URL on purpose ("Browser
# didn't open? Use the url below to sign in"), which makes the URL a supported
# affordance rather than something prised out of a redraw.

#: The CLI wraps the URL in an OSC-8 hyperlink, which puts the whole thing in
#: the terminal's *escape* stream — twice, and split by the wrap. Strip these
#: before anything else or the URL is recovered with control bytes embedded.
_OSC = re.compile(rb"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_CSI = re.compile(rb"\x1b\[[0-9;?]*[ -/]*[@-~]")

#: The long form, `claude.com/cai/oauth/authorize?<every PKCE parameter>`, printed
#: by `claude` up to at least 2.1.309. Accepted only with every parameter present
#: (see `_REQUIRED_AUTHORIZE_PARAMS`): its visible copy wraps, and a wrapped line
#: parses as a URL.
_AUTHORIZE = re.compile(r"https://claude\.com/cai/oauth/authorize\?[^\s\x00-\x1f\"'<>]+")

#: The short form `claude` 2.1.353 prints instead: `claude.ai/oauth/authorize?<one
#: opaque request id>`, with no PKCE parameters in it at all. The long-form check
#: can never pass it, so every mint on a box with the newer CLI waited out its 60s
#: and failed "setup-token never printed an authorize URL". With nothing in it to
#: check, it is trusted only as an OSC-8 hyperlink TARGET: the escape arrives whole
#: or not at all (`_OSC8_TARGET` needs its terminator), so what it carries cannot be
#: a wrapped prefix. Anchored on `/oauth/authorize?` plus a non-empty query, so the
#: other `claude.ai/oauth/...` strings the binary carries are still not matches.
_AUTHORIZE_SHORT = re.compile(r"https://claude\.ai/oauth/authorize\?[^\s\x00-\x1f\"'<>]+")
_OSC8_TARGET = re.compile(rb"\x1b\]8;[^;\x07\x1b]*;([^\x07\x1b]+)(?:\x07|\x1b\\)")

#: The minted credential. The PREFIX IS NOT OURS TO PIN: the token is chosen by
#: Anthropic's token endpoint and merely displayed by the CLI (`children: S.token`
#: in the setup-token view), so `\bsk-ant-oat…` made this runner depend on a
#: taxonomy nobody promised us. A sign-in can COMPLETE — the CLI prints
#: "Long-lived authentication token created successfully!" — and a prefix pin would
#: discard the credential and report failure because it did not start with `oat`,
#: telling a human who did everything right that it had failed.
#:
#: So the CLI's OWN ANNOUNCEMENT is the anchor, not a guess at the format. Note
#: the whitespace-tolerance: the TUI positions text with cursor moves rather than
#: spaces, so after `strip_terminal` the banner reads "YourOAuthtoken(validfor1year):".
_TOKEN_BANNER = re.compile(
    r"Your\s*OAuth\s*token.{0,120}?(sk-ant-[A-Za-z0-9_\-]{16,})", re.S | re.I)
#: The CLI's own declaration that the exchange COMPLETED. Whitespace-tolerant
#: for the same reason as the banner: the TUI positions with cursor moves.
_TOKEN_ANNOUNCED = re.compile(
    r"Long-lived\s*authentication\s*token\s*created|Your\s*OAuth\s*token", re.I)
#: Preferred when it is present — a known-good historical format.
_TOKEN_OAT = re.compile(r"sk-ant-oat[A-Za-z0-9_\-]{8,}")
#: Last resort: any credential that is NOT one of the kinds we know are wrong.
#: `api…`/`admin…` are different credentials that would be staged into the wrong
#: env var and fail confusingly.
_TOKEN_ANY = re.compile(r"sk-ant-(?!api|admin)[A-Za-z0-9_\-]{16,}")


def strip_terminal(raw: bytes) -> str:
    """Terminal bytes -> the text a human would see, plus the escaped URL.

    Deliberately keeps OSC-8 *payloads* rather than dropping them: the URL lives
    inside the hyperlink escape, so a naive "remove all escapes" pass throws away
    the one thing worth reading. Carriage returns go because the TUI redraws with
    them, which otherwise splices unrelated frames into one line.
    """
    text = _CSI.sub(b"", raw)
    # OSC-8 opens as ESC ] 8 ; id=… ; <URL> BEL — keep everything after the last
    # ';' in the introducer, which is the URL itself.
    def _keep_url(m: re.Match[bytes]) -> bytes:
        body = m.group(0)
        url = body.rsplit(b";", 1)[-1].rstrip(b"\x07\x1b\\")
        # Newline-delimited, and that is load-bearing rather than tidiness. The
        # hyperlink escape sits flush against the visible copy the TUI also
        # prints, so without a separator the two run together and the URL regex
        # — which cannot stop at "https" — happily matches one-and-a-bit copies.
        # The result starts correctly, ends in garbage, and fails only in a
        # browser. Caught by the real capture; a hand-written fixture would not
        # have had the adjacency that causes it.
        return b"\n" + url + b"\n"
    text = _OSC.sub(_keep_url, text)
    return text.decode("utf-8", "replace").replace("\r", "\n")


#: Every parameter the authorize request needs to be usable. Acceptance is
#: SEMANTIC rather than "does it look like a URL", because the failure this
#: prevents parses perfectly as one: the first live run stored 80 characters —
#: exactly the terminal width — because `_pump` answers on the first match and
#: the visible copy's first WRAPPED line reaches the buffer before the OSC-8
#: payload carrying the whole URL. The human got "Invalid OAuth Request /
#: Missing redirect_uri parameter". A fixture of the finished output cannot
#: catch that; a stream is not a buffer.
_REQUIRED_AUTHORIZE_PARAMS = (
    "client_id=", "response_type=", "redirect_uri=",
    "code_challenge=", "code_challenge_method=", "state=",
)


def extract_authorize_url(raw: bytes) -> str | None:
    """A COMPLETE URL to put in front of a human, or None if it is not all here.

    None means "not yet", and the caller keeps reading — so a partial render can
    only ever delay the answer, never corrupt it.
    """
    # The TUI prints the URL twice — inside the hyperlink escape, and as visible
    # text it wraps at the terminal width. Longest first, then completeness: the
    # wrapped copy is a truncation, and a truncated authorize URL fails on an
    # invalid-request page rather than on anything that looks like our bug.
    for url in sorted(_AUTHORIZE.findall(strip_terminal(raw)), key=len, reverse=True):
        if all(p in url for p in _REQUIRED_AUTHORIZE_PARAMS):
            return url
    # The short form (2.1.353+), from a hyperlink target only — see `_AUTHORIZE_SHORT`.
    for target in _OSC8_TARGET.findall(raw):
        m = _AUTHORIZE_SHORT.fullmatch(target.decode("utf-8", "replace"))
        if m:
            return m.group(0)
    return None


_SCREEN_ESC = re.compile(
    r"\x1b(?:\[(?P<csi>[0-9;?<=>]*)[ -/]*(?P<final>[@-~])"   # CSI
    r"|\][^\x07\x1b]*(?:\x07|\x1b\\)"                      # OSC (a hyperlink)
    r"|[()][0-9A-Za-z]"                                    # charset select
    r"|(?P<single>[0-9A-Za-z=>]))")


def render_screen(raw: bytes) -> str:
    """Terminal bytes -> the screen they leave behind, as text.

    `strip_terminal` deletes cursor moves, which is right only for a renderer
    that writes every character it shows. Claude Code's does not: it rewrites
    only the cells that CHANGED, stepping over the rest with `ESC[nC`/`ESC[nG`/
    `ESC[nA` (measured on 2.1.309: a spinner frame is `\\r ESC[1C ESC[1A ✢`). A
    token drawn where the screen already held the same character loses that
    character to the strip: a setup-token would be stored as `sk-ant-at01-…` (the `o`
    of `oat01` was already on screen) and be dead on its first probe.

    So the token is read off a replayed screen: the cursor moves are applied to
    a grid, which is what the human at a real terminal sees. Rows grow without
    wrapping (the pty is 400 wide). OSC payloads are dropped — the URL is
    `extract_authorize_url`'s, from `strip_terminal`.
    """
    text = raw.decode("utf-8", "replace")
    rows: list[list[str]] = [[]]
    r = c = 0
    saved = (0, 0)

    def row(i: int) -> list[str]:
        while len(rows) <= i:
            rows.append([])
        return rows[i]

    def put(ch: str) -> None:
        nonlocal c
        line = row(r)
        if len(line) < c:
            line.extend(" " * (c - len(line)))
        cells = 2 if unicodedata.east_asian_width(ch) in ("W", "F") else 1
        new = [ch] + [""] * (cells - 1)
        line[c:c + cells] = new
        c += cells

    i = 0
    while i < len(text):
        ch = text[i]
        if ch == "\x1b":
            m = _SCREEN_ESC.match(text, i)
            if not m:
                i += 1
                continue
            i = m.end()
            final, single = m.group("final"), m.group("single")
            if single == "7":
                saved = (r, c)
            elif single == "8":
                r, c = saved
            if not final:
                continue
            params = (m.group("csi") or "").lstrip("?<=>").split(";")
            n = int(params[0]) if params and params[0].isdigit() else 0
            step = n or 1
            if final == "A":
                r = max(0, r - step)
            elif final == "B":
                r += step
            elif final == "C":
                c += step
            elif final == "D":
                c = max(0, c - step)
            elif final == "E":
                r, c = r + step, 0
            elif final == "F":
                r, c = max(0, r - step), 0
            elif final == "G":
                c = step - 1
            elif final in "Hf":
                col = int(params[1]) if len(params) > 1 and params[1].isdigit() else 1
                r, c = step - 1, max(0, col - 1)
            elif final == "K":
                line = row(r)
                if n == 0:
                    del line[c:]
                elif n == 1:
                    line[:c + 1] = [" "] * min(len(line), c + 1)
                else:
                    line.clear()
            elif final == "J":
                if n == 0:
                    del row(r)[c:]
                    del rows[r + 1:]
                elif n == 1:
                    for j in range(r):
                        rows[j] = []
                    line = row(r)
                    line[:c + 1] = [" "] * min(len(line), c + 1)
                else:
                    rows[:] = [[] for _ in rows]
            continue
        i += 1
        if ch == "\r":
            c = 0
        elif ch == "\n":
            r, c = r + 1, 0   # a pty turns LF into CR LF; text fixtures rely on it too
        elif ch == "\b":
            c = max(0, c - 1)
        elif ch == "\t":
            c = (c // 8 + 1) * 8
        elif ch >= " " and ch != "\x7f":
            put(ch)
    return "\n".join("".join(line).rstrip() for line in rows)


def extract_token(raw: bytes) -> str | None:
    """The minted long-lived token, once the exchange has completed.

    Read off the replayed screen (`render_screen`), never the stripped stream:
    the stream has lost every character the renderer did not need to redraw.

    Three passes, most-grounded first: what the CLI SAID is its OAuth token,
    then the known `oat` format, then anything credential-shaped that is not a
    kind we know is wrong. A miss here is not cosmetic — it throws away a
    credential the human has already successfully created.

    THE BANNER OUTRANKS OUR PREFIX OPINION, and that ordering is deliberate:
    under "Your OAuth token (valid for 1 year):" the CLI is naming the value,
    and pass 1 therefore does NOT apply the api/admin exclusion that pass 3
    does. Adding it there would re-create the very bug this function exists to
    fix — our taxonomy overruling a direct statement from the tool that owns
    the credential. The exclusion belongs on the UNANCHORED pass, where we are
    guessing, and nowhere else.
    """
    text = render_screen(raw)
    m = _TOKEN_BANNER.search(text)
    if m:
        return m.group(1)
    m = _TOKEN_OAT.search(text) or _TOKEN_ANY.search(text)
    return m.group(0) if m else None


#: Anything token-shaped is stripped before the CLI's own words are reported.
#: The transcript is diagnostic, not a place to spill a credential.
_TOKENISH = re.compile(r"sk-ant-[A-Za-z0-9_\-]+")


def _diagnostic_tail(raw: bytes, limit: int = 600) -> str:
    """The last thing `setup-token` actually said, fit to be shown to a human.

    This exists because the first two live failures were debugged by GUESSING.
    The runner knew exactly what the CLI printed — "invalid code", "expired", a
    prompt still waiting — and threw it away, reporting only that no token had
    appeared. Two wrong theories and two wasted sign-in attempts later: report
    what it said.
    """
    text = strip_terminal(raw)
    text = _TOKENISH.sub("<redacted>", text)
    # Collapse the TUI's redraw frames — spinner rows carry no information and
    # would otherwise be the entire tail.
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    seen, newest_first = set(), []
    for ln in reversed(lines):
        if ln in seen:
            continue
        seen.add(ln)
        newest_first.append(ln)
        if sum(len(k) for k in newest_first) > limit:
            break
    # Trim from the OLD end. Joining oldest-first and then slicing
    # `[:limit]` would delete the NEWEST line — the CLI's verdict, and the
    # entire reason this function exists. A tail whose
    # final segment is the single character "O", the decapitated head of
    # "OAuth error: Request failed with status code 400", reads as "the CLI
    # said nothing", which is the exact wrong conclusion.
    chosen: list[str] = []
    total = 0
    for ln in newest_first:
        cost = len(ln) + (3 if chosen else 0)
        if chosen and total + cost > limit:
            break
        chosen.append(ln)
        total += cost
    # The slice now bites only when a SINGLE line is over budget; for one line
    # the head is the informative half, so keeping it is right.
    return " | ".join(reversed(chosen))[:limit]


#: How long to let a pasted code settle before sending Enter as a separate
#: keypress. Generous on purpose: it is paid once per sign-in, against a human
#: who has just spent a minute in a browser, and the failure it prevents costs
#: them the whole attempt plus 90 seconds of watching a spinner.
_PASTE_SETTLE_SECONDS = 0.5


class MintTimeout(RuntimeError):
    """The CLI never reached the expected step. Always fatal to the attempt:
    a half-driven TUI is not a state worth resuming."""


class MintUnreadableToken(MintTimeout):
    """The sign-in SUCCEEDED and we could not read the credential out.

    A different fault from "no token appeared", and collapsing the two is costly: a
    human signs in correctly, Claude issues a year-long token, the runner fails to
    match it, and the operator is told "setup-token never printed a token". That
    sentence sends the debugging at the sign-in — which worked perfectly — instead
    of at the parser.

    Distinguished because the two need OPPOSITE responses: this one is a runner
    bug to fix and never to retry blindly, while a real failure is worth another
    go. It is also the more urgent of the two, since a credential was minted and
    then lost."""


class MintSession:
    """One `claude setup-token` run, held open across two HTTP round-trips.

    The session is deliberately short-lived and single-use. A mint that is
    started and never finished holds a pty and a child process, so `close()` is
    unconditional and every wait is bounded — an operator who wanders off must
    not strand a process on the box.
    """

    def __init__(self, argv: tuple[str, ...] = ("claude", "setup-token"),
                 env: dict[str, str] | None = None) -> None:
        self._argv = argv
        self._env = env
        self._pid: int | None = None
        self._fd: int | None = None
        self._buf = b""

    # ── lifecycle ──────────────────────────────────────────────────────────
    def start(self, timeout: float = 60.0) -> str:
        """Spawn the CLI and return the URL a human must open."""
        env = dict(os.environ if self._env is None else self._env)
        # The box has no display. Left alone, `claude` tries to open a browser
        # and (on a headless host) can block or emit noise; the URL we want is
        # printed either way, so the launch is simply neutralised.
        env["BROWSER"] = "/usr/bin/true"
        pid, fd = pty.fork()
        if pid != 0:
            # A pty defaults to 80 columns, which is what made the TUI wrap the
            # authorize URL and hand us an 80-char prefix. Belt to the parser's
            # braces: a wide terminal means the visible copy is not chopped at
            # all, so the two defences fail independently rather than together.
            try:
                fcntl.ioctl(fd, termios.TIOCSWINSZ,
                            struct.pack("HHHH", 50, 400, 0, 0))
            except OSError:
                pass  # a narrower terminal still works — the parser gates it
        if pid == 0:  # pragma: no cover — the child never returns
            os.execvpe(self._argv[0], list(self._argv), env)
            os._exit(1)
        self._pid, self._fd = pid, fd
        url = self._pump(timeout, extract_authorize_url)
        if url is None:
            self.close()
            raise MintTimeout("setup-token never printed an authorize URL")
        return url

    def submit_code(self, code: str, timeout: float = 90.0) -> str:
        """Type the code the human pasted, and return the minted token.

        The RETURN IS ITS OWN WRITE, and the settle between the two is the whole
        fix rather than caution. Sent as one chunk — `code + b"\\r"` — an older
        CLI reads the arrival as a PASTE and takes the trailing carriage return
        as the last CHARACTER of the pasted text, not as Enter. The code lands
        in the input, nothing submits, and the CLI says nothing at all: the pump
        then burns its full timeout and reports "never printed a token" for what
        is really "never asked".

        Measured on the box (`claude` 2.1.197), all three variants
        against a live `setup-token`:

            code + CR, one write   -> silent, no submit      <- the bug
            code, settle, then CR  -> submits, CLI answers in 0.6s
            code, settle, then LF  -> silent, no submit

        The render is the tell: the one-write case masks the WHOLE field, the
        split case reveals its last six characters — because in the first the
        carriage return is sitting in the value. Newer CLIs (2.1.266) submit
        either way, which is why this was invisible in development and cost a
        human four sign-in attempts against a box one npm-install behind.
        """
        if self._fd is None:
            raise MintTimeout("this mint session is not running")
        os.write(self._fd, code.strip().encode())
        time.sleep(_PASTE_SETTLE_SECONDS)
        os.write(self._fd, b"\r")
        token = self._pump(timeout, extract_token)
        if token is not None:
            # `_pump` answers on the first match, and a token split across two
            # pty reads matches at its first 16 characters. Let the CLI finish
            # drawing, then read the token off the settled screen (the screen
            # may also be gone by then — a TUI clearing on exit — so the first
            # read stands in that case; the probe in `_drain_mint` checks it).
            self._read_until_quiet()
            token = extract_token(self._buf) or token
        tail = _diagnostic_tail(self._buf)
        # Ask BEFORE close(): the buffer is the only witness that the exchange
        # completed, and the redaction in `tail` deliberately removes the token
        # itself, so this is the last moment the distinction can be drawn.
        announced = bool(_TOKEN_ANNOUNCED.search(strip_terminal(self._buf)))
        self.close()
        if token is None and announced:
            raise MintUnreadableToken(
                "the sign-in SUCCEEDED — Claude issued a token — but this runner "
                "could not read it out of the CLI's output, so the credential is "
                "lost and a new sign-in is needed. That is a bug in the runner, "
                "not anything you did. What it said: " + (tail or "(nothing)"))
        if token is None:
            raise MintTimeout(
                "setup-token never printed a token. What it said: " + (tail or "(nothing)"))
        return token

    def close(self) -> None:
        """Idempotent: called on every exit path, including the happy one."""
        if self._pid is not None:
            try:
                os.kill(self._pid, signal.SIGKILL)
                os.waitpid(self._pid, 0)
            except (ProcessLookupError, ChildProcessError, OSError):
                pass
            self._pid = None
        if self._fd is not None:
            try:
                os.close(self._fd)
            except OSError:
                pass
            self._fd = None

    # ── internals ──────────────────────────────────────────────────────────
    def _read_until_quiet(self, quiet: float = 1.0, cap: float = 5.0) -> None:
        """Keep reading until the CLI has said nothing for `quiet` seconds."""
        deadline = time.time() + cap
        while time.time() < deadline:
            try:
                ready, _, _ = select.select([self._fd], [], [], quiet)
                if not ready:
                    return
                chunk = os.read(self._fd, 65536)
            except (OSError, ValueError, TypeError):  # the child exited; no pty
                return
            if not chunk:
                return
            self._buf += chunk

    def _pump(self, timeout, extract):
        """Read until `extract` finds something, or time runs out.

        Reads accumulate into one buffer rather than being examined per-chunk:
        the URL routinely arrives split across reads, and a per-chunk match would
        find it only when the boundaries happened to fall kindly.
        """
        deadline = time.time() + timeout
        while time.time() < deadline:
            ready, _, _ = select.select([self._fd], [], [], 0.5)
            if not ready:
                continue
            try:
                chunk = os.read(self._fd, 65536)
            except OSError:  # the child exited and closed the pty
                break
            if not chunk:
                break
            self._buf += chunk
            found = extract(self._buf)
            if found:
                return found
        return extract(self._buf)


#: `claude auth login` — the FULL login (`--claudeai` = the subscription, not a
#: Console API key). Same authorize URL shape as setup-token and the same "Paste
#: code here if prompted" prompt under a pty (checked against `claude` 2.1.300), so `MintSession` drives it unchanged up to the code; only what
#: success LOOKS like differs.
LOGIN_ARGV = ("claude", "auth", "login", "--claudeai")
_LOGIN_OK = re.compile(r"Login\s*successful", re.I)


def _login_env(key: str = DEFAULT_LOGIN) -> dict[str, str]:
    """The environment for `claude auth login`: no inherited Claude identity.

    Either auth var set here would make the CLI treat itself as already signed
    in by that credential, and the inherited session markers would make it
    behave as a child of whatever started the runner.
    """
    env = _child_safe_env()
    for var in _CLAUDE_AUTH_VARS:
        env.pop(var, None)
    # Into THIS login's directory, whichever login the runner is using now.
    config = _login_config_env(key)
    if config:
        env["CLAUDE_CONFIG_DIR"] = config
    else:
        env.pop("CLAUDE_CONFIG_DIR", None)
    return env


class LoginSession(MintSession):
    """A `claude auth login` run: the box keeps the credential it produces.

    The opposite contract from a setup-token mint, on purpose. A setup-token is
    a value we carry to canopy-web; this login's refresh token ROTATES each time
    the CLI refreshes it, so a copy anywhere else goes stale on first use and
    takes the box's own copy down with it. So nothing is read out of the
    terminal: success is the CLI saying so AND the credentials file now holding
    a login with the connector scope.
    """

    def __init__(self, key: str = DEFAULT_LOGIN) -> None:
        self.key = key
        _prepare_login_dir(key)
        super().__init__(argv=LOGIN_ARGV, env=_login_env(key))

    def submit_code(self, code: str, timeout: float = 90.0) -> str:
        if self._fd is None:
            raise MintTimeout("this sign-in session is not running")
        os.write(self._fd, code.strip().encode())
        time.sleep(_PASTE_SETTLE_SECONDS)
        os.write(self._fd, b"\r")
        said_ok = self._pump(
            timeout, lambda buf: True if _LOGIN_OK.search(strip_terminal(buf)) else None)
        tail = _diagnostic_tail(self._buf)
        # The CLI prints its verdict after writing the file, but give the write
        # a moment rather than racing it.
        deadline = time.time() + 10
        while said_ok and not box_login_ready(key=self.key) and time.time() < deadline:
            time.sleep(0.5)
        self.close()
        if not said_ok:
            raise MintTimeout(
                "claude auth login did not finish. What it said: " + (tail or "(nothing)"))
        if not box_login_ready(key=self.key):
            raise MintTimeout(
                "claude auth login said it succeeded, but this box has no stored "
                "login with the claude.ai connector scope (user:mcp_servers) — "
                "check which account signed in. What it said: " + (tail or "(nothing)"))
        return ""


#: The sign-in in flight on this box, if any. One at a time by construction —
#: canopy-web supersedes an unfinished mint when a new one is requested, so a
#: second concurrent pty would only be a leak.
_MINT_SESSION = None
_MINT_ID = ""

#: How often an idle box re-reads its credential bundle, so a swap or a pasted
#: token on the settings page takes effect without a restart.
CREDENTIAL_REREAD_SECONDS = 300
_CRED_REREAD_AT = 0.0


def _maybe_reread_credentials() -> None:
    global _CRED_REREAD_AT
    now = time.monotonic()
    if now - _CRED_REREAD_AT < CREDENTIAL_REREAD_SECONDS:
        return
    _CRED_REREAD_AT = now
    try:
        if _reload_claude_credentials():
            _log("credential bundle changed on canopy-web — using the new order")
    except Exception as exc:  # noqa: BLE001 — never take the main loop down
        _log(f"credential re-read error: {exc}")


def _drain_mint(runner_id: str) -> None:
    """Advance a browser-driven sign-in by one step, on the poll tick.

    POLLED rather than pushed, the same lesson as menu-answers: a control frame
    published while the WS channel is down reaches a group with no consumer and
    is silently dropped, while the runner keeps heartbeating and reads ONLINE.

    Every failure path reports back. A mint that dies quietly leaves a human
    watching a spinner for a URL that is never coming, which is worse than the
    terminal they were trying to avoid.
    """
    global _MINT_SESSION, _MINT_ID, _MINT_LOGIN_KEY, _LAST_LOGIN_REPORT
    try:
        status, payload = _api("GET", f"/runners/{runner_id}/mint/claim")
        if status != 200 or not isinstance(payload, dict):
            return
        if payload.get("google"):
            _drain_google_mint(runner_id, payload["google"])
        mint = payload.get("mint")
        if not mint:
            # Nothing owed. Drop a pty we may still be holding: either the human
            # is mid-sign-in (and this box has already handed over the URL), or
            # the attempt was superseded and the old process is just a leak.
            if _MINT_SESSION is not None and not _MINT_ID:
                _MINT_SESSION.close()
                _MINT_SESSION = None
            _MINT_LOGIN_KEY = ""
            return
        mint_id, state = mint.get("id", ""), mint.get("status", "")

        if state == "requested":
            if _MINT_SESSION is not None:
                _MINT_SESSION.close()
            box = mint.get("slot") == "box"
            key = str(mint.get("login_key") or DEFAULT_LOGIN)
            if key != DEFAULT_LOGIN and not _LOGIN_KEY_RE.match(key):
                _api("POST", f"/runners/{runner_id}/mint/result",
                     {"detail": f"this box cannot sign in a login named {key!r}"})
                return
            _log(f"mint {mint_id[:8]}: starting "
                 f"{f'claude auth login for login {key} (kept on this box)' if box else 'claude setup-token'}")
            _MINT_LOGIN_KEY = key if box else ""
            try:
                _MINT_SESSION, _MINT_ID = (LoginSession(key) if box else MintSession()), mint_id
                url = _MINT_SESSION.start()
            except Exception as exc:  # noqa: BLE001 — always tell the waiting human
                _MINT_SESSION = None
                _MINT_ID = ""
                _MINT_LOGIN_KEY = ""
                _api("POST", f"/runners/{runner_id}/mint/result",
                     {"detail": f"could not start the sign-in on this box: {exc}"})
                return
            _api("POST", f"/runners/{runner_id}/mint/url", {"url": url})
            _log(f"mint {mint_id[:8]}: authorize URL sent")

        elif state == "completing":
            code = payload.get("code") or ""
            if _MINT_SESSION is None or _MINT_ID != mint_id:
                # The CLI is gone (a restart mid-flow), and its PKCE verifier with
                # it — so this code can never be exchanged. Say so plainly rather
                # than leaving the row spinning; the human simply starts again.
                _api("POST", f"/runners/{runner_id}/mint/result",
                     {"detail": "the sign-in was interrupted on this box "
                                "(the runner restarted) — please start again"})
                _MINT_ID = ""
                return
            if not code:
                return  # already consumed; the result post is what ends this
            try:
                token = _MINT_SESSION.submit_code(code)
            except Exception as exc:  # noqa: BLE001
                # str(exc) now carries the CLI's own words — that is the point.
                _api("POST", f"/runners/{runner_id}/mint/result",
                     {"detail": str(exc)[:900]})
            else:
                if isinstance(_MINT_SESSION, LoginSession):
                    # Nothing to deliver: the login stays on this box (see
                    # LoginSession). Report success and whose it is, then take
                    # it into the cascade where the list puts it.
                    key = _MINT_SESSION.key
                    _api("POST", f"/runners/{runner_id}/mint/result",
                         {"logged_in": True, "account": box_login_account(key=key),
                          "detail": "signed in on the box — full claude.ai login, "
                                    "claude.ai connectors available to turns here"})
                    _log(f"mint {mint_id[:8]}: full login {key} stored on this box")
                    _LAST_LOGIN_REPORT = None
                    if _reload_claude_credentials():
                        _log("picked up the new login in the credential cascade")
                    elif key == DEFAULT_LOGIN and _adopt_box_login():
                        _log("box login is now first in the credential cascade")
                    # Its value (a config dir) did not change, so the re-read
                    # probes nothing: ask this login directly, whatever it
                    # proved before the sign-in.
                    _reprobe([_login_label(key)])
                    return
                # Ask the token one question BEFORE calling the sign-in a success.
                # A misread token (see `render_screen`) would be reported
                # "signed in; new token stored" and be dead on its first probe
                # seconds later.
                # A dead one is not stored: the person hears it failed, with why.
                # Capped or unanswered is a real token, and is kept.
                check = _probe_entry(("minted", _LIST_KINDS["token"][1], token))
                if check["status"] == "dead":
                    _log(f"mint {mint_id[:8]}: the new token was refused on its first "
                         f"use (format {token[:12]}…, {len(token)} chars) — not stored")
                    _api("POST", f"/runners/{runner_id}/mint/result",
                         {"detail": "the sign-in completed, but Claude refused the token "
                                    "this runner read back from it, so it was not saved. "
                                    "That is a bug in the runner, not anything you did. "
                                    f"Claude said: {check['detail'] or 'not logged in'}"[:900]})
                    return
                # Into the runner's vault, never to canopy-web; reported only once
                # it is there. The log names the FORMAT, never the secret.
                _seal_minted(runner_id, mint, token, mint_id)
            finally:
                _MINT_SESSION = None
                _MINT_ID = ""
                _MINT_LOGIN_KEY = ""
    except Exception as exc:  # noqa: BLE001 — never take the main loop down
        _log(f"mint drain error: {exc}")


# ── an agent's Google sign-in ("Connect Google mailbox"), finished on this box ──
# canopy-web never holds the token. This box makes the PKCE verifier and keeps it in
# memory; canopy-web builds the consent link from the challenge and relays the code
# Google sends back — useless without the verifier. `canopy vault google-mint` then
# exchanges the code with the OAuth client's secret from the agent's vault, encrypts the
# token for the agent and prints ciphertext, which is all that goes back to canopy-web.
# Rides the `mint/claim` read this tick already makes (its `google` field).

#: mint id -> the PKCE verifier this box made for it. A restart loses it, and the sign-in
#: is then reported interrupted: a code can never be exchanged without its verifier.
_GOOGLE_VERIFIERS: dict = {}


def _pkce_pair() -> tuple[str, str]:
    """(verifier, S256 challenge) — RFC 7636: 43-128 unreserved characters."""
    verifier = secrets.token_urlsafe(64)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def _run_google_mint_cli(runner_id: str, slug: str, work: dict) -> dict:
    """`canopy vault google-mint`, as this box: the work (code + verifier) goes in on stdin,
    never argv; one JSON line comes back — ciphertext, or `{error, detail}`."""
    env = _child_safe_env()
    env.update(CANOPY_TOKEN=_bearer(min_life=300), **_cli_base_env())
    res = subprocess.run([_canopy_cli(), "vault", "google-mint", "--agent", slug, "--runner", runner_id],
                         input=json.dumps(work), env=env, capture_output=True, text=True, timeout=120)
    lines = (res.stdout or "").strip().splitlines()
    try:
        doc = json.loads(lines[-1]) if lines else None
    except ValueError:
        doc = None
    if not isinstance(doc, dict):
        why = " ".join((res.stderr or "").split())[-300:] or f"exit {res.returncode}"
        if "No such command" in why:
            why = "this box's canopy CLI cannot finish a Google sign-in yet — it updates itself; try again later"
        raise RuntimeError(why)
    return doc


def _drain_google_mint(runner_id: str, work: dict) -> None:
    """Do the step canopy-web says this box owes on an agent's Google sign-in."""
    mint_id, state, slug = str(work.get("id") or ""), work.get("status"), str(work.get("agent") or "")
    if not mint_id or not slug:
        return
    base = f"/runners/{runner_id}/google-mint/{mint_id}"
    if state == "requested":
        verifier, challenge = _pkce_pair()
        # Only the newest sign-in matters (canopy-web supersedes the rest).
        _GOOGLE_VERIFIERS.clear()
        _GOOGLE_VERIFIERS[mint_id] = verifier
        status, _ = _api("POST", f"{base}/challenge", {"code_challenge": challenge})
        _log(f"google mint {mint_id[:8]} ({slug}): consent link "
             f"{'requested' if status == 204 else f'refused ({status})'}")
        return
    if state != "completing":
        return
    verifier = _GOOGLE_VERIFIERS.pop(mint_id, "")
    if not verifier:
        _api("POST", f"{base}/result", {"error": "interrupted", "detail": (
            "the sign-in was interrupted on the runner (it restarted) — please start again")})
        return
    try:
        doc = _run_google_mint_cli(runner_id, slug, {**work, "code_verifier": verifier})
    except Exception as exc:  # noqa: BLE001 — always tell the waiting person
        doc = {"error": "exchange-failed", "detail": f"the runner could not finish the sign-in: {exc}"}
    verifier = ""
    body = {k: doc[k] for k in ("value_zk", "kv", "account", "name", "error", "detail") if k in doc}
    status, _ = _api("POST", f"{base}/result", body)
    _log(f"google mint {mint_id[:8]} ({slug}): "
         + (f"stored for {doc.get('account')}" if doc.get("value_zk") and status == 204
            else f"{doc.get('error') or 'not stored'} ({status})"))


# ── inbox (the Gmail doorbell, and the timer that audits it) ───────────────
#
# A `check_inbox` frame needs inbox code on the box; without it the frame reaches a
# runner that cannot act on it, and the LAPTOPS' 300s timer finds the same mail a few
# minutes later — push looks slow rather than dead, and canopy-web logs
# `gmail.push.missed` ("the 300s poll found mail that push never rang for").
#
# The box HAS the credentials (`canopy agent prepare` imports each agent's gmail
# token at bootstrap, and a live `gog gmail search` succeeds here), so it runs
# the same modules, same behaviour, same tests as the laptops.
def _import_inbox():
    from canopy_runner import inbox, inbox_due  # noqa: PLC0415
    return (inbox, inbox_due)


def _inbox_core():
    """`canopy_runner.inbox` + `.inbox_due`, imported lazily off the clone."""
    return _lazy_import("canopy_runner.inbox", _import_inbox,
                        "inbox reader disabled: this box will not read mail")


class _InboxClient:
    """The one method `check_inbox` needs, over this runner's own `_api`.

    Deliberately a shim rather than a shared client class: the two runners differ in
    transport (this one has `_api`, the laptop has a Client object), and the
    thing worth sharing is the READING logic, not the plumbing under it.
    """

    def __init__(self, runner_id: str) -> None:
        self._runner_id = runner_id

    def enqueue_turn(self, agent_slug: str, origin: str, idempotency_key: str, *,
                     prompt: str = "", origin_ref: dict | None = None,
                     routing: str = "prefer_local") -> dict:
        status, payload = _api("POST", "/turns/", {
            "agent_slug": agent_slug, "origin": origin,
            "idempotency_key": idempotency_key, "prompt": prompt,
            "origin_ref": origin_ref or {}, "routing": routing,
        })
        # 201 = new, 200 = idempotent hit. The caller logs the difference so a
        # re-poll of the same unread mail reads as "nothing new", not fresh work.
        return {**(payload or {}), "_created": status == 201}

    # The automatic replies canopy-web could not send, leased
    # to this box for the mailboxes it reads; `canopy_runner.admission_notices`.
    def claim_admission_notices(self, runner_id: str, mailboxes: dict) -> list:
        status, payload = _api("POST", f"/runners/{runner_id}/admission-notices",
                               {"mailboxes": mailboxes})
        if status != 200:
            raise RuntimeError(f"admission-notices lease: HTTP {status}")
        return (payload or {}).get("notices", [])

    def report_admission_notice(self, runner_id: str, notice_id: int, outcome: str,
                                detail: str = "") -> bool:
        status, payload = _api("POST", f"/runners/{runner_id}/admission-notices/{notice_id}",
                               {"outcome": outcome, "detail": detail})
        return status == 200 and bool((payload or {}).get("ok"))


#: slug -> (fetched_at, the INSTANCE's mailbox per canopy-web, "" for none).
_INSTANCE_MAILBOX: dict = {}
_INSTANCE_MAILBOX_TTL_SECONDS = 600


def _instance_mailbox(slug: str) -> str:
    """The mailbox canopy-web records for THIS instance of the agent
    (`Agent.email`), or "" when it records none. Cached briefly; on a failed
    lookup the last known answer is kept rather than dropping a live inbox."""
    now = time.time()
    hit = _INSTANCE_MAILBOX.get(slug)
    if hit and now - hit[0] < _INSTANCE_MAILBOX_TTL_SECONDS:
        return hit[1]
    status, body = _api("GET", f"/{slug}/", prefix="/api/agents")
    if status != 200 or not isinstance(body, dict):
        return hit[1] if hit else ""
    mailbox = str(body.get("email") or "").strip()
    _INSTANCE_MAILBOX[slug] = (now, mailbox)
    return mailbox


def _agent_mailboxes() -> dict:
    """{agent_slug: {"account": ..., "client": ...}} for the agents this box runs.

    THE MAILBOX IS THE INSTANCE'S, from canopy-web (`Agent.email`) — never the
    repo's. An agent's repo is its DEFINITION, shared by every instance of it
    (apps/agents/definition.py), so its `config/agent.json` names the same
    address for all of them: two ACE instances on two boxes would both poll
    ace@ and enqueue its mail as their own turns. An instance
    with no mailbox recorded in canopy is not polled at all, rather than
    inheriting the definition's.

    The gog CLIENT still comes from the clone: that is the definition's intent
    (which OAuth app its turns present), and `_resolve_mailbox_clients` replaces
    it with the one whose token actually authenticates before anything is read.
    """
    boxes: dict = {}
    for slug in [s.strip() for s in AGENT_SLUGS.split(",") if s.strip()]:
        cfg = pathlib.Path(AGENT_ROOT) / slug / "config" / "agent.json"
        try:
            data = json.loads(cfg.read_text())
        except Exception:  # noqa: BLE001 — no clone yet: nothing provisioned to read with
            continue
        account = _instance_mailbox(slug)
        if not account:
            continue
        declared = (data.get("email") or "").strip()
        if declared and declared.lower() != account.lower():
            _log(f"inbox {slug}: its repo names {declared}, but this instance's mailbox in "
                 f"canopy-web is {account} — polling {account}")
        # No declaration means the fleet's shared client, never one named after
        # the agent — that exists for nobody.
        client = (data.get("gog_client") or "").strip() or FLEET_GOG_CLIENTS[0]
        boxes[slug] = {"account": account, "client": client}
    return boxes


_INBOX_STAMPS: dict = {}

#: account -> the gog client whose token PROVED it can read that mailbox. Filled
#: by `_resolve_mailbox_clients`, evicted by `_drain_inbox` when a check fails
#: so a rotated token is re-probed on the next tick rather than mourned forever.
_GOG_CLIENT_LIVE: dict = {}

#: account -> whether the last probe of it found a client that reads it. Empty
#: until the first probe, which is what lets the heartbeat say "unknown" (omit
#: the field) rather than "reads nothing" before the box has looked.
_MAILBOX_READABLE: dict = {}


def mailboxes_readable() -> list | None:
    """The addresses this box PROVED it can read, for the heartbeat; None before
    the first probe. The doorbell rings only runners whose list holds the rung
    address (or that never reported one)."""
    if not _MAILBOX_READABLE:
        return None
    return sorted(a.lower() for a, ok in _MAILBOX_READABLE.items() if ok)


def _gog_config_dir(slug: str = "") -> pathlib.Path:
    """gog's own config dir on Linux — `slug`'s own home on a box with a runner secret
    (`gog_env`), else $GOG_HOME, else $XDG_CONFIG_HOME/gogcli, else ~/.config/gogcli.
    Mirrors bootstrap_agents.sh `gog_config_dir`."""
    own = gog_env(slug).get("GOG_HOME") if slug else ""
    if own:
        return pathlib.Path(own)
    home = os.environ.get("GOG_HOME", "").strip()
    if home:
        return pathlib.Path(os.path.expanduser(home))
    base = os.environ.get("XDG_CONFIG_HOME", "").strip() or os.path.join(
        os.path.expanduser("~"), ".config")
    return pathlib.Path(base) / "gogcli"


#: The fleet's two Google OAuth clients — one app, two ways to sign in, either of
#: which serves every agent (canopy agent_email.FLEET_CLIENTS, the same order).
FLEET_GOG_CLIENTS = ("canopy", "canopy-web")


def _candidate_gog_clients(account: str, declared: str, slug: str = "") -> list:
    """Every client this box could present for `account`, most likely first.

    Order: what the agent's config declares; what gog's own `account_clients`
    map says (bootstrap writes it); then every `credentials-<client>.json` in the
    config dir. None of these is authoritative on its own — a token is minted FOR
    a client and only that client can use it — so the list is a search order,
    not an answer. `_resolve_mailbox_clients` asks the token.
    """
    cfg_dir = _gog_config_dir(slug)
    # The fleet clients right behind the declaration — those this box holds the
    # credentials for: `canopy` (a laptop's gog login) and `canopy-web` (canopy-web's
    # "Connect Google mailbox" button) are one app, and either serves the agent.
    order = [declared, *(c for c in FLEET_GOG_CLIENTS
                         if (cfg_dir / f"credentials-{c}.json").is_file())]
    try:
        data = json.loads((cfg_dir / "config.json").read_text())
        order.append((data.get("account_clients") or {}).get(account) or "")
    except Exception:  # noqa: BLE001 — no map yet is a normal first-boot state
        pass
    try:
        for f in sorted(cfg_dir.glob("credentials-*.json")):
            order.append(f.name[len("credentials-"):-len(".json")])
    except Exception:  # noqa: BLE001
        pass
    seen: list = []
    for c in order:
        c = (c or "").strip()
        if c and c not in seen:
            seen.append(c)
    return seen


def _resolve_mailbox_clients(boxes: dict, probe) -> dict:
    """Replace each mailbox's DECLARED gog client with the one that AUTHENTICATES.

    `probe(account, client)` makes one real gog call and raises if the token
    under `client` cannot read `account`. The first candidate that succeeds is
    cached in `_GOG_CLIENT_LIVE`; a mailbox no candidate can open is dropped
    from the returned map with one log line naming what was tried.

    Why a probe and not a lookup: every agent's config declares the shared
    `canopy` client, but on this box echo's live token sits under `echo` (and
    ace's `ace` token is expired, so ace only works under `canopy`). Neither
    config/agent.json nor gog's account_clients map gets both right —
    bootstrap_agents.sh spells out why. Trusting the declaration is wrong: the
    token is the only authority.
    """
    resolved: dict = {}
    for slug, box in boxes.items():
        account = (box.get("account") or "").strip()
        declared = (box.get("client") or "").strip()
        live = _GOG_CLIENT_LIVE.get(account)
        if not live:
            tried = _candidate_gog_clients(account, declared, slug)
            for client in tried:
                try:
                    probe(account, client)
                except Exception:  # noqa: BLE001 — this candidate cannot open it
                    continue
                live = client
                _GOG_CLIENT_LIVE[account] = client
                _MAILBOX_READABLE[account] = True
                if client != declared:
                    _log(f"inbox {slug}: token for {account} lives under client "
                         f"{client!r}, config declares {declared!r} — reading "
                         f"with {client!r}")
                break
            if not live:
                _MAILBOX_READABLE[account] = False
                _log(f"inbox {slug}: no gog client can read {account} "
                     f"(tried: {', '.join(tried) or 'none'})")
                continue
        resolved[slug] = {**box, "client": live}
    return resolved


def _drain_inbox(runner_id: str) -> None:
    """Check every mailbox that is due — rung by the doorbell, or timed out.

    Modelled on `_drain_mint`: polled from the same tick, and every failure is
    logged rather than raised, because a mailbox whose auth died must not take
    the turn loop down with it.
    """
    core = _inbox_core()
    if core is None:
        return
    inbox_mod, inbox_due = core
    boxes = _agent_mailboxes()
    if not boxes:
        return
    try:
        rung = inbox_due.take_pending()
        # Resolve only the mailboxes that are DUE, so a mailbox nobody rang and
        # whose timer has not elapsed costs no gog call this tick.
        due_declared = inbox_due.due(boxes, _INBOX_STAMPS, now=time.time(),
                                     interval=INBOX_POLL_SECONDS, rung=rung)
        boxes = {
            **{s: b for s, b in boxes.items() if s not in due_declared},
            # One agent at a time: each probe runs gog in THAT agent's own home with
            # its own keyring password (`_gog_runner`), never a box-wide one.
            **{k: v for s in due_declared for k, v in _resolve_mailbox_clients(
                {s: boxes[s]},
                lambda account, client, _s=s: inbox_mod.search_threads(
                    account, client, max_threads=1,
                    **({"runner": _gog_runner(_s)} if gog_env(_s) else {})),
            ).items()},
        }
        # A mailbox no client could open is stamped like any other failure, or
        # it is re-probed every tick.
        for slug in due_declared:
            if slug not in boxes:
                _INBOX_STAMPS[slug] = time.time()
        due = inbox_due.due(boxes, _INBOX_STAMPS, now=time.time(),
                            interval=INBOX_POLL_SECONDS, rung=rung)
        rung_slugs = {
            slug for slug in boxes
            if (boxes[slug].get("account") or "").strip().lower() in rung
        }
        client = _InboxClient(runner_id)
        for slug in due:
            box = boxes[slug]
            try:
                res = inbox_mod.check_inbox(
                    client, slug, mailbox=box["account"], gog_client=box["client"],
                    discovered_by=inbox_due.discovered_by(slug, rung_slugs),
                    **({"runner": _gog_runner(slug)} if gog_env(slug) else {}),
                )
                if res.get("new"):
                    _log(f"inbox {slug}: {len(res['new'])} new turn(s) "
                         f"({inbox_due.discovered_by(slug, rung_slugs)})")
                rows = res.get("rows") or {}
                for tid in res.get("archived") or []:
                    _log(f"inbox {slug}: {tid} archived -> {rows.get(tid, '?')}")
                for tid, err in (res.get("archive_errors") or {}).items():
                    _log(f"inbox {slug}: {tid} -> {rows.get(tid, '?')}: archive failed, "
                         f"left unread ({err})")
            except Exception as exc:  # noqa: BLE001
                _log(f"inbox {slug}: check failed ({exc})")
                # Whatever the failure said, the client is proved again next time:
                # a token Google refuses is not always worded "No auth", and one
                # kept in the cache would be presented, and its mailbox reported
                # readable, forever.
                _GOG_CLIENT_LIVE.pop(box.get("account"), None)
                if "no auth" in str(exc).lower():
                    _MAILBOX_READABLE[box.get("account")] = False
            finally:
                # Stamp even on failure, or a broken mailbox is retried every tick.
                _INBOX_STAMPS[slug] = time.time()
        # The automatic replies canopy-web could not send for these mailboxes,
        # with the client each was just proved to read with.
        if due:
            try:
                from canopy_runner import admission_notices  # noqa: PLC0415

                if any(gog_env(s) for s in due):
                    for s in due:  # each agent's mail with its own gog home and password
                        admission_notices.deliver(client, runner_id, {s: boxes[s]}, log=_log,
                                                  runner=_gog_runner(s))
                else:
                    admission_notices.deliver(client, runner_id, {s: boxes[s] for s in due}, log=_log)
            except Exception as exc:  # noqa: BLE001
                _log(f"admission notices: {exc}")
    except Exception as exc:  # noqa: BLE001
        _log(f"inbox drain error: {exc}")


# ── session continuity (resolve-session / record-session round-trip) ───────
def _session_thread_key(turn: dict) -> str:
    """The key resolve-session/record-session use for a SESSION-targeted turn, or
    "" for an agent/project turn. apps/canopy_sessions/services.py always stamps
    BOTH `thread_key` and `chat_session_id` together on a chat send's origin_ref;
    `thread_key` is what the RPCs key on (it can be "emdash:<task>" for a
    runner-discovered binding, unlike `_chat_session_id`, which is always the
    canopy Session's own id — that's what `_turn_cwd` keys the workdir on)."""
    ref = turn.get("origin_ref") or {}
    session_id = _chat_session_id(turn)
    if not session_id:
        return ""
    return ref.get("thread_key") or session_id


def _agent_session_title(turn: dict) -> str:
    """A readable name for an agent turn's session: its email's subject, else its
    schedule's name, else the first line of its prompt with any leading slash
    command and its flags removed ("/ace:turn --thread 1a0f…" is not a name).
    "" when nothing readable is left; the server
    names it then (harness.services.turn_session_title, which also decides)."""
    ref = turn.get("origin_ref") or {}
    for key in ("subject", "schedule_name"):
        name = ref.get(key)
        if isinstance(name, str) and name.strip():
            return name.strip()[:200]
    for line in str(turn.get("prompt") or "").splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("/"):
            words = line.split()[1:]
            while words and words[0].startswith("-"):
                words = words[2:] if len(words) > 1 and "=" not in words[0] and not words[1].startswith("-") else words[1:]
            line = " ".join(words).lstrip("—–-:· ").strip()
        return line[:200]
    return ""


def _agent_thread_key(turn: dict) -> str:
    """The thread an AGENT turn records its session under — the SAME key the
    laptop runner derives (canopy_runner execute.py / session_naming.py
    `_thread_key`; `runner/canopy_runner/tests/test_thread_key_parity.py` pins the
    two together, since this stdlib-only file cannot import that package). ""
    for a chat or project turn.

    - origin_ref names a conversation (`thread_key`, else `thread_id` — an email
      turn's Gmail thread): that key, so every turn on the thread continues ONE
      session (`_session_resume_plan` resumes it, `_adopt_resume_transcript`
      carries its transcript into the new turn's worktree). A cloud agent turn
      that always took `<agent>:<turn id>` would open four cold sessions for one Hal
      alarm thread re-dispatched four times while the laptop continued one.
    - otherwise (a schedule's fire, a board turn, a dispatch with no key):
      `<agent>:<turn id>`, one fresh session per turn. That is the guard that
      a keyless turn must never sink into a shared, live session.

    A confined (caller's) turn's key carries `#<profile name>`, as the laptop's
    does, so it is never the staff session on the same thread."""
    if _chat_session_id(turn):
        return ""
    slug = turn.get("agent_slug") or ""
    turn_id = str(turn.get("id") or "")
    if not slug or not turn_id:
        return ""
    explicit = _explicit_thread(turn)
    key = explicit or f"{slug}:{turn_id}"
    cap = _confined_profile(turn)
    return f"{key}#{cap.get('name') or 'none'}" if cap is not None else key


def _explicit_thread(turn: dict) -> str:
    """The conversation an agent turn's origin names (`thread_key`, else
    `thread_id`), or "" for a self-contained turn."""
    ref = turn.get("origin_ref") or {}
    return str(ref.get("thread_key") or ref.get("thread_id") or "")


# Claude Code resolves a `--resume <id>` target by cwd, not by id alone: the
# transcript lives at ~/.claude/projects/<cwd with '/','.' -> '-'>/<id>.jsonl.
# Mirrors runner/canopy_runner/canopy_runner/transcript.py's
# `encode_project_dir` (duplicated, not imported: that package pulls in
# non-stdlib deps and this runner is deliberately stdlib-only).
CLAUDE_PROJECTS_HOME = pathlib.Path.home() / ".claude" / "projects"


def _encode_project_dir(cwd: pathlib.Path) -> str:
    """Claude Code's ~/.claude/projects/<name> encoding: '/', '.' and '_' -> '-'.

    The underscore matters: a cwd containing one would otherwise resolve
    to a directory that does not exist, so the session silently has no
    transcript at all. Byte-identical to
    packages/canopy_transcript/canopy_transcript/paths.py::encode_project_dir —
    keep the two in step (this file ships to the box as a single file, which is
    why the duplication exists). '\\' and ':' are Claude Code's Windows
    separators (see paths.py).
    """
    return (str(cwd).replace("\\", "-").replace(":", "-")
            .replace("/", "-").replace(".", "-").replace("_", "-"))


def _adopt_resume_transcript(cwd: pathlib.Path, session_id: str, agent_slug: str) -> bool:
    """Make a session started by an AGENT turn resumable from a CHAT turn.

    An agent turn runs in its own worktree of the agent's clone; a reply sent
    into that turn's chat is a session turn, which runs in the chat's own
    WORK_DIR/sessions/<id>. Claude Code finds a `--resume` / `session/load`
    target by the cwd-derived project directory, so the session the agent turn
    wrote was invisible from there: `_resume_target_exists` said no, and the
    reply started fresh with none of the turn's context.

    Copies the transcript into this cwd's project directory when it is missing
    here and present where the agent turn ran. A copy, not a move: that copy is
    the record the original turn's stream was read from. After
    this, the resume, the stream tail (`_session_transcript_path` checks this
    cwd first) and every later reply all use this cwd's copy. True if copied."""
    if not session_id or _resume_target_exists(cwd, session_id):
        return False
    if not agent_slug or _safe_session_dirname(agent_slug) != agent_slug:
        return False
    # Looked up, not derived: each agent turn runs in its own
    # worktree (`_agent_session_transcript`), and older ones ran in the clone.
    src = _agent_session_transcript(agent_slug, session_id)
    dst = CLAUDE_PROJECTS_HOME / _encode_project_dir(cwd) / f"{session_id}.jsonl"
    try:
        if src is None:
            return False
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)
    except OSError as exc:
        _log(f"warn: could not adopt session {session_id[:8]} into {cwd}: {exc}")
        return False
    _log(f"adopted session {session_id[:8]} from {agent_slug}'s turn into {cwd}")
    return True


class ForkError(RuntimeError):
    """A fork could not be cut on this box; the message says why."""


def _cut_fork(cwd: pathlib.Path, fork: dict, agent_slug: str) -> str:
    """Start a forked chat's Claude session: the first `fork["records"]` records of
    the source session's transcript (counted as canopy_transcript.read_records
    counts them — canopy-web's ordinals), written under a new session id in this
    cwd's project directory, where `--resume` / `session/load` look. Returns the id.

    The source ran in this same directory (`_turn_cwd` keys a fork on it), so its
    transcript is here — or, for a session an agent turn started and no chat reply
    has adopted yet, in that turn's worktree."""
    ct = _transcript_core()
    source, records = fork.get("session_key") or "", int(fork.get("records") or 0)
    if ct is None:
        raise ForkError("canopy_transcript is not installed on this runner")
    src = ct.resolve_cli_transcript(cwd, source, claude_home=CLAUDE_PROJECTS_HOME)
    if src is None and agent_slug and _safe_session_dirname(agent_slug) == agent_slug:
        src = _agent_session_transcript(agent_slug, source)
    if src is None:
        raise ForkError(f"session {source} has no transcript on this box")
    kept = ct.read_records(src)[:records]
    if len(kept) < records:
        raise ForkError(f"session {source}'s transcript has {len(kept)} records, not {records}")
    sid = str(uuid.uuid4())
    dst = CLAUDE_PROJECTS_HOME / _encode_project_dir(cwd) / f"{sid}.jsonl"
    dst.parent.mkdir(parents=True, exist_ok=True)
    dst.write_text("".join(json.dumps({**r, "sessionId": sid} if "sessionId" in r else r) + "\n"
                           for r in kept))
    _log(f"forked session {source[:8]} at {records} records into {sid[:8]} in {cwd}")
    return sid


def _resume_target_exists(cwd: pathlib.Path, session_id: str) -> bool:
    """Whether claude actually has a transcript to `--resume` for (cwd, session_id)
    — the cheap, local equivalent of runner/canopy_runner/execute.py's
    verify-before-reuse (it reads emdash's DB to confirm a task exists before
    driving it; this reads the filesystem to confirm a transcript exists before
    resuming it). Never guesses: a missing file, or any OSError while checking,
    is treated as "not resumable" so the caller falls back to a fresh spawn
    instead of a doomed `--resume` invocation."""
    if not session_id:
        return False
    try:
        return (CLAUDE_PROJECTS_HOME / _encode_project_dir(cwd) / f"{session_id}.jsonl").is_file()
    except OSError:
        return False


def _session_resume_plan(runner_id: str, turn: dict) -> str:
    """Ask the server whether a PRIOR turn on this same canopy Session left a CLI
    session id this runner can `--resume`. Returns that id, or "" for a fresh
    spawn (brand new thread, a different runner/host owns the hint, or the turn
    is not a session turn at all).

    Reuses the existing resolve-session RPC (apps/harness/api.py) rather than a
    new endpoint — `RunnerBinding.session_key` is documented as "engine-agnostic
    ... was emdash_task", so a raw claude CLI session id is exactly the kind of
    handle it was generalized to carry. The originating plan for this work named
    a `canopy_sessions.Session.cli_session_id` column for this purpose — no such
    field or docstring exists anywhere in the codebase (confirmed by grep before
    writing this), so this deliberately reuses the field that DOES exist and is
    fully wired end to end, rather than adding a new column/service change.

    An agentless AND projectless session (legal per the Session model, but not
    something resolve-session's tenant gate accepts today) degrades silently to
    fresh-per-turn here rather than failing the turn.
    """
    thread_key = _session_thread_key(turn)
    agent_turn = False
    if not thread_key and _explicit_thread(turn) and _confined_profile(turn) is None:
        # An agent turn on a named conversation (an email thread) continues the
        # session the thread's last turn on THIS box left. A keyless turn's key is
        # its own id — nothing to resume — and a confined turn never resumes.
        thread_key = _agent_thread_key(turn)
        agent_turn = bool(thread_key)
    if not thread_key:
        return ""
    agent_slug = turn.get("agent_slug") or ""
    project = turn.get("project") or ""
    if not agent_slug and not project:
        return ""
    body: dict = {"thread_key": thread_key}
    if agent_turn and turn.get("id"):
        # Lets the server refuse a session another turn is executing in.
        body["turn_id"] = str(turn["id"])
    if project:
        body["project"] = project
        body["workspace"] = turn.get("workspace_slug") or ""
    else:
        body["agent_slug"] = agent_slug
    status, plan = _api("POST", f"/runners/{runner_id}/resolve-session", body)
    if status != 200 or not plan:
        return ""
    # A forked chat: which chat's directory it runs in (its source's, so they share
    # a worktree), and on its first turn the cut to start from (_cut_fork).
    # Only a chat in the fork's own lineage (canopy's `parent_session` column, never
    # anything a caller set) — so no turn runs in someone else's directory.
    worktree = plan.get("worktree_of") or ""
    if worktree and worktree in (plan.get("fork_lineage") or ()):
        turn["_worktree_of"] = worktree
    if plan.get("fork"):
        turn["_fork"] = plan["fork"]
    key = plan.get("session_key") or plan.get("emdash_task_id") or ""
    if plan.get("reuse") and key:
        return key
    return ""


def _record_session_resume(runner_id: str, turn: dict, cli_session_id: str) -> None:
    """Persist this turn's real CLI session id as the thread's engine handle, so
    a LATER turn on the same canopy Session can `--resume` it (see
    `_session_resume_plan`). Best-effort: a failure here only degrades the NEXT
    turn to a fresh spawn, never this one — logged, never raised.

    For an AGENT turn (`_agent_thread_key`) this is what gives the turn a canopy
    Session at all: record-session creates an origin=runner Session + binding
    for a thread it has not seen. Called the moment the executor learns the CLI
    session id (`_announce_session`), not after the turn, so the binding exists
    while the turn runs and `_sync_session_streams` tails it live.

    Sends BOTH `session_key` (what's actually read back today, via
    RunnerBinding.session_key) and `session_id` (the wire-compat field already
    threaded through RecordSessionIn -> services.record_session, currently
    accepted and silently discarded there) — if a `Session`-level column for
    this is ever added and wired server-side, this call starts populating it
    with zero runner-side changes; see `_session_resume_plan`'s docstring for
    why no such column exists today despite the originating plan naming one.
    """
    agent_thread = _agent_thread_key(turn)
    thread_key = _session_thread_key(turn) or agent_thread
    if not thread_key or not cli_session_id:
        return
    agent_slug = turn.get("agent_slug") or ""
    project = turn.get("project") or ""
    if not agent_slug and not project:
        return
    body: dict = {
        "thread_key": thread_key,
        "session_key": cli_session_id,
        "session_id": cli_session_id,
    }
    if agent_thread and thread_key == agent_thread:
        # The key is a Claude session UUID; give the new Session a name a person
        # can find in Chats. (A chat turn's session already has its own title.)
        body["title"] = _agent_session_title(turn)
    if turn.get("id"):
        # Stamp the TURN's key now, not at finish: the agent posts its close-out
        # before the turn ends, and the close-out finds its turn by this key.
        body["turn_id"] = str(turn["id"])
    if project:
        body["project"] = project
        body["workspace"] = turn.get("workspace_slug") or ""
    else:
        body["agent_slug"] = agent_slug
    try:
        status, _ = _api("POST", f"/runners/{runner_id}/record-session", body)
        if status != 200:
            _log(f"record-session turn={str(turn.get('id', ''))[:8]} -> {status}")
        else:
            # A new binding moves no sync version, and its live tail starts from
            # `/sync`'s stream list: read it whole on the next pass.
            sync_refresh()
    except Exception as exc:  # noqa: BLE001 — never let this fail the turn
        _log(f"record-session turn={str(turn.get('id', ''))[:8]} raised: {exc}")


# ── REST fallback loop (poll) ───────────────────────────────────────────────
# ── Concurrent turn execution ───────────────────────────────────────────────
#
# Turns do not execute serially on the claim loop: a box serving five agents
# would otherwise drain their turns one at a time, blocked inside run_claude()
# until `claude -p` exits. The laptop runner registers a chat turn and pumps it
# across ticks while it keeps heartbeating and claiming.
#
# The session's RECORD is the transcript (`_ship_transcript_rows`), not stdout, so
# the read loop is load-bearing only for this turn's own completion, and the whole
# turn runs off the claim path on its own thread.
#
# Thread-per-turn rather than the laptop's single-threaded pump, deliberately:
# run_claude() already runs its own flusher and lease threads and has careful
# lock ordering, so wrapping it is a contained change, where making it
# non-blocking would be a rewrite of the most delicate function in this file.
# The cloud box has no CDP/emdash work to interleave with, which is the only
# reason the laptop needs a pump.
#
# WS SAFETY: workers always emit and finish over REST (`_api`), never over the
# shared WebSocket — `_ws_request` is not safe to call from several threads on
# one socket, the same constraint `_start_lease_renewal` already documents.
#
# MEMORY is the real ceiling, not the turn count. A turn is Claude Code plus its
# ACP adapter (600-700 MB measured) plus whatever the agent runs — a test suite,
# an npm build. On a small box (e.g. 3.8 GB, no swap) a flat cap of 4 runs out
# of memory, and each kernel OOM kill takes every in-flight turn down with it.
#
# So the box decides from its memory AS IT IS, not from a count: a turn holds anything from
# 0.7 GB to 11 GB, so no number of turns is right. It starts one when the memory free now
# holds that turn and still leaves the floor (`_claimable_kb`), and work is not already
# waiting on memory (`_memory_stalled`). Both are read for the whole machine, so several
# runners on one share it without agreeing on anything. A turn it does not take stays queued
# for a sibling, and grows the fleet. What a running turn then uses is not limited: a spike is
# the kernel's to absorb (swap) or end (`OOMPolicy=continue`: the process, not the turn).
#: What a new turn holds soon after it starts, before any work of its own.
NEW_TURN_KB = int(os.environ.get("NEW_TURN_KB", str(1024 * 1024)))
#: A turn younger than this may not hold that yet, so what it still lacks counts as taken.
#: Without it a burst of claims would all be judged on the same free memory.
NEW_TURN_SECONDS = 90.0
#: Left free beside a new turn, for the ones already running.
CLAIM_MIN_AVAILABLE_KB = int(os.environ.get("CLAIM_MIN_AVAILABLE_KB", str(1024 * 1024)))
#: No new turn while something waited on memory for this share (%) of the last 10 seconds.
CLAIM_MAX_MEMORY_WAIT_PCT = float(os.environ.get("CLAIM_MAX_MEMORY_WAIT_PCT", "10"))
#: Only a guard against a runaway (`MAX_CONCURRENT_TURNS`): well below what any turn holds, so
#: memory says no first.
TURN_CEILING_KB = 512 * 1024


def _read_meminfo() -> str:
    try:
        return pathlib.Path("/proc/meminfo").read_text()
    except OSError:
        return ""


def _meminfo_kb(meminfo: str, key: str) -> int | None:
    for line in meminfo.splitlines():
        if line.startswith(f"{key}:"):
            try:
                return int(line.split()[1])
            except (IndexError, ValueError):
                return None
    return None


def _default_max_concurrent(meminfo: str) -> int:
    """The runaway guard: one turn per TURN_CEILING_KB of RAM, at least 1. 4 when the box's
    memory can't be read, as nothing else then holds it back."""
    total = _meminfo_kb(meminfo, "MemTotal")
    if not total:
        return 4
    return max(1, total // TURN_CEILING_KB)


def _still_growing_kb() -> int:
    """What the turns that just started have yet to take of NEW_TURN_KB each."""
    now = time.monotonic()
    with _TURNS_LOCK:
        young = [t for t, at in _STARTED_AT.items() if now - at < NEW_TURN_SECONDS]
    with _TURN_MEMORY_LOCK:
        held = [int((_TURN_MEMORY.get(t) or {}).get("now_kb") or 0) for t in young]
    return sum(max(0, NEW_TURN_KB - kb) for kb in held)


def _claimable_kb() -> int | None:
    """Memory a new turn could have: free now, less what turns that just started will still
    take. None when it cannot be read."""
    avail = _meminfo_kb(_read_meminfo(), "MemAvailable")
    return None if avail is None else avail - _still_growing_kb()


def _memory_headroom_ok() -> bool:
    """Room for one more turn beside the floor. Unknown never blocks — the ceiling
    still applies, and a box that can't read /proc must keep working."""
    room = _claimable_kb()
    return room is None or room >= NEW_TURN_KB + CLAIM_MIN_AVAILABLE_KB


def _memory_stalled() -> float | None:
    """The share of the last 10 seconds something waited on memory, when that is too much to
    add a turn to; else None (also when the kernel does not say)."""
    waited = _pressure("memory", "avg10")
    return waited if waited is not None and waited >= CLAIM_MAX_MEMORY_WAIT_PCT else None


#: Don't START a turn with less than this free on the root volume (DISK_PATH). A turn
#: on a full volume dies partway, when its CLI cannot write its session file (the ACP
#: adapter exits non-zero with nothing on stderr), after it may have done part of the
#: work. Left queued, the turn goes to a box with room. The sweep still runs beside the
#: turns in flight (`_yield_to_turns`), so the box claims again once space is back.
CLAIM_MIN_FREE_DISK_BYTES = int(os.environ.get("CLAIM_MIN_FREE_DISK_BYTES", str(2 * 1024 ** 3)))


def _disk_free_bytes() -> int | None:
    """Bytes free to this user on the root volume; None when it cannot be read."""
    try:
        return shutil.disk_usage(DISK_PATH).free
    except OSError:
        return None


def _disk_headroom_ok() -> bool:
    """Enough free disk to start another turn. Unknown never blocks."""
    free = _disk_free_bytes()
    return free is None or free >= CLAIM_MIN_FREE_DISK_BYTES


# ── stray npm ───────────────────────────────────────────────────────────────
# `claude plugin install|update` stages a plugin in `<version>.tmp~<hex>` and runs
# `npm ci` there. When npm has not finished after 60 seconds, Claude Code reports
# success, deletes the staging dir, and LEAVES npm running: it is reparented to init
# and keeps retrying a registry it cannot reach. On an egress-locked box that is
# forever, at ~1.5 GiB each, so two canopy releases are enough to put a 4 GiB box
# under the claim memory floor. The bootstrap's process group is now swept when it
# exits (`_sweep_group`), and npm runs offline on a locked box (`_npm_offline_when_locked`);
# this is the backstop for whatever else an installer leaves: npm in a deleted
# directory is nobody's, and npm in the plugin cache past every installer's timeout
# (Claude Code 60s, canopy's updater 180s, `canopy agent prepare` 600s) is abandoned.

#: Seconds an npm working in ~/.claude/plugins may run before it counts as abandoned.
STRAY_NPM_MAX_SECONDS = int(os.environ.get("STRAY_NPM_MAX_SECONDS", "900"))
#: How often the claim gate looks (a /proc scan of this user's processes).
STRAY_NPM_SCAN_SECONDS = 60.0
#: How long the `npm_reaper` check stays amber after it last reaped.
STRAY_NPM_WARN_SECONDS = 6 * 3600
PROC_ROOT = pathlib.Path("/proc")
_STRAY_NPM: dict = {"scanned": 0.0, "reaped_at": 0.0, "detail": ""}


def _proc_read(pid: str, name: str, proc: pathlib.Path) -> str:
    try:
        return (proc / pid / name).read_text(errors="replace")
    except OSError:
        return ""


def _is_npm(cmdline: str) -> bool:
    """npm retitles itself ("npm ci"), so its argv reads "npm ci"; an un-retitled one is
    `node …/npm-cli.js ci`."""
    words = cmdline.replace("\0", " ").split()
    return bool(words) and (words[0] in ("npm", "npm ci", "npm install")
                            or os.path.basename(words[0]) == "npm"
                            or any(w.endswith("npm-cli.js") for w in words[:3]))


def find_stray_npm(*, proc: pathlib.Path | None = None, uid: int | None = None,
                   plugins: pathlib.Path | None = None,
                   max_age: float | None = None) -> list[dict]:
    """This user's npm processes no installer is waiting for, each with its descendants
    (the install scripts it spawned): [{"pid", "age", "rss_kb", "cwd", "why", "kids"}]."""
    proc = PROC_ROOT if proc is None else proc
    uid = os.getuid() if uid is None else uid
    plugins = (pathlib.Path.home() / ".claude" / "plugins") if plugins is None else plugins
    max_age = STRAY_NPM_MAX_SECONDS if max_age is None else max_age
    try:
        uptime = float(_proc_read("", "uptime", proc).split()[0])
        pids = [p.name for p in proc.iterdir() if p.name.isdigit()]
    except (OSError, IndexError, ValueError):
        return []
    tck = os.sysconf("SC_CLK_TCK") if hasattr(os, "sysconf") else 100
    parent: dict[str, str] = {}
    found = []
    for pid in pids:
        stat = _proc_read(pid, "stat", proc)
        fields = stat.rsplit(")", 1)[-1].split()
        if len(fields) < 20:
            continue
        parent[pid] = fields[1]
        try:
            if (proc / pid).stat().st_uid != uid:
                continue
        except OSError:
            continue
        if not _is_npm(_proc_read(pid, "cmdline", proc)):
            continue
        try:
            cwd = os.readlink(proc / pid / "cwd")
        except OSError:
            continue
        age = max(0.0, uptime - int(fields[19]) / tck)
        if cwd.endswith(" (deleted)"):
            why = "its directory was deleted"
        elif (cwd == str(plugins) or cwd.startswith(str(plugins) + "/")) and age > max_age:
            why = f"in the plugin cache for {_span(age)}, past every installer's timeout"
        else:
            continue
        rss = next((int(line.split()[1]) for line in _proc_read(pid, "status", proc).splitlines()
                    if line.startswith("VmRSS:") and len(line.split()) > 1), 0)
        found.append({"pid": int(pid), "age": age, "rss_kb": rss, "cwd": cwd, "why": why})
    for hit in found:
        kids, todo = [], [str(hit["pid"])]
        while todo:
            p = todo.pop()
            for child, ppid in parent.items():
                if ppid == p and child not in kids:
                    kids.append(child)
                    todo.append(child)
        hit["kids"] = [int(k) for k in kids]
    return found


def reap_stray_npm(**kw) -> list[dict]:
    """SIGKILL every stray npm and what it spawned; return what was reaped, logged."""
    reaped = []
    for hit in find_stray_npm(**kw):
        for pid in [*hit["kids"], hit["pid"]]:
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
        reaped.append(hit)
        _log(f"reaped stray npm pid {hit['pid']} ({hit['rss_kb'] / _GIB_KB:.1f} GiB, "
             f"{_span(hit['age'])} old, {len(hit['kids'])} child(ren)): {hit['why']} — {hit['cwd']}")
    return reaped


def _reap_stray_npm_if_due(*, force: bool = False) -> None:
    """At most once a STRAY_NPM_SCAN_SECONDS (at once when `force`): reap, and report it
    on the `npm_reaper` check — amber for STRAY_NPM_WARN_SECONDS after a reap."""
    mono = time.monotonic()
    if not force and mono - _STRAY_NPM["scanned"] < STRAY_NPM_SCAN_SECONDS:
        return
    _STRAY_NPM["scanned"] = mono
    try:
        reaped = reap_stray_npm()
    except Exception as exc:  # noqa: BLE001 — a scan never costs a claim
        _set_check("npm_reaper", "warn", f"could not scan for stray npm: {exc}")
        return
    now = time.time()
    if reaped:
        gib = sum(h["rss_kb"] for h in reaped) / _GIB_KB
        _STRAY_NPM["reaped_at"] = now
        _STRAY_NPM["detail"] = (
            f"reaped {len(reaped)} stray npm ({gib:.1f} GiB) at "
            f"{time.strftime('%Y-%m-%d %H:%M:%SZ', time.gmtime(now))}: "
            + "; ".join(f"pid {h['pid']}, {_span(h['age'])}, {h['why']} ({h['cwd']})"
                        for h in reaped))
    if _STRAY_NPM["reaped_at"] and now - _STRAY_NPM["reaped_at"] < STRAY_NPM_WARN_SECONDS:
        _set_check("npm_reaper", "warn", _STRAY_NPM["detail"])
    else:
        _set_check("npm_reaper", "ok", "no stray npm")


def _sweep_group(pgid: int, what: str) -> None:
    """Kill whatever is left in the process group `what` led, once it has exited. Claude
    Code's plugin installer leaves its `npm ci` behind in the caller's group (above), and
    nothing a pass starts is meant to outlive it. A group that is already empty is the
    normal case."""
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError):
        return
    except OSError:
        return
    _log(f"killed what {what} left running in its process group")


def _npm_offline_when_locked(env: dict | None = None) -> None:
    """On an egress-locked box npm can reach no registry, so it runs from its cache or
    fails at once (`npm_config_offline`), never retrying for ever. Every child inherits
    it: the bootstrap's `claude plugin update`, canopy's updater, turns. The allow-list
    is NOT widened for npm: that would weaken the lock."""
    env = os.environ if env is None else env
    if bool(str(env.get("RUNNER_EGRESS", "")).strip()):
        env.setdefault("npm_config_offline", "true")


MAX_CONCURRENT_TURNS = int(os.environ.get("MAX_CONCURRENT_TURNS", "")
                           or _default_max_concurrent(_read_meminfo()))

_TURNS_LOCK = threading.Lock()
_IN_FLIGHT: dict[str, object] = {}
#: When each turn this daemon started did (monotonic). Not one it adopted: that has its memory.
_STARTED_AT: dict[str, float] = {}


def _in_flight_ids() -> list[str]:
    """Turn ids currently executing — reported on every heartbeat so the server
    renews all of their leases, not just the newest."""
    with _TURNS_LOCK:
        return sorted(_IN_FLIGHT)


# ── the claim gate ──────────────────────────────────────────────────────────
# The box decides for itself whether to ask for a turn, and none of those
# reasons is visible to canopy-web: a chat turn can sit queued
# behind a box the server sees as online, ready and idle, with only journald
# knowing why. So the ONE gate both claim loops ask is also
# reported on every heartbeat, as the `claim` health check.

#: When the current not-claiming streak began (None while claiming).
_NOT_CLAIMING_SINCE: float | None = None

_GIB_KB = 1024 * 1024


def _span(seconds: float) -> str:
    m = int(seconds // 60)
    if m < 1:
        return "<1m"
    return f"{m}m" if m < 60 else f"{m // 60}h{m % 60:02d}m"


def claim_gate(*, now: float | None = None) -> tuple[bool, str, str]:
    """(claiming, reason, detail): may this box ask for a turn right now, and if
    not, which of its own limits says no. `reason` is "" while claiming, else one
    of setup / turn_cap / memory / disk / token_refused / data_mode. Also records when the
    current not-claiming streak started, which the detail names."""
    global _NOT_CLAIMING_SINCE
    now = time.time() if now is None else now
    in_flight = _in_flight_ids()
    # An installer's abandoned npm holds memory no turn will ever free: reap it before the
    # floor is read, at once when the floor would say no.
    _reap_stray_npm_if_due(force=not _memory_headroom_ok())
    avail = _meminfo_kb(_read_meminfo(), "MemAvailable")
    load = f"{len(in_flight)}/{MAX_CONCURRENT_TURNS} turns in flight"
    free = f"{avail / _GIB_KB:.1f} GiB free" if avail is not None else "free memory unknown"
    if setup := setting_up():
        reason, why = "setup", f"{setup} ({load})"
    elif len(in_flight) >= MAX_CONCURRENT_TURNS:
        reason, why = "turn_cap", (f"at turn cap {len(in_flight)}/{MAX_CONCURRENT_TURNS} "
                                   f"(in flight: {', '.join(t[:8] for t in in_flight)})")
    elif not _memory_headroom_ok():
        growing = _still_growing_kb()
        reason, why = "memory", (
            f"{(avail or 0) / _GIB_KB:.1f} GiB free"
            + (f", {growing / _GIB_KB:.1f} of it for turns just started," if growing else "")
            + f" < the {(NEW_TURN_KB + CLAIM_MIN_AVAILABLE_KB) / _GIB_KB:.1f} GiB a new turn needs ({load})")
    elif (waited := _memory_stalled()) is not None:
        reason, why = "memory", (f"work here waited on memory {waited:.0f}% of the last 10s "
                                 f"({free}, {load})")
    elif not _disk_headroom_ok():
        disk_free = _disk_free_bytes() or 0
        reason, why = "disk", (f"{DISK_PATH} has {disk_free / 1024 ** 3:.1f} GiB free < "
                               f"{CLAIM_MIN_FREE_DISK_BYTES / 1024 ** 3:.1f} GiB floor ({load}); "
                               "see the `disk` check")
    elif _token_refused():
        reason, why = "token_refused", ("canopy-web refused this box's token (401); replace "
                                        "canopy/cloud-runner/canopy-pat and restart")
    elif _data_mode_refused():
        reason, why = "data_mode", (f"RUNNER_DATA_MODE {RUNNER_DATA_MODE!r} is not one canopy "
                                    "knows (see `claude.sensitive_data`)")
    else:
        _NOT_CLAIMING_SINCE = None
        return True, "", f"claiming · {load} · {free}"
    if _NOT_CLAIMING_SINCE is None:
        _NOT_CLAIMING_SINCE = now
    return False, reason, f"not claiming for {_span(now - _NOT_CLAIMING_SINCE)}: {why}"


def _claim_check() -> None:
    claiming, _, detail = claim_gate()
    _set_check("claim", "ok" if claiming else "warn", detail)


def _transcript_core():
    """canopy_transcript, imported lazily and cached.

    Lazy because this module ALSO clones canopy-web (sync_runner_src),
    so at import time the package may not exist on the box yet. Returns None if
    it cannot be imported — the turn still runs and still finishes; only the
    durable transcript rows are skipped, which the laptop path would backfill
    anyway.
    """
    return _lazy_import("canopy_transcript", _import_transcript,
                        "durable transcript rows disabled")


def _spoken_text(block: dict) -> str:
    """What an assistant block says to the reader: text, or the narration newer models
    send as a `thinking` block (canopy_transcript.narration). Text blocks only when that
    package is missing or older than this file."""
    spoken = getattr(_transcript_core(), "spoken_text", None)
    if spoken is not None:
        return spoken(block)
    return (block.get("text") or "") if block.get("type") == "text" else ""


def _import_transcript():
    import canopy_transcript  # noqa: PLC0415
    return canopy_transcript


def _result_note(text: str, turn: dict) -> str:
    """The `result_note` a finish sends: the reply, capped, and — when the cap cut
    it — ending with a marker that says so and links the page holding the whole
    reply (canopy_transcript.result_note). A finish must never
    fail on this: without canopy_transcript it is a bare cut."""
    try:
        if _transcript_core() is not None:
            from canopy_transcript.result_note import cap, turn_url  # noqa: PLC0415

            return cap(text or "", turn_url(BASE_URL, turn))
    except Exception as exc:  # noqa: BLE001
        _log(f"warn: could not mark a cut result note: {exc}")
    return (text or "")[:2000]


#: How long the turn-end ship waits before each retry of a refused or failed post.
SHIP_RETRY_DELAYS = (2.0, 5.0, 10.0)


def _ship_transcript_rows(runner_id: str, turn: dict, cwd, cli_session_id: str,
                          since_record: int = 0) -> bool:
    """Ship this session's transcript rows so a cloud session's durable record is
    the SAME shape as a laptop session's — ordinal-keyed, full fidelity.

    Only meaningful for session-targeted turns: an agent or project turn has no
    canopy Session to stream into. `since_record` is how many of the transcript's
    records canopy-web already holds — the ones a resumed session carried in from
    its earlier turns, or that this turn's live tail already shipped — so only the
    records after it are read into rows and sent, with their ordinals unchanged.
    Sent in chunks (`_post_stream_rows`), never one request: a long resumed
    conversation's rows outgrow the server's request ceiling, and that one refused
    post was the whole reply. A failed post is tried again (`SHIP_RETRY_DELAYS`);
    canopy-web keeps each row once, so a retry adds nothing it already has.
    True when the rows landed (or there were none to send).
    """
    session_id = _chat_session_id(turn)
    if not session_id:
        return True
    ct = _transcript_core()
    if ct is None:
        return False
    path = ct.resolve_cli_transcript(cwd, cli_session_id, claude_home=CLAUDE_PROJECTS_HOME)
    if path is None:
        _log(f"turn {turn['id'][:8]}: no transcript at {cwd} for {cli_session_id[:8]}")
        return False
    records = ct.read_records(path)
    start = min(max(int(since_record or 0), 0), len(records))
    rows = ct.conversational_messages(records[start:], -1, record_offset=start)
    if not rows:
        return True
    # The transcript these ordinals index: a confined turn that starts fresh begins
    # again at ordinal 0, and without its id its rows would land on the last one's and
    # be dropped as already held. A turn that resumed its sensitive conversation's
    # session (`kept_resume`) ships under the same id, after the records it held.
    for delay in (0.0, *SHIP_RETRY_DELAYS):
        if delay:
            time.sleep(delay)
        if _post_stream_rows(runner_id, session_id, rows, cli_session_id):
            _log(f"turn {turn['id'][:8]}: shipped {len(rows)} transcript rows "
                 f"(after record {start})")
            return True
    _log(f"warn: turn {turn['id'][:8]}: could not ship {len(rows)} transcript rows")
    return False


#: How often a running confined turn's transcript is read for new rows.
TURN_TAIL_SECONDS = 2.0


def _transcript_held(turn: dict, transcript_id: str | None) -> int:
    """How many of transcript `transcript_id`'s records canopy-web holds rows through,
    as the claim says (`transcript_held`, sent for a turn in a sensitive
    conversation). 0 when it does not say: everything ships, and canopy-web keeps
    each row once."""
    held = turn.get("transcript_held")
    if not transcript_id or not isinstance(held, dict):
        return 0
    try:
        return max(int(held.get(transcript_id) or 0), 0)
    except (TypeError, ValueError):
        return 0


class _TurnTail:
    """Ship a running CONFINED chat turn's transcript rows as Claude writes them.

    A confined turn is never its session's binding, so `/streams` never names it
    and `_sync_session_streams` never tails it: without this its reply reached the
    conversation only at the turn-end ship. This reads the turn's own transcript,
    which it knows while it runs (its cwd, and the Claude session id
    `_announce_session` hands `follow`), and posts the new rows through the same
    `session-stream` call and transcript id as the turn-end ship — so canopy-web
    files them in the same epoch, seals them the same way, fans them out to the
    chat as ordinary rows, and the turn-end ship is a no-op for every row it
    already holds. Also on a sensitive-data box: these are exactly the rows the
    turn-end ship sends (no backfill, no other session), and the transcript is
    still deleted when the turn ends.

    Granularity is Claude's transcript: one record per message or tool call as
    it completes, never token by token.

    A conversation the box kept and this turn resumed (`resumed`) already holds
    its earlier turns' rows — as many records as canopy-web says it holds rows
    through (`held`, from the claim's `transcript_held`), never as many as the
    transcript had before the turn: an earlier turn's ship that failed is sent
    again. Best-effort throughout: a failed post re-reads the file on the next tick
    (canopy-web keeps each row once), and the turn-end ship still runs."""

    def __init__(self, runner_id: str, session_id: str, cwd, *, resumed: str = "",
                 held: int = 0, interval: float | None = None):
        self.runner_id, self.session_id, self.cwd = runner_id, session_id, cwd
        self.interval = TURN_TAIL_SECONDS if interval is None else interval
        self._lock = threading.Lock()
        self._tick_lock = threading.Lock()
        self._sid = ""
        self._reader = None
        self._reader_sid = ""
        self._count = 0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        # {Claude session id: records it held before this turn wrote to it}
        self._before: dict[str, int] = {}
        if resumed:
            self._before[resumed] = max(int(held or 0), 0)

    def shipped_through(self, sid: str) -> int:
        """How many of transcript `sid`'s records canopy-web holds by this tail's
        account: the ones it held before the turn, then every one a post landed for.
        The turn-end ship starts after them."""
        with self._lock:
            done = self._count if self._reader is not None and self._reader_sid == sid else 0
        return max(done, self._before.get(sid, 0))

    def follow(self, cli_session_id: str) -> None:
        with self._lock:
            self._sid = cli_session_id or self._sid

    def tick(self) -> int:
        """Ship whatever the transcript gained since the last tick. Rows shipped.
        One tick at a time: the last one (`stop`) never races the clock's."""
        with self._tick_lock:
            return self._tick()

    def _tick(self) -> int:
        ct = _transcript_core()
        with self._lock:
            sid = self._sid
        if ct is None or not sid:
            return 0
        if self._reader is None or self._reader_sid != sid:
            path = ct.resolve_cli_transcript(self.cwd, sid, claude_home=CLAUDE_PROJECTS_HOME)
            if path is None:
                return 0  # Claude has not written it yet
            self._reader, self._reader_sid, self._count = ct.TailReader(str(path)), sid, 0
        records = self._reader.read_new()
        if not records:
            return 0
        base = self._count
        start = min(max(self._before.get(sid, 0) - base, 0), len(records))
        rows = ct.conversational_messages(records[start:], -1, record_offset=base + start)
        if rows and not _post_stream_rows(self.runner_id, self.session_id, rows, sid):
            self._reader = None  # re-read from the top next tick; nothing is lost
            return 0
        self._count = base + len(records)
        return len(rows)

    def _run(self) -> None:
        while not self._stop.wait(self.interval):
            try:
                self.tick()
            except Exception as exc:  # noqa: BLE001 — the turn-end ship still carries it
                _log(f"warn: live tail of {self.session_id[:8]}: {exc}")
                self._reader = None

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name=f"turn-tail-{self.session_id[:8]}")
        self._thread.start()

    def stop(self) -> None:
        """Stop the clock, then tick once more: what Claude wrote between the last
        tick and the turn's end — the reply's last rows — is shipped here too, not
        left to the turn-end ship alone."""
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=30)
        try:
            self.tick()
        except Exception as exc:  # noqa: BLE001 — the turn-end ship still carries it
            _log(f"warn: last tail of {self.session_id[:8]}: {exc}")
            self._reader = None


# ── live streaming: /streams + /backfills ────────────────────────────────────
# The observable half of attach/detach. `_ship_transcript_rows` above makes a
# session's record DURABLE at turn end, which is enough for a conversation
# nobody is watching. It is not enough for someone watching one: they would see
# the reduced TurnEvent stream during the turn and the real rows only after it
# finished. These two syncs close that, and bring this runner to parity with
# runner/canopy_runner (whose _sync_session_streams / _drain_backfills this
# mirrors deliberately — same server contract, same ordinal semantics).
#
# Resolution differs from the laptop's and that is the whole trick: a laptop
# session is found by (project, emdash task), a cloud session by (cwd, CLI
# session id). Both are known here without asking anyone — the cwd is
# deterministic from the canopy session id (see _turn_cwd), and the CLI session
# id is what `record_session` stored in RunnerBinding.session_key, which is
# exactly what the stream descriptor hands back.
_STREAM_READERS: dict[str, dict] = {}
# monotonic() when a stream last shipped or caught up rows; drives _stream_interval.
_LAST_STREAM_ACTIVITY = 0.0


def _stream_interval(now: float) -> float:
    """How long to wait between stream syncs: the live clock while
    transcripts have grown recently, the idle clock once they have not."""
    if now - _LAST_STREAM_ACTIVITY < STREAM_IDLE_AFTER_SECONDS:
        return STREAM_POLL_SECONDS
    return max(STREAM_POLL_SECONDS, STREAM_IDLE_POLL_SECONDS)


def _session_transcript_path(session_id: str, session_key: str, project: str = ""):
    """The CLI transcript backing a canopy session, or None if not resolvable yet.

    Two places a session can have run: a CHAT session in its own stable
    WORK_DIR/sessions/<id> (see _turn_cwd), an AGENT turn's session in that
    turn's worktree of the agent's clone (or, for older turns, the clone itself) —
    found by `_agent_session_transcript` from the descriptor's `project`, which
    is the session's emdash_project (the agent's slug). `session_key` is the CLI session
    uuid, so whichever directory holds that file is the one; there is nothing to
    guess between them."""
    ct = _transcript_core()
    if ct is None or not (session_id and session_key):
        return None
    # A session keyed `claude:<uuid>` names its file.
    sent_up = getattr(ct, "transcript_for_key", None)
    if sent_up is not None and (path := sent_up(session_key, claude_home=CLAUDE_PROJECTS_HOME)) is not None:
        return path
    cwd = pathlib.Path(WORK_DIR) / "sessions" / _safe_session_dirname(session_id)
    path = ct.resolve_cli_transcript(cwd, session_key, claude_home=CLAUDE_PROJECTS_HOME)
    if path is not None:
        return path
    if project and _safe_session_dirname(project) == project:
        if (path := _agent_session_transcript(project, session_key)) is not None:
            return path
    return _forked_chat_transcript(session_key)


def _forked_chat_transcript(session_key: str) -> pathlib.Path | None:
    """A forked chat runs in its SOURCE's directory (`_turn_cwd`), not its own, so
    its transcript is looked for by name across the chat directories — and only
    there: a Claude session uuid is unique on this box, and nothing outside
    WORK_DIR/sessions is reachable this way."""
    if not session_key or _safe_session_dirname(session_key) != session_key:
        return None
    chats = _encode_project_dir(pathlib.Path(WORK_DIR) / "sessions")
    try:
        found = sorted(CLAUDE_PROJECTS_HOME.glob(f"{chats}-*/{session_key}.jsonl"))
    except OSError:
        return None
    return found[0] if found else None


def _post_stream_rows(runner_id: str, session_id: str, rows: list,
                      transcript_id: str = "") -> bool:
    """Ship conversational rows as live events. `seq == index` (the composite
    transcript ordinal): monotonic per session forever, so WS-derived `seq:<n>`
    message ids cannot collide across detaches, restarts or failovers."""
    ct = _transcript_core()
    if ct is None:
        return False
    events = [ct.stream_event(r) for r in rows]
    # Chunked: a first-sight ship now carries a session's whole history, which on
    # the longest transcripts blows past the server's 2.5 MB request ceiling and
    # dies as an unhandled 500 (RequestDataTooBig, raised before the view runs).
    for batch in ct.chunk_rows(events) or [[]]:
        status, _ = _api("POST", f"/runners/{runner_id}/session-stream",
                         {"session_id": session_id, "events": batch,
                          # Which conversation these ordinals belong to.
                          "transcript_id": transcript_id})
        if status != 200:
            return False
    return True


def _sync_subagents(runner_id: str, sid: str, st: dict, ct, path) -> None:
    """Send a session's subagent summaries when they differ from the last set the
    server took. Mirrors canopy_runner.streams.sync_subagents: a subagent writes
    only to its own file, so the session's rows sit still for its whole run."""
    summarize = getattr(ct, "summarize_subagents", None)
    if summarize is None:
        return  # an older canopy_transcript on this box; raising here would drop the tailer
    try:
        current = summarize(path, st.setdefault("subagent_cache", {}))
    except Exception:  # noqa: BLE001 — never the reason the transcript stops shipping
        return
    if current == st.get("subagents_sent", []):
        return
    status, _ = _api("POST", f"/runners/{runner_id}/session-subagents",
                     {"session_id": sid, "subagents": current})
    if status == 200:
        st["subagents_sent"] = current


def _sync_session_streams(runner_id: str) -> None:
    """Tail every session this runner backs and ship its rows.

    Every session, not only watched ones — /streams now lists them all and the
    server persists unconditionally, fanning out live only where a viewer is
    attached. Mirrors canopy_runner.streams.sync_session_streams; the two must
    stay in step or cloud chats silently keep the old 16%-complete behaviour.

    The resume point is SERVER-side (`first_index`/`last_index`, the bounds of
    what it holds), refreshed every tick as our own posts land. There is
    deliberately no local offset checkpoint: a failed post drops the tailer, so
    the next tick re-attaches from the server markers and a restart recovers
    identically. Best-effort throughout — a hiccup here costs live latency, never
    history, because the turn-end ship and the backfill both still run.
    """
    global _LAST_STREAM_ACTIVITY
    if SENSITIVE_DATA_MODE:
        return  # a sensitive-data box keeps its transcripts to itself (spec §4)
    ct = _transcript_core()
    if ct is None:
        return
    streams = sync_streams()
    if streams is None:
        status, payload = _api("GET", f"/runners/{runner_id}/streams")
        if status != 200 or not isinstance(payload, dict):
            return
        streams = payload.get("streams") or []
    desired = {s["session_id"]: s for s in streams if s.get("session_id")}

    for sid in list(_STREAM_READERS):  # drop tailers for sessions nobody watches
        if sid not in desired:
            _STREAM_READERS.pop(sid, None)

    for sid, descriptor in desired.items():
        st = _STREAM_READERS.setdefault(sid, {"reader": None, "count": 0})
        st["session_key"] = descriptor.get("session_key") or ""
        st["last_index"] = descriptor.get("last_index")
        st["first_index"] = descriptor.get("first_index")
        st["server_transcript_id"] = descriptor.get("transcript_id") or ""
        try:
            path = _session_transcript_path(sid, st["session_key"],
                                            descriptor.get("project") or "")
            if path is None:
                continue  # not spawned yet, or a different box owns it
            transcript_id = path.stem  # the CLI session uuid — the conversation's identity
            # Re-attach on a new PATH, not only a new stem: a chat reply adopts an
            # agent turn's transcript into its own cwd (_adopt_resume_transcript)
            # under the SAME session id, then appends to that copy. Keyed on the
            # stem, the tailer stayed on the abandoned copy and the viewer saw
            # nothing until the turn-end ship.
            if st["reader"] is not None and (st.get("transcript_id") != transcript_id
                                             or st.get("path") != str(path)):
                st["reader"], st["count"] = None, 0  # session replaced or moved under us
            st["transcript_id"] = transcript_id
            st["path"] = str(path)
            _sync_subagents(runner_id, sid, st, ct, path)
            if st["reader"] is None:
                reader = ct.TailReader(str(path))
                records = reader.read_new()
                # The server's markers are ordinals into the transcript it named;
                # against any other file they license nothing.
                same = bool(st["server_transcript_id"]) and (
                    st["server_transcript_id"] == transcript_id
                )
                rows = ct.rows_to_ship(
                    ct.conversational_messages(records, -1),
                    first_held=st.get("first_index") if same else None,
                    last_held=st.get("last_index") if same else None,
                )
                if rows and not _post_stream_rows(runner_id, sid, rows, transcript_id):
                    continue  # nothing consumed — re-attach next tick
                st["reader"], st["count"] = reader, len(records)
                _log(f"stream {sid[:8]}: attached ({len(rows)} rows caught up)")
                if rows:
                    _LAST_STREAM_ACTIVITY = time.monotonic()
                continue
            new_records = st["reader"].read_new()
            if not new_records:
                continue
            _LAST_STREAM_ACTIVITY = time.monotonic()
            base = st["count"]
            # The offset applies to the RECORD ordinal inside compose_index, never
            # to the composite index — adding it there would shift a row into
            # another record's slots.
            rows = ct.conversational_messages(new_records, -1, record_offset=base)
            if rows and not _post_stream_rows(runner_id, sid, rows, st["transcript_id"]):
                st["reader"], st["count"] = None, 0  # don't advance past unshipped records
                continue
            st["count"] = base + len(new_records)
        except Exception as exc:  # noqa: BLE001 — one bad session must not stop the rest
            _log(f"stream {sid[:8]}: {exc}; will re-attach")
            st["reader"], st["count"] = None, 0


def _drain_backfills(runner_id: str) -> None:
    """Ship a session's FULL history when the server asks for it, with ordinals,
    so it upsert-fills the older rows around anything the live stream already
    persisted. Never on a sensitive-data box, which keeps its transcripts to itself
    (canopy-web neither asks one nor takes one)."""
    if SENSITIVE_DATA_MODE:
        return
    ct = _transcript_core()
    if ct is None:
        return
    status, payload = _api("GET", f"/runners/{runner_id}/backfills")
    if status != 200 or not isinstance(payload, dict):
        return
    _ship_backfills(runner_id, ct, payload.get("backfills") or [])


def _ship_backfills(runner_id: str, ct, backfills: list) -> None:
    """Ship each session's full history named in `backfills` (`/backfills` or `/sync`)."""
    for b in backfills:
        sid = b.get("session_id") or ""
        path = _session_transcript_path(sid, b.get("session_key") or "",
                                        b.get("project") or "")
        if not (sid and path):
            continue  # unresolvable -> leave the request standing, server keeps the tail
        try:
            messages = ct.conversational_messages(ct.read_records(path), -1)
            # Chunked, and only the LAST chunk is `final` — an earlier one would
            # retire the request while the rest was still in flight, stranding a
            # permanently partial history behind a cleared flag.
            batches = ct.chunk_rows(messages) or [[]]
            st = None
            for i, batch in enumerate(batches):
                st, _ = _api("POST", f"/runners/{runner_id}/session-backfill",
                             {"session_id": sid, "messages": batch,
                              "final": i == len(batches) - 1,
                              # Names the conversation, so a rebuild REPLACES a
                              # predecessor's rows rather than merging.
                              "transcript_id": path.stem})
            _log(f"backfill {sid[:8]}: shipped {len(messages)} rows "
                 f"in {len(batches)} chunk(s) -> {st}")
        except Exception as exc:  # noqa: BLE001
            # A backfill that keeps failing never rebuilds history and never stops
            # trying — exactly the case that must not be silent.
            _log(f"backfill {sid[:8]} FAILED: {exc}")


# ── a transfer carries the work (canopy_runner/handoff.py) ──────────────────
# The SAME packing the laptop does (this box puts canopy_runner on its path,
# `_expose_repo_packages`), so a session moves laptop <-> cloud in either
# direction with one format. canopy-web's flow: apps/canopy_sessions/handoff.py.
#
# As the SOURCE: a chat session's work is its own WORK_DIR/sessions/<id>
# worktree — or a plain folder, for an agent that works in one (packed as its
# files); pack it when asked, and once the target has restored it, set the
# directory aside so a transfer BACK starts from a clean worktree rather than
# refusing to restore over this stay's leftovers.
#
# As the TARGET: restore into the session's directory before Claude starts, and —
# when canopy-web planned it — put the source's transcript where `--resume` /
# `session/load` look, so the conversation continues instead of starting cold.

def _import_handoff():
    from canopy_runner import handoff  # noqa: PLC0415
    return handoff


def _handoff_core():
    return _lazy_import("canopy_runner.handoff", _import_handoff,
                        "transfers to and from this box carry no work")


def _api_bytes(path: str) -> bytes | None:
    """GET raw bytes from the harness router (`_api` json-decodes)."""
    req = urllib.request.Request(f"{BASE_URL}/api/harness{path}", method="GET")
    bearer = _bearer()
    if bearer:
        req.add_header("Authorization", f"Bearer {bearer}")
    req.add_header("X-Canopy-Client", "canopy-cloud-runner")
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            return resp.read()
    except (urllib.error.URLError, OSError) as exc:
        _log(f"GET {path} failed: {exc}")
        return None


def _session_workdir(session_id: str) -> pathlib.Path:
    return pathlib.Path(WORK_DIR) / "sessions" / _safe_session_dirname(session_id)


def _drain_handoffs(runner_id: str) -> None:
    """What this box owes as a transfer's source: pack, or close (set aside)."""
    hc = _handoff_core()
    if hc is None:
        return
    status, payload = _api("GET", f"/runners/{runner_id}/handoffs")
    if status != 200 or not payload:
        return
    _act_on_handoffs(runner_id, hc, payload.get("handoffs") or [])


def _act_on_handoffs(runner_id: str, hc, items: list) -> None:
    """Pack or close each transfer in `items` (`/handoffs` or `/sync`)."""
    for item in items:
        try:
            if item.get("capture"):
                _capture_handoff(runner_id, hc, item)
            elif item.get("close"):
                _close_handoff(runner_id, item)
        except Exception as exc:  # noqa: BLE001 — retried next tick
            _log(f"handoff {str(item.get('id'))[:8]} failed: {exc}")


def _capture_handoff(runner_id: str, hc, item: dict) -> None:
    hid = item["id"]
    wt = _session_workdir(item.get("session_id") or "")
    if not wt.exists():
        # No directory at all (the session never ran here, or its last stay was set
        # aside when it moved on): there is nothing this box could lose, so the
        # source's task need not be kept as the only copy (`nothing`).
        _api("POST", f"/runners/{runner_id}/handoffs/{hid}/captured",
             {"ok": False, "nothing": True,
              "error": f"no worktree for this session on {socket.gethostname()}"})
        return
    if not (wt / ".git").exists() and not any(wt.iterdir()):
        # A plain folder with nothing in it: no work to lose either.
        _api("POST", f"/runners/{runner_id}/handoffs/{hid}/captured",
             {"ok": False, "nothing": True,
              "error": f"an empty folder for this session on {socket.gethostname()}"})
        return
    # A folder that is not a git worktree (an agent that works in a plain folder)
    # is packed as its files (`handoff.capture_folder`).
    transcript = (_session_transcript_path(item.get("session_id") or "", item.get("session_key") or "",
                                           item.get("project") or "")
                  if item.get("transcript") else None)
    try:
        archive, manifest = hc.capture(wt, transcript=transcript)
    except hc.SnapshotError as exc:
        _api("POST", f"/runners/{runner_id}/handoffs/{hid}/captured",
             {"ok": False, "error": str(exc)[:1000]})
        return
    parts = hc.chunks(archive)
    for i, chunk in enumerate(parts):
        status, _ = _api("POST", f"/runners/{runner_id}/handoffs/{hid}/archive",
                         {"part": i, "parts": len(parts),
                          "data": base64.b64encode(chunk).decode()})
        if status != 200:
            raise RuntimeError(f"upload part {i} -> {status}")
    _api("POST", f"/runners/{runner_id}/handoffs/{hid}/captured", {"ok": True, "manifest": manifest})
    what = ("a plain folder" if manifest.get("kind") == "folder"
            else manifest.get("branch") or "detached")
    _log(f"handoff {hid[:8]}: packed {wt.name} ({what}, {len(archive)} bytes)")


def _close_handoff(runner_id: str, item: dict) -> None:
    """A cloud session has no task to delete. Its worktree is set aside — not
    removed: the sweep judges it like any idle chat worktree."""
    hid = item["id"]
    wt = _session_workdir(item.get("session_id") or "")
    if wt.exists():
        aside = wt.with_name(f"{wt.name}.handed-off-{int(time.time())}")
        if not _git_quiet("-C", str(wt), "worktree", "move", str(wt), str(aside)):
            try:
                wt.rename(aside)
            except OSError as exc:
                _api("POST", f"/runners/{runner_id}/handoffs/{hid}/close-result",
                     {"ok": False, "error": f"could not set {wt} aside: {exc}"})
                return
    _api("POST", f"/runners/{runner_id}/handoffs/{hid}/close-result", {"ok": True})
    _log(f"handoff {hid[:8]}: set {wt.name} aside — its work lives on the target now")


_RESUMABLE_ID = re.compile(r"^[0-9a-fA-F-]{8,64}$")


def _restore_handoff(runner_id: str, ref: dict, cwd: pathlib.Path, env: dict | None) -> str:
    """Restore the snapshot a transfer turn carries into `cwd`, leave the report
    where the agent's first command reads it, and tell canopy-web. Returns the
    Claude session id to resume when canopy-web planned a resume and the
    transcript is in place, else ""."""
    hc = _handoff_core()
    hid = ref.get("id") or ""
    if hc is None or not hid:
        return ""
    archive = _api_bytes(f"/runners/{runner_id}/handoffs/{hid}/archive")
    if archive is None:
        report = {"ok": False, "restored": False, "notes": [], "mismatch": [],
                  "error": "could not download the snapshot"}
    else:
        report = hc.restore(cwd, archive, env=env)
    hc.write_marker(cwd, report)
    _api("POST", f"/runners/{runner_id}/handoffs/{hid}/restored", {"report": report})
    _log(f"handoff {hid[:8]}: {hc.summary(report)}")
    if not (ref.get("resume") and archive):
        return ""
    try:
        sid = ((hc.read_manifest(archive).get("transcript") or {}).get("session_id") or "")
        data = hc.read_transcript(archive)
        if not (data and _RESUMABLE_ID.match(sid)):
            return ""
        dst = CLAUDE_PROJECTS_HOME / _encode_project_dir(cwd) / f"{sid}.jsonl"
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(data)
    except Exception as exc:  # noqa: BLE001 — falls back to the cold prompt
        _log(f"handoff {hid[:8]}: could not place the transcript to resume: {exc}")
        return ""
    return sid


def _sync_session_views(runner_id: str, *, with_backfills: bool = True) -> None:
    """Both session-view syncs, in the order that minimises duplicate work: a
    backfill rewrites the whole history, so run it before the incremental tail
    advances its marker.

    Streams run on their own fast clock (STREAM_POLL_SECONDS) because they ARE
    the live view — at the turn-claim cadence a viewer would watch the reply
    arrive in POLL_SECONDS-sized lumps. Backfills are request-driven and rare,
    so they ride the slower clock and one cheap GET is all an idle tick costs.

    A sensitive-data box ships no transcript, live or whole: only its usage report
    (token counts, titles blank) and its slash commands.
    """
    try:
        if with_backfills:
            # With `/sync` in use its answer carries backfills and handoffs
            # (`act_on_sync`); these drains are for a server without it.
            if not SENSITIVE_DATA_MODE and not sync_in_use():
                _drain_backfills(runner_id)
                _drain_handoffs(runner_id)
            _maybe_report_usage(runner_id)
            _maybe_report_slash_commands(runner_id)
        if not SENSITIVE_DATA_MODE:
            _sync_session_streams(runner_id)
    except Exception as exc:  # noqa: BLE001 — never take the main loop down
        _log(f"session view sync error: {exc}")


# ── usage report (canopy-web events.usage) ───────────────────────────────────
# What this box's Claude Code sessions spent, per session per UTC day, no content
# — `canopy_transcript.send_usage_report`, the same report the laptop runner makes.
# A failure is retried after USAGE_RETRY_SECONDS.
USAGE_INTERVAL_SECONDS = 600
USAGE_RETRY_SECONDS = 60
_USAGE = {"scan_at": 0.0}


def _maybe_report_usage(runner_id: str) -> None:
    ct = _transcript_core()
    now = time.monotonic()
    if ct is None or not hasattr(ct, "send_usage_report") or now < _USAGE["scan_at"]:
        return
    _USAGE["scan_at"] = now + USAGE_RETRY_SECONDS
    status, scope = _api("GET", f"/runners/{runner_id}/usage-scope")
    if status != 200 or not isinstance(scope, dict):
        return

    def post(chunk):
        code, _ = _api("POST", f"/runners/{runner_id}/usage", {"sessions": chunk})
        if code != 200:
            raise RuntimeError(f"usage report refused: {code}")

    try:
        n = ct.send_usage_report(post, home=pathlib.Path.home(), repos=scope.get("repos") or [])
    except Exception as exc:  # noqa: BLE001
        _log(f"usage report failed, will retry: {exc}")
        return
    _USAGE["scan_at"] = now + USAGE_INTERVAL_SECONDS
    if n:
        _log(f"usage report: {n} session(s)")


# ── slash commands (the chat composer's `/` autocomplete) ───────────────────
# What a session on this box can run — `canopy_runner.slash_commands`, the same
# scan the laptop makes, plus what ACP sessions announced (`remember_acp`).
def _remember_acp_commands(available: list) -> None:
    try:
        from canopy_runner import slash_commands  # noqa: PLC0415
        slash_commands.remember_acp(available)
    except Exception:  # noqa: BLE001 — bookkeeping must not cost the turn
        pass


def _maybe_report_slash_commands(runner_id: str) -> None:
    try:
        from canopy_runner import slash_commands  # noqa: PLC0415
    except Exception:  # noqa: BLE001 — no package yet (pre-bootstrap): next tick
        return

    def send(commands):
        code, _ = _api("PUT", f"/runners/{runner_id}/slash-commands", {"commands": commands})
        if code not in (200, 204):
            raise RuntimeError(f"slash command report refused: {code}")

    slash_commands.maybe_report(send, home=pathlib.Path.home())


# ── confined turns (who-is-asking phase 5, cloud) ────────────────────────────
# A CALLER's turn — someone who is not the agent's owner or an admin — runs
# confined to the profile canopy granted them (read mode or a host site). On a laptop the runner cannot
# set a session's environment (emdash spawns it), so canopy's profile_guard finds
# the profile from the `cx-` session name. Here the runner spawns claude itself,
# so it says so directly: CANOPY_PROFILE=<profile file>, inherited by every hook
# and by the canopy plugin's MCP headers helper. The agent cannot unset it for
# them — they are started by claude, not by the agent's shell.
PROFILE_ROOT = pathlib.Path.home() / ".canopy" / "profiles"
CALLER_ROOT = pathlib.Path.home() / ".canopy" / "caller"
#: The format version written into each profile file's `"version"` field (2 = the
#: shape this box writes for a guard that honours CANOPY_PROFILE). Nothing reads it
#: today; what the box reports is the guard's own version (`profiles_supported`).
PROFILE_DOC_VERSION = 2
#: The oldest guard this box runs a caller's turn under, and what it reports is the
#: guard's own version — see canopy_runner caller.MIN_GUARD_VERSION (3 = writes
#: checked against write_paths).
MIN_GUARD_VERSION = 3


#: The caller-envelope version this code reads, reported on every beat.
ENVELOPE_VERSION = 2
#: `profile` values meaning "a confined turn": the current word and the
#: one an envelope from an older canopy-web carries.
CONFINED_PROFILES = frozenset({"confined", "restricted"})


class ConfineError(RuntimeError):
    pass


# What a confined session may inherit from this process. An ALLOWLIST, not a strip
# list: this process holds the runner owner's canopy PAT (CANOPY_TOKEN), every
# agent turn gets its agent's whole ~/.<slug>/.env
# (CANOPY_WEB_PAT among it) and the owner's GitHub token — and profile_guard was the
# only thing between a prompt-injected caller session and all of them. A variable
# nobody listed here is one a confined session does not get.
#
# Claude's own login stays: the session cannot run without it. Everything else is
# locale, paths and TLS — what a process needs to start, never to act as anyone.
_CONFINED_ENV_KEEP = frozenset({
    "PATH", "HOME", "USER", "LOGNAME", "SHELL", "LANG", "LANGUAGE", "TERM", "TZ", "TMPDIR",
    "XDG_CONFIG_HOME", "XDG_DATA_HOME", "XDG_STATE_HOME", "XDG_CACHE_HOME", "XDG_RUNTIME_DIR",
    "SSL_CERT_FILE", "SSL_CERT_DIR", "REQUESTS_CA_BUNDLE", "NODE_EXTRA_CA_CERTS",
    "HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "http_proxy", "https_proxy", "no_proxy",
    "CANOPY_BASE_URL", "CLAUDE_CONFIG_DIR",
    *_CLAUDE_AUTH_VARS,
})
_CONFINED_ENV_KEEP_PREFIXES = ("LC_",)

#: The one secret a confined profile may need from this process: the password to gog's
#: `file` keyring, without which a read-mode profile can neither read the caller's
#: thread nor reply to it. Given ONLY to a profile whose own bash allowlist runs
#: the mail path (`_profile_uses_mail`) — derived from the declaration, so no live
#: interface has to change. Note what it opens: the box's one gog keyring, which
#: holds every agent's mailbox token on this box (the agent's identity comes from
#: its repo's config/agent.json, not from here).
_CONFINED_MAIL_ENV = ("GOG_KEYRING_PASSWORD", "GOG_KEYRING_BACKEND", "GOG_HOME")
#: A bash rule that runs the mail path: `canopy email …` or an agent's own
#: `bin/<slug>-email` shim over it.
_MAIL_RULE = re.compile(r"^(?:canopy\s+email\s|(?:\./)?bin/[A-Za-z0-9_-]+-email(?:\s|$))")
#: Per-turn variables that are credentials. A confined turn's extra never carries
#: them (`_run_turn` does not build them for it); dropped again here so a future
#: caller of `_TURN_ENV.extra` cannot reintroduce one.
_CONFINED_EXTRA_DENY = frozenset({*_GITHUB_ENV_KEYS, "CANOPY_CHAT_KEY"})


#: A bash rule of canopy's `doc_comment` profile (apps/agents/published_profiles.py
#: `doc_comment_profile`): gog reading one Doc or replying on its comments, as the
#: agent's own Google account. The same keyring as mail, so the same gate.
_DOC_RULE = re.compile(r"^gog\s+(?:docs\s+cat|drive\s+comments\s+(?:list|reply))\s")


def _profile_uses_mail(cap: dict) -> bool:
    """Whether the profile's own bash allowlist runs the agent's Google account: the mail
    path, or a Docs-comment profile's gog rules."""
    return any(_MAIL_RULE.match(str(rule).strip()) or _DOC_RULE.match(str(rule).strip())
               for rule in (cap.get("bash") or []))


def _confined_env(slug: str | None, cap: dict, extra: dict) -> dict:
    """A caller's turn environment: the allowlist above, the mail keyring only if
    the profile sends mail, which agent and turn this is, and the per-turn
    pointers (CANOPY_PROFILE, CANOPY_CALLER, …). Never the agent's `.env`, never
    a GitHub token, never this process's canopy PAT —
    the session reaches canopy's MCP with its caller token, from its profile."""
    src = _child_safe_env()
    env = {k: v for k, v in src.items()
           if k in _CONFINED_ENV_KEEP or k.startswith(_CONFINED_ENV_KEEP_PREFIXES)}
    if _profile_uses_mail(cap):
        if _gog_secret() is not None:
            # A runner with its own secret (spec §6): ONLY this agent's gog home and
            # password, derived from the runner secret — never the secret's path, never another agent's pair.
            # A secret that cannot be read gives nothing.
            env.update(gog_env(slug or ""))
        else:
            env.update({k: src[k] for k in _CONFINED_MAIL_ENV if k in src})
    if slug:
        env["CANOPY_AGENT"] = slug  # a name, not a secret — see `_agent_env`
    env.update({k: v for k, v in extra.items() if k not in _CONFINED_EXTRA_DENY})
    return env


def _confined_profile(turn: dict) -> dict | None:
    env = turn.get("caller_context") or {}
    if env.get("profile") not in CONFINED_PROFILES:
        return None
    cap = env.get("capability")
    return cap if isinstance(cap, dict) else {"name": "none", "tools": [], "bash": [],
                                              "read_paths": [], "write_paths": [], "entry": None}


#: An `@` Claude Code could read as a file mention, and what it becomes: the same
#: rule as canopy_runner `caller.neutralise_mentions`, kept here so a confined
#: prompt never depends on that package importing (a test holds the two equal).
_MENTION_AT = re.compile(r"(?<![A-Za-z0-9._%+\-])@")
MENTION_ESCAPE = "\uff20"


def _neutralise_mentions(text: str) -> str:
    """A caller's words with every `@` that could be a file mention made inert (`＠`,
    Claude Code's own escape). Claude Code expands `@/path` in a prompt into the
    file's contents before the model runs, with no tool call: the allow list never
    sees it, only a deny rule does. Inside a word (an email address) it stays."""
    return _MENTION_AT.sub(MENTION_ESCAPE, text or "")


def _confined_prompt(turn: dict) -> str:
    """What a confined turn's session is given to start: the caller's own words, or
    the profile's entry. Never with a live file mention (`_neutralise_mentions`)."""
    return _neutralise_mentions(_confined_prompt_text(turn))


def _confined_prompt_text(turn: dict) -> str:
    cap = _confined_profile(turn) or {}
    prompt = turn.get("prompt", "")
    entry = cap.get("entry")
    if not entry:
        return prompt
    tid = str(((turn.get("caller_context") or {}).get("conversation") or {}).get("thread_id")
              or (turn.get("origin_ref") or {}).get("thread_id") or "")
    if _chat_session_id(turn) and not tid:
        # A chat or Slack turn's prompt is the person's own question, delivered as
        # they typed it — as the laptop runner does. Substituting the entry would drop
        # the question ("Nothing was asked yet") and show
        # the entry command as the person's line. The canopy plugin's prompt hook
        # names the entry as the profile's procedure, so the agent still follows
        # it; the profile confines the session either way.
        return prompt
    if "{thread_id}" in entry and not tid:
        # A thread-bound entry is how an EMAIL caller's session starts.
        raise ConfineError(f"profile '{cap.get('name')}' starts on a thread, and this turn has none")
    return entry.replace("{thread_id}", tid)


def _write_private(path: pathlib.Path, doc: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    os.chmod(path.parent, 0o700)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        json.dump(doc, fh)


def _write_private_atomic(path: pathlib.Path, doc: dict) -> None:
    """`_write_private`, through a temporary file renamed into place: a reader (a
    Claude process starting) sees the old document or the new one, never half."""
    tmp = path.with_name(f".{path.name}.tmp")
    _write_private(tmp, doc)
    os.replace(tmp, path)


#: The profile_guard version that honours `attachment_dirs` (canopy 0.2.781): Read of a
#: file inside the turn's own attachment directory, and nothing wider.
ATTACHMENT_DIRS_GUARD_VERSION = 4


def _confine(turn: dict, read_dirs=()) -> tuple[dict, str]:
    """Write the turn's caller envelope and profile. Returns (env, caller_path):
    the env points the session at its profile; the envelope is what the agent's
    `answer-caller` skill reads first (`--caller <path>`), and the profile names
    it so the guard allows reading exactly that one file. `read_dirs` are where a
    private conversation's files for this turn were put: named as the profile's
    `attachment_dirs`, which the guard lets Read open and nothing else — the
    profile's own tools and read_paths are unchanged."""
    turn_id = str(turn["id"])
    cap = _confined_profile(turn)
    caller_path = CALLER_ROOT / f"{turn_id}.json"
    doc = {"version": PROFILE_DOC_VERSION, "turn_id": turn_id, "capability": cap,
           "caller_path": str(caller_path),
           "thread_id": str(((turn.get("caller_context") or {}).get("conversation") or {})
                            .get("thread_id") or "") or None,
           "mcp_token": turn.get("mcp_token") or None,
           **({"attachment_dirs": [os.path.realpath(str(d)) for d in read_dirs]} if read_dirs else {}),
           }
    path = PROFILE_ROOT / f"cloud-{turn_id}.json"
    try:
        _write_private(caller_path, turn.get("caller_context") or {})
        _write_private(path, doc)
    except OSError as exc:
        raise ConfineError(f"could not write the session profile: {exc}") from exc
    return {"CANOPY_PROFILE": str(path)}, str(caller_path)


def _write_envelope(turn: dict) -> dict:
    """Every turn's caller envelope, and the env that points the canopy plugin's
    UserPromptSubmit hook at it: `CANOPY_CALLER=<path>`. The laptop leaves a pointer
    keyed by emdash task; here the runner spawns claude itself, so it just says so.
    The hook then puts a short "who is asking" summary beside the prompt — a
    free-text prompt carries no `--caller`, and without this the agent never knew.
    Best-effort: {} when there is no envelope or it cannot be written."""
    env = turn.get("caller_context")
    turn_id = str(turn.get("id") or "")
    if not isinstance(env, dict) or not re.fullmatch(r"[0-9a-fA-F-]{8,64}", turn_id):
        return {}
    path = CALLER_ROOT / f"{turn_id}.json"
    try:
        _write_private(path, env)
    except OSError as exc:
        _log(f"warn: could not write the caller envelope for {turn_id[:8]}: {exc}")
        return {}
    return {"CANOPY_CALLER": str(path)}


def _note_fresh_start(turn: dict) -> None:
    """Tell a turn in a sensitive conversation that it starts a fresh Claude session:
    `conversation.starts_fresh` in its caller envelope, which the canopy plugin's hook
    renders as a plain sentence. canopy-web keeps no copy of the conversation's words
    it could hand back, so whatever was said before is not in this session."""
    env = turn.get("caller_context")
    if not isinstance(env, dict):
        return
    conv = env.get("conversation") if isinstance(env.get("conversation"), dict) else {}
    env["conversation"] = {**conv, "starts_fresh": True}
    _write_envelope(turn)


def _starting_fresh() -> None:
    """A resume this turn planned fell back to a fresh session (`run_claude`)."""
    hook = getattr(_TURN_ENV, "fresh_start", None)
    if hook is not None:
        hook()


def _provenance_brief(turn: dict) -> str:
    """`origin=… who=… credential=… client=… parent=…` from the claimed turn (the
    server's TurnOut.initiator / provenance / parent_*), mirroring the laptop
    runner's canopy_runner/whois.py — this file is stdlib-only and cannot import
    it. `-` for anything an older server did not send. No `prompt_head` on a
    sensitive-data box: the prompt is the host's data, and this line goes to the
    journal."""
    ini = turn.get("initiator") or {}
    person = ini.get("user") or ini.get("contact") or {}
    ident = person.get("email") or ini.get("agent") or ""
    who = f"{ini.get('kind') or 'unknown'}:{ident}" if ident else (ini.get("kind") or "unknown")
    cred = ini.get("credential") or (turn.get("provenance") or {}).get("credential") or {}
    cred_s = ":".join([str(cred.get("type") or "?"), "" if cred.get("id") is None
                       else str(cred["id"]), str(cred.get("label") or "")]) if cred else ""
    parent = ""
    for key in ("parent_turn_id", "parent_session_id", "parent_task", "parent_claude_session"):
        if turn.get(key):
            parent = f"{key[len('parent_'):].removesuffix('_id')}:{turn[key]}"
            break
    client = ini.get("client") or (turn.get("provenance") or {}).get("client") or ""

    def v(x):
        x = str(x or "").strip()
        return json.dumps(x) if any(c in x for c in ' "=\n') else (x or "-")
    brief = (f"origin={v(turn.get('origin'))} who={v(who)} credential={v(cred_s)} "
             f"client={v(client)} parent={v(parent)}")
    if SENSITIVE_DATA_MODE:
        return brief
    return f"{brief} prompt_head={json.dumps(str(turn.get('prompt') or '')[:80])}"


def _lineage_env(turn: dict) -> dict:
    """WHICH turn / session this Claude session runs for, so anything it asks
    canopy for in turn names it as the parent. The `canopy` CLI forwards these as
    `X-Canopy-Parent-Turn` / `-Session` (canopy-web
    apps/common/request_context.py), and canopy records them on the turn or
    session the request creates. Without them a script run inside an agent's
    session creates work that looks like its owner typed it. Nothing
    runner-specific: the server reads this runner off the parent turn.

    CANOPY_TURN_ID is also what binds a cloud-capability lease to this turn
    (`POST /api/capabilities/leases {turn_id}`), so canopy-web releases the
    machine when the turn ends. Every turn gets it — full and confined alike.

    Not secrets — ids. Only well-formed values are exported."""
    out = {}
    turn_id = str(turn.get("id") or "")
    if re.fullmatch(r"[0-9a-fA-F-]{8,64}", turn_id):
        out["CANOPY_TURN_ID"] = turn_id
    chat_id = _chat_session_id(turn)
    if re.fullmatch(r"[0-9a-fA-F-]{8,64}", chat_id or ""):
        out["CANOPY_SESSION_ID"] = chat_id
    return out


def _native_settings(turn: dict, cwd: pathlib.Path, caller_path: str) -> str | None:
    """A confined turn's profile as Claude Code's OWN permission rules, passed
    with `--settings` — the second layer under profile_guard (canopy_runner's
    `native_permissions` holds the translation and the reasoning). Best-effort:
    profile_guard is the fail-closed layer, so a missing module or an unwritable
    file costs the second layer, never the turn — and says so."""
    try:
        from canopy_runner import native_permissions  # noqa: PLC0415
    except Exception as exc:  # noqa: BLE001
        _log(f"warn: native permission layer unavailable ({exc}); profile_guard alone confines "
             f"turn {str(turn.get('id'))[:8]}")
        return None
    cap = _confined_profile(turn) or {}
    tid = str(((turn.get("caller_context") or {}).get("conversation") or {}).get("thread_id")
              or (turn.get("origin_ref") or {}).get("thread_id") or "")
    path = PROFILE_ROOT / f"cloud-{turn['id']}.settings.json"
    try:
        doc = native_permissions.cli_settings(
            cap, cwd=str(cwd), caller_path=caller_path, thread_id=tid,
            claude_projects=os.path.realpath(str(CLAUDE_PROJECTS_HOME)),
            caller_dir=os.path.realpath(str(CALLER_ROOT)))
        _write_private(path, doc)
    except Exception as exc:  # noqa: BLE001
        _log(f"warn: could not write the native permission layer ({exc}); profile_guard "
             f"alone confines turn {str(turn.get('id'))[:8]}")
        return None
    return str(path)


def _canopy_plugin_root() -> pathlib.Path | None:
    try:
        d = json.loads((pathlib.Path.home() / ".claude" / "plugins" /
                        "installed_plugins.json").read_text())
        return pathlib.Path(d["plugins"]["canopy@canopy"][0]["installPath"])
    except (OSError, ValueError, KeyError, IndexError, TypeError):
        return None


def profiles_supported(plugin_root: pathlib.Path | None = None) -> int:
    """The installed guard's version when it honours CANOPY_PROFILE and checks
    writes against write_paths (≥ MIN_GUARD_VERSION), else 0 — and 0 means canopy
    never gives this box a caller's turn."""
    import re as _re

    root = plugin_root or _canopy_plugin_root()
    if root is None:
        return 0
    try:
        guard = (root / "hooks" / "profile_guard.py").read_text()
        hooks = (root / "hooks" / "hooks.json").read_text()
    except OSError:
        return 0
    m = _re.search(r"^PROFILE_ENFORCEMENT_VERSION\s*=\s*(\d+)", guard, _re.M)
    ok = m and int(m.group(1)) >= MIN_GUARD_VERSION and "profile_guard.py" in hooks
    return int(m.group(1)) if ok else 0


#: Every turn this runner executes is ONE-SHOT: when the model ends its turn the
#: session closes (ACP `agent.close()`, or `claude -p` exits), so a background task's
#: completion notification has nobody to wake. canopy's one_shot_turn_guard hook
#: blocks background Bash/subagents/waits when this is set — stated
#: explicitly here rather than inferred from an unrelated variable.
#: CLAUDE_CODE_DISABLE_BACKGROUND_TASKS stops Claude Code itself from moving a
#: foreground command that outlives its Bash timeout into the background, and drops
#: its hints to use run_in_background/Monitor: the guard refuses what the model asks
#: for, this keeps Claude Code from doing it on its own. Every turn here is one-shot,
#: so no turn kind is left needing background tasks.
ONE_SHOT_TURN_ENV = {"CANOPY_ONE_SHOT_TURN": "1", "CLAUDE_CODE_DISABLE_BACKGROUND_TASKS": "1"}

#: A turn canopy-web marks `isolated` (a learning run's: it read other people's sessions through `brain_read`)
#: keeps nothing on this box for the agent's later turns: Claude Code's auto memory is off for it, so what it read
#: is never written to the memory the agent's other sessions load, and once it ends (its rows shipped) its Claude
#: session goes (`_isolated_forget_turn`), so no later turn of the agent reads it off the disk and canopy-web's
#: removal cascade has no copy here to miss. Reported on the heartbeat as `isolated`: 2 is this whole contract.
ISOLATED_TURN_ENV = {"CLAUDE_CODE_DISABLE_AUTO_MEMORY": "1"}
ISOLATED_VERSION = 2


def _isolation_env(turn: dict) -> dict:
    return dict(ISOLATED_TURN_ENV) if turn.get("isolated") else {}


# ── Claude artifacts (Slides, Design System, Docs…) in every turn ───────────
# Always on: Claude Code leaves its `claude-artifacts` MCP server out of every Agent SDK /
# `-p` session ("artifact_tool_off (sdk_default_off)" in its debug log) unless
# `CLAUDE_CODE_ARTIFACT=1`. The box's setup-token is enough: `create_from_type` makes the
# artifact in the claude.ai account that minted it, private to it, so every agent on the box
# shares that account's artifacts. The one exception is a confined (caller's) turn, which gets
# Claude Code's own off switch (`canopy_acp.artifacts_env` says why). The server refuses an old
# client, so the turn also runs on the box's own `claude` at CLAUDE_MIN_VERSION or newer;
# below it there are no artifacts, and the `claude_cli` health check says why.

#: canopy_acp's CLAUDE_MIN_VERSION, for when the canopy_acp this daemon imported is older than
#: this file (the clone it imports from is refreshed by the bootstrap AFTER the daemon starts, so
#: the first start after a bump runs the previous canopy_acp). A test keeps it equal to
#: runner/packaging/versions.json.
CLAUDE_MIN_VERSION = "2.1.353"


def _claude_cli() -> dict:
    """This box's Claude Code against the minimum: canopy_acp's answer, or the same check here
    when the imported canopy_acp predates it."""
    core = _acp_core()
    if core is not None and hasattr(core, "claude_cli_status"):
        return core.claude_cli_status()
    found = shutil.which("claude") or ""
    have = ""
    if found:
        try:
            out = subprocess.run([found, "--version"], capture_output=True, text=True, timeout=20).stdout
        except (OSError, subprocess.SubprocessError):
            out = ""
        m = re.match(r"\s*(\d+\.\d+\.\d+)", out or "")
        have = m.group(1) if m else ""

    def vt(v: str) -> tuple[int, ...]:
        return tuple(int(x) for x in v.split("."))
    if have and vt(have) >= vt(CLAUDE_MIN_VERSION):
        return {"status": "ok", "path": found, "version": have, "minimum": CLAUDE_MIN_VERSION,
                "detail": f"Claude Code {have} ({found})"}
    return {"status": "old" if found else "missing", "path": "", "version": have, "minimum": CLAUDE_MIN_VERSION,
            "detail": (f"Claude Code {have or 'of unknown version'} at {found} is below the minimum "
                       f"{CLAUDE_MIN_VERSION}: turns run on the adapter's bundled CLI instead"
                       if found else "no `claude` on PATH: turns run on the adapter's bundled CLI")}


def _claude_executable_env() -> dict:
    """`CLAUDE_CODE_EXECUTABLE` for a turn: the box's own current Claude Code, never the adapter's
    bundled one. Set here as well as in canopy_acp, so a daemon running an older canopy_acp still
    hands every ACP turn the box's CLI."""
    cli = _claude_cli()
    return {"CLAUDE_CODE_EXECUTABLE": cli["path"]} if cli["status"] == "ok" else {}


def _claude_cli_check() -> dict:
    """The `claude_cli` health check: the CLI every turn runs on, against the minimum."""
    cli = _claude_cli()
    _set_check("claude_cli", "ok" if cli["status"] == "ok" else "fail", cli["detail"])
    return cli


def _artifact_env(turn: dict) -> dict:
    """Claude artifacts for a full turn (see above); {} when the box's Claude Code cannot have them."""
    cli = _claude_cli_check()
    if cli["status"] != "ok":
        _log(f"warn: turn {str(turn.get('id') or '')[:8]}: no Claude artifacts: {cli['detail']}")
        return {}
    return {"CLAUDE_CODE_ARTIFACT": "1", "CLAUDE_CODE_EXECUTABLE": cli["path"]}


#: A confined (caller's) turn: Claude Code's own artifacts off switch, which wins over
#: CLAUDE_CODE_ARTIFACT (`canopy_acp.artifacts_env` says why a caller's turn gets none).
CONFINED_ARTIFACT_ENV = {"CLAUDE_CODE_DISABLE_ARTIFACT": "1"}


def _isolated_forget_turn(turn: dict, cwd: pathlib.Path | None, session_ids) -> None:
    """After an isolated turn, however it ended and after its rows shipped: delete every Claude session it opened or
    resumed (`_session_paths`: transcript, sidecar with its whole tool results, todos, file history, session env) and
    its caller envelope. canopy-web holds the transcript; the box keeps nothing of what the run read."""
    if not turn.get("isolated"):
        return
    turn_id = str(turn.get("id") or "")
    workdir = cwd if cwd is not None else pathlib.Path(WORK_DIR) / turn_id[:8]
    sids = [session_ids] if isinstance(session_ids, str) else list(session_ids or ())
    paths = [CALLER_ROOT / f"{turn_id}.json"] if turn_id else []
    for sid in dict.fromkeys(x for x in sids if x):
        paths += _session_paths(workdir, sid)
    for path in paths:
        _unlink_or_rmtree(path)


def _killed_by_shutdown(ok: bool, turn_id: str) -> bool:
    """True when an unfinished turn died because the box itself is powering off (a
    fleet member terminated, an instance stopped), not because it failed: systemd's
    SIGTERM reaches the agent's claude too, and the adapter ends the turn with
    stopReason `cancelled`. Such a turn is left running, so canopy-web queues it
    again for another box — at once on a fleet (`fleets.requeue_lost`, when the
    instance leaves the group), else by the lease sweep. A person's stop still
    finishes it CANCELLED; a runner restart (an update) and a real failure are
    reported as before."""
    return not ok and _stop and not stop_requested(turn_id) and _system_shutting_down()


#: A model name as `--model` takes one (`opus`, `claude-opus-5-5[1m]`, `gpt-6.1-sol`).
_MODEL_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:\[\]-]{0,63}")


def _turn_model(turn: dict) -> str:
    """The model canopy-web asks this turn to start on (the agent's `cli_models`
    for its CLI), or "" for the CLI's own default. Anything not shaped like a
    model name is ignored rather than passed to the CLI."""
    model = str(turn.get("cli_model") or "").strip()
    return model if _MODEL_NAME.fullmatch(model) else ""


# ── lean page turns ─────────────────────────────────────────────────────────
#
# A turn held on a host site's page whose agent's owner asked for it (canopy-web
# `page_site.lean`, the entry's `page_lean:`) starts with only what a page needs, so
# a question asked in the panel is answered in seconds rather than a minute:
#
# * no plugin but canopy's (every other agent plugin on this box loads its skills,
#   hooks and MCP servers into every session otherwise), and none of the worktree's
#   project settings or CLAUDE.md (`_lean_session_meta`);
# * canopy-web lists only the page and gateway tools for it (`turn_scope.lean_listing`);
# * the page's state and its site's tools are fetched while the CLI starts and go into
#   its system prompt (`_PageBrief`), so the first model call can go straight to `site_call`;
# * only a few built-in tools and no skills;
# * no plugin refresh, connection staging or clone fetch that a prepared conversation
#   (`_prepare_session`) or a recent fetch already covers.
#
# What it may do is unchanged: the turn's profile, its credentials, the withheld
# own-login names and every rail are the same as any page turn's.

#: A lean turn trusts a clone fetched this recently and does not fetch it again.
LEAN_FETCH_FRESH_SECONDS = float(os.environ.get("LEAN_FETCH_FRESH_SECONDS", "600"))
#: How long a lean turn waits for its page brief once the CLI is up.
PAGE_BRIEF_WAIT_SECONDS = float(os.environ.get("PAGE_BRIEF_WAIT_SECONDS", "8"))
#: While the page's permission waits for the person's passkey (the brief says `waiting`:
#: the panel is asking them), the turn holds its model this long at most, asking again
#: every PAGE_GRANT_POLL_SECONDS. canopy-web bounds the wait itself (120 s a turn) and then
#: answers with a brief that says their approval was not given; this is only a backstop.
PAGE_GRANT_WAIT_SECONDS = float(os.environ.get("PAGE_GRANT_WAIT_SECONDS", "135"))
PAGE_GRANT_POLL_SECONDS = 2.0
#: The plugin a lean page turn keeps: canopy's (its hooks say who is asking and hold the
#: rails; its canopy-web server is the page's tools).
LEAN_KEEP_PLUGINS = frozenset({"canopy@canopy"})
#: How often a page turn's reply being written is sent to the people watching it.
LIVE_TEXT_EVERY_SECONDS = float(os.environ.get("LIVE_TEXT_EVERY_SECONDS", "0.4"))


def _takes_kwarg(fn, name: str) -> bool:
    """Does `fn` take keyword `name`? canopy_acp is imported off the runner's clone, which
    can lag this file by a start, so a newer keyword is passed only when it is there."""
    try:
        return name in inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False


def _lean_page(turn: dict) -> bool:
    """Does canopy-web ask for this turn to start lean (`page_site.lean`)?"""
    block = turn.get("page_site")
    return isinstance(block, dict) and block.get("lean") is True


def _installed_plugins(home: pathlib.Path | None = None) -> list[str]:
    try:
        d = json.loads(((home or pathlib.Path.home()) / ".claude" / "plugins" /
                        "installed_plugins.json").read_text())
        return sorted(str(k) for k in (d.get("plugins") or {}))
    except (OSError, ValueError, TypeError, AttributeError):
        return []


#: The built-in tools a lean page turn keeps: reading what a site tool saved to a file, and
#: loading a deferred tool. The rest (the shell, edits, subagents, the web) is tens of
#: thousands of tokens of tool definitions a page answer never uses.
LEAN_BUILTIN_TOOLS = ("Read", "Grep", "Glob", "ToolSearch")
#: MCP tools are deferred behind ToolSearch only when they would fill more than this
#: share of the context: a lean turn's page tools never are, a full catalogue still is.
LEAN_TOOL_SEARCH = "auto:5"


def _canopy_web_server(root: pathlib.Path | None) -> dict | None:
    """The canopy plugin's own canopy-web MCP server entry (its URL and headers helper,
    with the plugin root filled in), or None when it cannot be read."""
    if root is None:
        return None
    try:
        manifest = json.loads((root / ".claude-plugin" / "plugin.json").read_text())
        server = dict((manifest.get("mcpServers") or {})["canopy-web"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if not str(server.get("url") or "").startswith(("https://", "http://")):
        return None
    helper = str(server.get("headersHelper") or "").replace("${CLAUDE_PLUGIN_ROOT}", str(root))
    out = {"type": "http", "url": server["url"]}
    if helper:
        out["headersHelper"] = helper
    return out


def _lean_session_meta(home: pathlib.Path | None = None, *, brief: str = "",
                       plugin_root: pathlib.Path | None = None) -> dict:
    """`session/new` `_meta` for a lean page turn (claude-agent-acp passes
    `claudeCode.options` to the Agent SDK):

    * user settings only, so no project CLAUDE.md or settings of the agent's worktree;
    * every installed plugin but canopy's switched off (flag settings outrank the user's);
    * no skills or slash commands, and only `LEAN_BUILTIN_TOOLS` of the built-in tools;
    * canopy-web's MCP and nothing else (`strictMcpConfig`, the plugin's own server entry
      under the name the plugin's tools carry, so every tool name reads the same);
    * the page brief appended to the system prompt, not the message, so the person's line
      in the conversation is what they typed.

    Measured with Claude Code 2.1.330 and adapter 0.109.1 on a laptop: about 10k tokens
    before the first message, against 60-85k for the same session with everything loaded."""
    off = {p: False for p in _installed_plugins(home) if p not in LEAN_KEEP_PLUGINS}
    options = {"settingSources": ["user"], "settings": {"enabledPlugins": off},
               "tools": list(LEAN_BUILTIN_TOOLS), "extraArgs": {"disable-slash-commands": None},
               "env": {"ENABLE_TOOL_SEARCH": LEAN_TOOL_SEARCH, "ENABLE_CLAUDEAI_MCP_SERVERS": "false"}}
    root = plugin_root if plugin_root is not None else _canopy_plugin_root()
    server = _canopy_web_server(root)
    if server is not None:
        options["strictMcpConfig"] = True
        options["mcpServers"] = {SENSITIVE_DATA_MCP_SERVER: server}
        options["env"]["CLAUDE_PLUGIN_ROOT"] = str(root)
    meta: dict = {"claudeCode": {"options": options}}
    if brief:
        meta["systemPrompt"] = {"append": brief}
    return meta


class _PageBrief:
    """A lean turn's page brief (`GET /turns/{id}/page-brief`), fetched on its own
    thread while the turn's working copy and CLI get ready. When the page's permission
    waits for the person's passkey, it asks again (`?poll=true`) until they confirm or
    canopy-web says the wait is over, and the turn's model waits for it (`wait`)."""

    def __init__(self, turn_id: str, *, poll_every: float | None = None):
        self.turn_id = turn_id
        self.text = ""
        self.waiting = False
        self._poll_every = PAGE_GRANT_POLL_SECONDS if poll_every is None else poll_every
        self._done = threading.Event()
        threading.Thread(target=self._fetch, daemon=True, name=f"brief-{turn_id[:8]}").start()

    def _fetch(self) -> None:
        started = time.time()
        path = f"/turns/{self.turn_id}/page-brief"
        try:
            status, body = _api("GET", path)
            while (status == 200 and isinstance(body, dict) and body.get("waiting")
                   and time.time() - started < PAGE_GRANT_WAIT_SECONDS):
                if not self.waiting:
                    self.waiting = True
                    _log(f"turn {self.turn_id[:8]}: waiting for the person's passkey")
                time.sleep(self._poll_every)
                status, body = _api("GET", path + "?poll=true")
            if status == 200 and isinstance(body, dict) and not body.get("waiting"):
                self.text = str(body.get("text") or "")
            _log(f"turn {self.turn_id[:8]}: page brief {len(self.text)} chars in "
                 f"{time.time() - started:.1f}s (http {status}"
                 + (", waited for the passkey" if self.waiting else "") + ")")
        except Exception as exc:  # noqa: BLE001 — the turn runs without it
            _log(f"warn: turn {self.turn_id[:8]}: no page brief ({exc})")
        finally:
            self._done.set()

    def wait(self, timeout: float = PAGE_BRIEF_WAIT_SECONDS) -> str:
        self._done.wait(timeout)
        if not self._done.is_set() and self.waiting:
            # The person is being asked for their passkey: the model waits for them.
            self._done.wait(PAGE_GRANT_WAIT_SECONDS)
        return self.text


class _LiveText:
    """`on_text` for a page turn's ACP stream: the reply being written, whole so far,
    to `POST /turns/{id}/live-text` at most every LIVE_TEXT_EVERY_SECONDS, from a thread
    of its own so the stream never waits on the network."""

    def __init__(self, turn_id: str, clock=time.monotonic, post=None):
        self.turn_id = turn_id
        self._clock = clock
        self._post = post or (lambda body: _api("POST", f"/turns/{turn_id}/live-text", body))
        self._pending: tuple[int, str] | None = None
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stopped = False
        self._off = False
        self._said = False
        threading.Thread(target=self._loop, daemon=True, name=f"live-{turn_id[:8]}").start()

    def __call__(self, index: int, text: str) -> None:
        # Nothing as short as a credential's own refusal ("You've hit your weekly limit"):
        # `execute_prompt` holds those back while it fails over to the next credential
        # (`_CredentialNotices`), and streaming one would show the person a limit that is
        # not theirs. Past that length it is the agent talking.
        if self._off or len(text) <= CREDENTIAL_NOTICE_MAX_CHARS:
            return
        with self._lock:
            self._pending = (index, text)
        self._wake.set()

    def _loop(self) -> None:
        while not self._stopped:
            self._wake.wait(1.0)
            self._wake.clear()
            with self._lock:
                pending, self._pending = self._pending, None
            if pending is None:
                continue
            try:
                status, body = self._post({"message": pending[0], "text": pending[1][:200_000]})
                if status in (404, 405, 409) or (status == 200 and not (body or {}).get("sent", True)):
                    self._off = True  # an older server, an ended turn, or nobody hears it
                if not self._said:
                    # Once per turn, on its own ledger: whether the panel can see it stream.
                    self._said = True
                    _lifecycle(self.turn_id, "live_text", http=status, sent=bool((body or {}).get("sent")))
            except Exception as exc:  # noqa: BLE001 — a live view never costs the turn
                if not self._said:
                    self._said = True
                    _lifecycle(self.turn_id, "live_text", error=type(exc).__name__)
            time.sleep(LIVE_TEXT_EVERY_SECONDS)

    def stop(self) -> None:
        self._stopped = True
        self._wake.set()


#: Conversations whose working copy is being made, so a `prepare` frame and the turn
#: that follows it never cut the same worktree at once.
_SESSION_PREP_LOCKS: dict[str, threading.Lock] = {}
_SESSION_PREP_LOCKS_LOCK = threading.Lock()


def _session_prep_lock(session_id: str) -> threading.Lock:
    with _SESSION_PREP_LOCKS_LOCK:
        return _SESSION_PREP_LOCKS.setdefault(session_id, threading.Lock())


def _prepare_session(slug: str, session_id: str) -> bool:
    """canopy-web's `prepare` frame (`harness.prepare`): a conversation on a site's page
    was opened with `slug`. Make its working copy now — fetch the agent's clone and cut
    the conversation's worktree — so its first turn does not. Only for an agent this box
    already has a clone of; nothing of any turn (no prompt, no credential) is involved,
    and the fetch uses the runner's own refresh identity, as a confined turn's does."""
    if not slug or (session_id and not _CHAT_ID.match(session_id)):
        return False
    clone = pathlib.Path(AGENT_ROOT) / slug
    if not (clone / ".git").exists():
        return False
    started = time.time()
    if not session_id:
        # The panel opened, no conversation yet: the agent's clone, and this box's own
        # resolve of its credentials (cached `_AGENT_ENV_TTL_SECONDS`, the cache the
        # turn's own resolve reads), so the question that follows waits on neither.
        if secrets_off_disk() and not SENSITIVE_DATA_MODE:
            _turn_values(slug, outside_turn=True)
        _fetch_clone(clone, _clone_refresh_env(slug, None), pull=True)
        _log(f"prepared {slug} in {time.time() - started:.1f}s")
        return True
    path = pathlib.Path(WORK_DIR) / "sessions" / _safe_session_dirname(session_id)
    with _session_prep_lock(session_id):
        env = _clone_refresh_env(slug, None)
        _fetch_clone(clone, env, pull=True)
        _ensure_session_worktree(clone, path, env=env)
    _log(f"prepared {slug} session {session_id[:8]} in {time.time() - started:.1f}s")
    return True


def _prepare_in_background(slug: str, session_id: str) -> None:
    def run():
        try:
            _prepare_session(slug, session_id)
        except Exception as exc:  # noqa: BLE001
            _log(f"warn: could not prepare {slug} {session_id[:8] or ''}: {exc}")
    threading.Thread(target=run, daemon=True, name=f"prepare-{session_id[:8]}").start()


# ── a host site's plain model call ──────────────────────────────────────────
#
# canopy-web's mirror of Anthropic's API (`apps/harness/model_calls.py`) offers each call to
# the site's runners as a `model_call` frame. One with room takes it and has Claude Code make
# it on a subscription login (`canopy_acp.model_call`): no turn, agent, tool or worktree.

#: How many run here at once, beside turns: each is one short Claude Code process. 0 turns it off.
SITE_CALLS_MAX = int(os.environ.get("SITE_CALLS_MAX", "") or 3)
_SITE_CALL_ROOM = threading.Semaphore(SITE_CALLS_MAX)
#: How often the answer so far is sent, and how often a quiet one says it is alive.
SITE_CALL_SEND_SECONDS = 0.1
SITE_CALL_ALIVE_SECONDS = 15.0


def _site_call_logins(now: float | None = None) -> list[tuple[str, str, str]]:
    """The subscription logins to try, the one turns use first. Never an API key: a site's calls
    must not start billing per token. One known capped, dead or out of credit is left out."""
    now = time.time() if now is None else now
    entries = _CLAUDE_CREDS[_CLAUDE_CRED_I:] + _CLAUDE_CREDS[:_CLAUDE_CRED_I]
    with _PROBES_LOCK:
        probes = dict(_PROBES)

    def usable(label: str) -> bool:
        probe = probes.get(label) or {}
        if probe.get("status") == "capped":
            return _probe_reset(probe) <= now
        return probe.get("status") not in ("dead", "no_credit")

    return [e for e in entries if not _is_api_key(e[0]) and e[1] != "ANTHROPIC_API_KEY" and usable(e[0])]


def _site_call_fault(error: dict) -> str | None:
    """Whether a call failed because of the login it ran on: "capped", "dead", "no_credit", or
    None for the request's own error. A 400 is always the request's: it can quote the site's words."""
    text, status = error["message"], error["status"]
    if status in (400, 404, 413):
        return None
    if _is_out_of_credit(text):
        return "no_credit"
    if _is_usage_cap(text):
        return "capped"
    return "dead" if status == 401 or _is_auth_required(text) else None


class _SiteCallReport:
    """Sends a call's events to canopy-web in numbered parts, from a thread of its own so the
    model's stream never waits on the network."""

    def __init__(self, path: str, post=None):
        self._post = post or (lambda body: _api("POST", path, body))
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
        self._error = error and {k: error[k] for k in ("status", "type", "message")}
        self._over.set()
        self._thread.join(60)

    def _loop(self) -> None:
        # The first part goes at once: it tells the site its call was taken.
        seq, last = 0, float("-inf")
        while self.listening:
            over = self._over.wait(SITE_CALL_SEND_SECONDS)
            with self._lock:
                events, self._events = self._events, []
            if not (events or over or time.monotonic() - last >= SITE_CALL_ALIVE_SECONDS):
                continue
            status, body = self._post({"seq": seq, "events": events, "done": over,
                                       "error": self._error if over else None})
            seq, last = seq + 1, time.monotonic()
            # Not retried: canopy-web may have had it, and a part twice reads as one lost.
            self.listening = status == 200 and bool((body or {}).get("listening"))
            if over:
                return


def _serve_site_call(runner_id: str, call_id: str) -> bool:
    """Take one offered call and answer it. False when there was nothing to take or no login."""
    from canopy_acp import model_call  # noqa: PLC0415 — off the clone, exposed at start

    logins = _site_call_logins()
    if not logins:
        return False
    path = f"/runners/{runner_id}/model-calls/{call_id}"
    status, call = _api("POST", f"{path}/take", {}, quiet=True)
    if status != 200 or not call:
        return False  # another runner has it
    started = time.time()
    report = _SiteCallReport(f"{path}/parts")
    error: dict | None = {"status": 502, "type": "api_error", "message": "the runner failed"}
    label = ""
    try:
        for entry in logins:
            label = entry[0]
            error = model_call.run(CLAUDE_BIN, _env_for_credential(entry), call["body"], report.emit,
                                   betas=call.get("betas") or "")
            fault = _site_call_fault(error) if error else None
            if not fault or report.sent_any or not report.listening:
                break
            _record_outcome(label, fault, detail=error["message"][:300], reset=_cap_reset_epoch(error["message"]))
            # Whose login and when it resets is not the site's to read.
            error = ({"status": 429, "type": "rate_limit_error", "message": "canopy's Claude usage is at its limit"}
                     if fault == "capped" else
                     {"status": 503, "type": "api_error", "message": "canopy's Claude login needs attention"})
    finally:
        report.finish(error)
        _log(f"site call {call_id[:8]}: {(error or {}).get('status', 200)} on {label} "
             f"in {time.time() - started:.1f}s")
    return True


def _site_call_in_background(runner_id: str, call_id: str) -> None:
    if SENSITIVE_DATA_MODE or not _CHAT_ID.match(call_id) or not _SITE_CALL_ROOM.acquire(blocking=False):
        return

    def run():
        try:
            _serve_site_call(runner_id, call_id)
        except Exception as exc:  # noqa: BLE001 — one call never takes the box down
            _log(f"warn: site call {call_id[:8]} failed: {type(exc).__name__}: {exc}")
        finally:
            _SITE_CALL_ROOM.release()
    threading.Thread(target=run, daemon=True, name=f"site-call-{call_id[:8]}").start()


def _model_env(env: dict) -> dict:
    """`env` with the turn's model (`_turn_model`) as `ANTHROPIC_MODEL`, which Claude
    Code reads before its settings — how a turn the CLI is not spawned for directly
    (the ACP adapter starts it) still starts on its agent's model."""
    model = getattr(_TURN_ENV, "model", None)
    return {**env, "ANTHROPIC_MODEL": model} if model else env


def _cli_refusal(turn: dict) -> str | None:
    """Why this box may not run `turn` on its executor's agent CLI, or None. A turn
    from a server that names no CLI ran on Claude Code."""
    want = str(turn.get("cli") or "claude-code")
    have = _executor().cli
    if want == have:
        return None
    return (f"cli_mismatch: this turn was claimed for {want}, and this box's executor "
            f"({_executor().name}) runs {have}")


# ── turns that outlive the daemon ───────────────────────────────────────────
#
# An update used to cost every running turn: the updater could install only on an
# idle box (a busy one never updated — cloud-ec2-live sat a day behind back-to-back
# turns), and a restart killed the unit's whole cgroup, so a turn's `claude` died,
# its lease lapsed and canopy-web swept it LOST with no note.
#
# Now the unit's main process is a small SUPERVISOR (`supervise_main`) that runs the
# daemon as its child and never restarts on an update. Each turn's agent CLI runs
# under a RELAY (`turn_host_main`): a process of its own session that owns the CLI's
# stdio, writes everything it says to a file, and records its exit status — so the
# CLI talks to a file and a socket, never to the daemon's pipes, and the daemon can
# go away under it. An update HANDS OFF: the updater signals the supervisor (SIGHUP),
# the supervisor asks the daemon to leave (SIGUSR1: it stops claiming and exits
# without waiting on its turns), and starts the new bytes, which ADOPT every live
# turn from its state file (`adopt_turns`): leases renewed again, the stream read
# from where it was, and the finish reported exactly as the old daemon would have.
#
# What still stops turns, as before: a stop of the UNIT (the box shutting down, an
# operator's `systemctl stop|restart`), which signals the supervisor SIGTERM; it
# passes that on, the daemon drains as it always did, and systemd's cgroup kill does
# the rest. Turns that cannot be adopted (a caller's confined turn, every turn on a
# sensitive-data box: their environment is built for one process and never written
# down) are counted as `pinned` in the in-flight marker, and the updater waits for them.

TURN_STATE_ROOT = pathlib.Path(os.environ.get("TURN_STATE_ROOT", str(IN_FLIGHT_FILE.parent / "turns")))
SUPERVISOR_FILE = pathlib.Path(os.environ.get("SUPERVISOR_FILE",
                                              str(IN_FLIGHT_FILE.parent / "supervisor.json")))
#: The updater's last decision, for the `update` check (update_runner.sh writes it).
UPDATE_DECISION_FILE = pathlib.Path(os.environ.get("UPDATE_DECISION_FILE",
                                                   str(RUNNER_HOME / "update-last.json")))
RUNNER_FILE = os.path.abspath(__file__)
#: Turns run under a relay and are adopted across a daemon restart. Off: every turn
#: is the daemon's own child again, and an update waits for an idle box.
ADOPT_TURNS = _bool_env("RUNNER_ADOPT_TURNS", True)
#: How long a relay gets to start its CLI and say so.
RELAY_START_TIMEOUT = float(os.environ.get("RELAY_START_TIMEOUT", "20"))
#: How often a stream reader looks for more of a relay's output.
RELAY_POLL_SECONDS = 0.1
#: A handing-off daemon waits this long for a turn that is already reporting its
#: finish, so the finish is never half-posted.
HANDOFF_FINISH_WAIT_SECONDS = 20.0
_HANDOFF = False
#: Turn ids whose finish is being reported right now (`_finish_stop` on a handoff).
_FINISHING: set = set()
_TURN_STATE_LOCK = threading.Lock()
#: Keys never written to a turn's state file: what a claim hands over that only
#: the process it was built for may hold.
_SECRET_KEY_PARTS = ("token", "secret", "password", "chat_key", "credential")


def _supervised() -> bool:
    """Is this daemon a child of the supervisor, so that a turn's relay outlives it?"""
    return os.environ.get("CANOPY_RUNNER_SUPERVISED", "") == "1"


def adoptable_turn(turn: dict) -> bool:
    """Will this turn run under a relay, so a new daemon can adopt it? Never a plain job:
    it has no relay, and a new daemon must not run it again or give it to a model."""
    return (ADOPT_TURNS and _supervised() and not SENSITIVE_DATA_MODE
            and _confined_profile(turn) is None and not turn.get("job"))


def _lifecycle(turn_id: str, event: str, *, post: bool = True, **fields) -> None:
    """One structured line per transition of a turn — claimed, started, adopted,
    lease_renew_failed, exited, reported, lost, swept, handed_off — to the journal
    and, as a `lifecycle` event, to the turn's own ledger, so the turn's page says
    what the runner did with it. Never raises: a record must never cost a turn."""
    record = {"turn": str(turn_id), "event": event,
              **{k: v for k, v in fields.items() if v not in (None, "")}}
    try:
        _log("turn-lifecycle " + json.dumps(record, sort_keys=True, default=str))
    except Exception:  # noqa: BLE001
        pass
    if not post or not turn_id:
        return
    try:
        payload = {k: v for k, v in record.items() if k != "turn"}
        # Its own call: a server that does not know the kind yet refuses only this.
        _api("POST", f"/turns/{turn_id}/events",
             {"events": [{"kind": "lifecycle", "payload": json.loads(json.dumps(payload, default=str))}]})
    except Exception:  # noqa: BLE001
        pass


def _write_json_atomic(path: pathlib.Path, data, mode: int = 0o600) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
    os.fchmod(fd, mode)   # exactly `mode`, whatever the umask: a turn user's relay state is shared by it
    with os.fdopen(fd, "w") as fh:
        json.dump(data, fh, default=str)
    os.replace(tmp, path)


def _without_secrets(value):
    """A turn, as its state file may hold it: every key that names a credential gone."""
    if isinstance(value, dict):
        return {k: _without_secrets(v) for k, v in value.items()
                if not any(p in str(k).lower() for p in _SECRET_KEY_PARTS)}
    if isinstance(value, list):
        return [_without_secrets(v) for v in value]
    return value


def _turn_dir(turn_id: str) -> pathlib.Path | None:
    if not _CHAT_ID.match(str(turn_id or "")):
        return None
    return TURN_STATE_ROOT / str(turn_id)


def _update_turn_state(turn_id: str, **fields) -> None:
    """Merge into a turn's state file (`turn.json`). Best effort."""
    d = _turn_dir(turn_id)
    if d is None:
        return
    try:
        with _TURN_STATE_LOCK:
            TURN_STATE_ROOT.mkdir(parents=True, exist_ok=True)
            os.chmod(TURN_STATE_ROOT, 0o700)
            d.mkdir(mode=0o700, exist_ok=True)
            state = _read_json(d / "turn.json") or {}
            state.update(fields)
            _write_json_atomic(d / "turn.json", state)
    except OSError as exc:
        _log(f"warn: could not write turn {str(turn_id)[:8]}'s state: {exc}")


def _drop_turn_state(turn_id: str) -> None:
    d = _turn_dir(turn_id)
    if d is not None:
        if (_read_json(d / "turn.json") or {}).get("turn_user"):
            try:
                _turn_broker("clear", turn=str(turn_id))
            except OSError as exc:
                _log(f"turn {str(turn_id)[:8]}: could not clear its turn user's files: {exc}")
        shutil.rmtree(d, ignore_errors=True)


def _pid_alive(pid) -> bool:
    try:
        pid = int(pid or 0)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    # A zombie is not alive: its exit is all that is left of it.
    try:
        with open(f"/proc/{pid}/stat") as fh:
            return fh.read().rsplit(")", 1)[-1].split()[0] != "Z"
    except OSError:
        return True


def _is_relay(pid, attempt: pathlib.Path) -> bool:
    """Is `pid` still the relay for this attempt (not a recycled pid)?"""
    if not _pid_alive(pid):
        return False
    try:
        cmdline = pathlib.Path(f"/proc/{int(pid)}/cmdline").read_bytes().split(b"\0")
    except OSError:
        return True  # no /proc (a laptop, a test): the pid check above is all there is
    return b"--turn-host" in cmdline and str(attempt).encode() in cmdline


class _WireReader:
    """Lines of one direction of a relay's wire log, followed as it grows, until
    the relay says its CLI has exited. `last_offset` is where the line just
    yielded starts — the position `canopy_acp`'s stream records."""

    def __init__(self, proc: RelayProc, tag: bytes, *, start: int = 0):
        self._proc = proc
        self._tag = tag
        self.offset = start
        self.last_offset = start
        self._closed = False

    def close(self) -> None:
        self._closed = True

    def __iter__(self):
        path = self._proc.dir / "wire.log"
        fh = None
        partial = b""
        try:
            while not self._closed:
                if fh is None:
                    try:
                        fh = open(path, "rb")
                        fh.seek(self.offset)
                    except OSError:
                        fh = None
                        if self._proc.poll() is not None:
                            return
                        time.sleep(RELAY_POLL_SECONDS)
                        continue
                chunk = fh.readline()
                if chunk.endswith(b"\n"):
                    line_start = self.offset
                    self.offset += len(chunk)
                    line = partial + chunk
                    partial = b""
                    tag, _, data = line.partition(b"\t")
                    if tag == self._tag:
                        self.last_offset = line_start
                        yield data.decode("utf-8", errors="replace")
                    continue
                if chunk:
                    # A line still being written: keep what there is, read the rest later.
                    partial += chunk
                    self.offset += len(chunk)
                    continue
                if self._proc.poll() is not None:
                    # Exited: whatever it wrote before its exit status is in the file.
                    rest = fh.read()
                    if not rest:
                        return
                    fh.seek(self.offset)
                    continue
                time.sleep(RELAY_POLL_SECONDS)
        finally:
            if fh is not None:
                fh.close()


class _FileFollower:
    """A relay's stderr file, followed until its CLI has exited (ACP's stderr drain)."""

    def __init__(self, proc: RelayProc, path: pathlib.Path):
        self._proc = proc
        self._path = path

    def __iter__(self):
        offset = 0
        while True:
            try:
                with open(self._path, "rb") as fh:
                    fh.seek(offset)
                    data = fh.read()
            except OSError:
                data = b""
            if data:
                complete, _, _rest = data.rpartition(b"\n")
                if complete:
                    offset += len(complete) + 1
                    for line in complete.split(b"\n"):
                        yield line.decode("utf-8", errors="replace") + "\n"
                    continue
            if self._proc.poll() is not None:
                return
            time.sleep(0.5)

    def close(self) -> None:
        pass


class _RelayStdin:
    """The write end of a relayed CLI's stdin: its relay's socket. `close()` asks
    the relay to close the CLI's stdin (how ACP ends an adapter); a daemon that
    simply goes away leaves it open, so the CLI keeps running for the next one."""

    def __init__(self, proc: RelayProc):
        self._proc = proc
        self._sock = None
        self._lock = threading.Lock()

    def _connect(self):
        if self._sock is not None:
            return self._sock
        import socket as _socket  # noqa: PLC0415
        deadline = time.monotonic() + RELAY_START_TIMEOUT
        path = str(self._proc.dir / "in.sock")
        dir_fd = None
        if len(path) > 100 and os.path.isdir("/proc/self/fd"):
            # A unix socket's path is capped near 108 bytes: reach it through a
            # descriptor of its directory instead.
            dir_fd = os.open(self._proc.dir, os.O_RDONLY)
            path = f"/proc/self/fd/{dir_fd}/in.sock"
        while True:
            s = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
            try:
                s.connect(path)
                self._sock = s
                return s
            except OSError:
                s.close()
                if time.monotonic() > deadline or self._proc.poll() is not None:
                    raise BrokenPipeError("the turn's relay is not listening")
                time.sleep(RELAY_POLL_SECONDS)
            finally:
                if dir_fd is not None and self._sock is not None:
                    os.close(dir_fd)
                    dir_fd = None

    def write(self, text: str) -> int:
        data = text.encode("utf-8")
        with self._lock:
            self._connect().sendall(data)
        return len(text)

    def flush(self) -> None:
        pass

    def close(self) -> None:
        with self._lock:
            try:
                self._connect().sendall(b"\x00close\n")
            except OSError:
                pass
            if self._sock is not None:
                try:
                    self._sock.close()
                except OSError:
                    pass
                self._sock = None


#: Each agent's turns run as a user of its own (`turn_broker.py`), never as this runner's user,
#: which holds the box's vault key. Off by default, per runner (RUNNER_TURN_USERS=1). A spawn the
#: broker refuses runs the turn as before (the daemon's child), so turning it on never stops a turn.
TURN_USERS = _bool_env("RUNNER_TURN_USERS", False)
TURN_BROKER_SOCKET = os.environ.get("CANOPY_TURN_BROKER_SOCKET", "/run/canopy-turns/sock")


#: How long to wait for the turn broker's answer. Generous for the two that share folders (an
#: agent's first adopt sets an ACL on every file of its clone): giving up runs the turn as the runner.
TURN_BROKER_WAIT = {"spawn": 180, "adopt": 180}


def _turn_broker(op: str, body: bytes = b"", **fields) -> dict:
    """One request to the root turn broker and its reply. Raises OSError on a refusal."""
    conn = socket.socket(socket.AF_UNIX)
    try:
        conn.settimeout(TURN_BROKER_WAIT.get(op, 30))
        conn.connect(TURN_BROKER_SOCKET)
        conn.sendall(json.dumps({"op": op, **fields}).encode() + b"\n" + body)
        buf = b""
        while b"\n" not in buf:
            chunk = conn.recv(65536)
            if not chunk:
                break
            buf += chunk
    finally:
        conn.close()
    try:
        reply = json.loads(buf)
    except ValueError:
        raise OSError("the turn broker isn't answering") from None
    if not isinstance(reply, dict) or reply.get("error") or not reply.get("ok"):
        raise OSError(str((reply or {}).get("error") or "the turn broker refused"))
    return reply


#: Only these agents' turns run as their own users ("" = every agent): turn users go on for one
#: agent of a box at a time, and widen from there.
TURN_USERS_AGENTS = frozenset(s.strip() for s in os.environ.get("RUNNER_TURN_USERS_AGENTS", "").split(",")
                              if s.strip())


def _turn_user_for(slug: str) -> bool:
    """Does this turn run as its agent's own user? Only an agent's turn, with the flag on, and
    the agent on the list when there is one."""
    return bool(TURN_USERS and slug and (not TURN_USERS_AGENTS or slug in TURN_USERS_AGENTS))


def turn_user_adoptions(slug: str, cwd, env: dict, *, home: pathlib.Path | None = None,
                        work_dir: str | None = None) -> list[tuple[str, str]]:
    """(kind, name) of the agent's folders this turn needs on root's side before it can run as the
    agent's own user (turn_broker.adopt): its clone, the worktree it runs in (a chat's session, or
    the turn's own when no chat is behind it), that cwd's transcripts, its gog home and what it
    keeps in ~/.<slug>. Raises OSError for a turn that is not in the agent's folders."""
    home = home or pathlib.Path.home()
    cwd_s = os.path.normpath(str(cwd))
    clone = os.path.normpath(str(home / "agents" / slug))
    out = [("agent", "")]
    for kind, parent in (("session", "sessions"), ("worktree", os.path.join("agents", slug))):
        base = os.path.normpath(os.path.join(work_dir or WORK_DIR, parent))
        if cwd_s == base or cwd_s.startswith(base + os.sep):
            name = cwd_s[len(base) + 1:].split(os.sep, 1)[0]
            if not name:
                raise OSError(f"not in a {kind}'s folder")
            _require_worktree_of(pathlib.Path(base) / name, pathlib.Path(clone))
            out.append((kind, name))
            break
    if len(out) == 2:
        pass
    elif not (cwd_s == clone or cwd_s.startswith(clone + os.sep)):
        raise OSError(f"{cwd_s} is not one of {slug}'s folders")
    out.append(("transcripts", _encode_project_dir(pathlib.Path(cwd_s))))
    if env.get("GOG_HOME") and os.path.normpath(env["GOG_HOME"]) == os.path.normpath(str(home / ".gog" / slug)):
        out.append(("gog", ""))
    out.append(("connections", ""))   # there or not: one connected mid-turn is staged into it
    out += [(kind, "") for kind, rel in (("dot", f".{slug}"), ("delegated", f".canopy/delegated/{slug}"),
                                         ("coach", f".canopy/coach/{slug}")) if os.path.isdir(home / rel)]
    return out


def _open_staged(slug: str) -> None:
    """Let the agent's running turns read the logins just staged for it (each a 0600 file, whose
    mode masks what the turn broker granted on the folder)."""
    for kind in ("delegated", "connections"):
        folder = pathlib.Path.home() / ".canopy" / kind / slug
        if _adopted_link(folder):
            open_to_runner(_tree_of(folder))


def _require_worktree_of(path: pathlib.Path, clone: pathlib.Path) -> None:
    """Raise OSError when `path` is a git worktree of anything but the agent's clone: its git
    folder is one a turn user cannot see, so git would fail all through the turn."""
    try:
        text = (path / ".git").read_text()
    except OSError:
        return   # no .git, or a repo of its own
    gitdir = pathlib.Path(text.partition("gitdir:")[2].strip() or "/nonexistent")
    if not gitdir.resolve().is_relative_to(clone.resolve()):
        raise OSError(f"{path} is a worktree of another repo than {clone.name}'s")


#: (when, turn, why) of the turns that should have run as their agent's own user and ran as the
#: runner: shown in the `turn_users` check, or isolation would be off for them and nobody told.
_TURN_USER_FALLBACKS: collections.deque = collections.deque(maxlen=200)
#: (when, agent) of the turns that did run as their agent's own user, and of those that ran as the
#: runner by design (`_RUNS_AS_THE_RUNNER`): without them "no fallbacks" also reads as "no turns".
_TURN_USER_RUNS: collections.deque = collections.deque(maxlen=2000)
_TURN_USER_BY_DESIGN: collections.deque = collections.deque(maxlen=2000)
#: The same on disk: a daemon is replaced at every release, several times a day.
TURN_USER_FALLBACKS_FILE = IN_FLIGHT_FILE.parent / "turn-user-fallbacks.json"


def _load_turn_user_fallbacks() -> None:
    """What earlier daemons saw, once per daemon."""
    with _TURN_USER_FALLBACKS_LOCK:   # turns fall back on threads of their own
        if _TURN_USER_FALLBACKS_LOADED.is_set():
            return
        doc = _read_json(TURN_USER_FALLBACKS_FILE)
        for into, key, size in ((_TURN_USER_FALLBACKS, "fallbacks", 3), (_TURN_USER_RUNS, "ran", 2),
                                (_TURN_USER_BY_DESIGN, "by_design", 2)):
            kept = [tuple(f) for f in doc.get(key) or []
                    if isinstance(f, list) and len(f) == size and isinstance(f[0], (int, float))]
            into.extendleft(reversed(kept))
        _TURN_USER_FALLBACKS_LOADED.set()


_TURN_USER_FALLBACKS_LOADED = threading.Event()
_TURN_USER_FALLBACKS_LOCK = threading.Lock()
TURN_USER_FALLBACK_WINDOW = 24 * 3600
_RUNS_AS_THE_RUNNER = "a confined or sensitive-data turn runs as the runner"


def _note_turn_user(turn_id: str, into: collections.deque, *entry) -> None:
    _load_turn_user_fallbacks()
    try:
        with _TURN_USER_FALLBACKS_LOCK:
            into.append((time.time(), *entry))
            _write_json_atomic(TURN_USER_FALLBACKS_FILE, {
                "fallbacks": list(_TURN_USER_FALLBACKS), "ran": list(_TURN_USER_RUNS),
                "by_design": list(_TURN_USER_BY_DESIGN)})
    except OSError as exc:
        _log(f"turn {str(turn_id)[:8]}: whose user it ran as is not on record past this daemon ({exc})")


def _note_turn_user_fallback(turn_id: str, why: str, slug: str = "") -> None:
    if why == _RUNS_AS_THE_RUNNER:
        _note_turn_user(turn_id, _TURN_USER_BY_DESIGN, slug)
    else:
        _note_turn_user(turn_id, _TURN_USER_FALLBACKS, str(turn_id)[:8], why[:200])


def _turn_user_tally(now: float | None = None) -> str:
    """Whose turns ran as their own user in the last day, with the count for each, or ""."""
    _load_turn_user_fallbacks()
    now = time.time() if now is None else now

    def counts(entries) -> str:
        n = collections.Counter(str(slug) for at, slug in list(entries) if now - at < TURN_USER_FALLBACK_WINDOW)
        return ", ".join(f"{slug} {k}" for slug, k in sorted(n.items()))
    ran, by_design = counts(_TURN_USER_RUNS), counts(_TURN_USER_BY_DESIGN)
    return "; ".join(s for s in (f"as their own user in the last day: {ran}" if ran else "",
                                 f"as the runner by design: {by_design}" if by_design else "") if s)


def _home_sweeps_note() -> str:
    """What the turn broker's sweeps of the agents' own homes last did (`turn_broker.sweep_homes`)."""
    try:
        doc = json.loads((pathlib.Path(TURN_USERS_ROOT) / (RUNNER_INSTANCE or "default") / "sweeps.json").read_text())
        rows = {str(slug): (int(r["freed"]), int(r["kept"]), str(r.get("error") or "")) for slug, r in doc.items()}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return ""
    if not rows:
        return ""
    kept = ", ".join(f"{slug} {k}" for slug, (_f, k, _e) in sorted(rows.items()) if k)
    failed = ", ".join(f"{slug} ({e[:80]})" for slug, (_f, _k, e) in sorted(rows.items()) if e)
    return (f". Agents' own work folders: {len(rows)} swept, {sum(f for f, _k, _e in rows.values()) / 2**20:.0f} MB freed"
            + (f"; old folders kept for unsaved git work: {kept}" if kept else "")
            + (f"; not swept: {failed}" if failed else ""))


def _turn_user_fallback_note(now: float | None = None) -> str:
    """The last day's fallbacks, this daemon's and those before it, in a sentence, or ""."""
    _load_turn_user_fallbacks()
    now = time.time() if now is None else now
    recent = [f for f in list(_TURN_USER_FALLBACKS) if now - f[0] < TURN_USER_FALLBACK_WINDOW]
    if not recent:
        return ""
    _at, turn, why = recent[-1]
    return (f"{len(recent)} recent turn{'' if len(recent) == 1 else 's'} ran as the runner, not as the agent's "
            f"own user; the last, {turn}: {why}")


def _turn_user_attempt(turn_id: str, argv: list, cwd, env: dict, stdin: bool) -> pathlib.Path:
    """Ask the broker to start this attempt's relay as the agent's own user, in the agent's own
    folders (adopted first: the runner goes on reaching them at the same paths)."""
    slug = getattr(_TURN_ENV, "relay_slug", "") or ""
    # A confined or sensitive-data turn carries a permission layer and read rules of its own
    # (`_native_settings`, `_sensitive_data_mcp_config`): it stays the runner's, as it is today.
    if SENSITIVE_DATA_MODE or env.get("CANOPY_PROFILE") or "--settings" in argv:
        raise OSError(_RUNS_AS_THE_RUNNER)
    for kind, name in turn_user_adoptions(slug, cwd, env):
        try:
            _turn_broker("adopt", slug=slug, kind=kind, name=name)
        except OSError as exc:
            if kind != "dot":
                raise
            # ~/.<slug> can be a folder agents share (~/.config): the turn has one of its own instead.
            _log(f"turn {turn_id[:8]}: ~/.{slug} not shared with it ({exc})")
    if (ATTACHMENT_DIR / str(turn_id)).is_dir():
        _turn_broker("adopt", slug=slug, kind="attachments", name=str(turn_id))
    body = json.dumps({k: str(v) for k, v in env.items()}).encode()
    reply = _turn_broker("spawn", body, turn=turn_id, slug=slug, argv=[str(a) for a in argv],
                         cwd=str(cwd), stdin=bool(stdin), size=len(body))
    return pathlib.Path(reply["attempt"])


class RelayProc:
    """A turn's CLI run under a relay (`turn_host_main`), shaped like a Popen so
    run_claude and canopy_acp drive it as they drive a child: `pid` (the CLI's),
    `poll`, `wait`, `send_signal`/`terminate`/`kill`, `stdout`, `stdin`, `stderr`.

    The CLI is the RELAY's child, not this process's: its exit status comes from
    the relay's `exit.json`, and a relay that is gone without one is `lost`, with
    the words that say so. Made by `spawn` (a new attempt) or `attach` (adopted)."""

    def __init__(self, dir_: pathlib.Path, info: dict, *, host=None, stdin: bool = False,
                 start: int = 0, turn_user: bool = False):
        self.dir = dir_
        #: Run as the agent's own user: signals go through the turn broker.
        self.turn_user = turn_user
        self.pid = int(info.get("child_pid") or 0)
        self.host_pid = int(info.get("host_pid") or 0)
        self._host = host
        self.returncode = None
        self.lost = ""
        self.stderr_path = dir_ / "stderr.log"
        self.stdout = _WireReader(self, b"o", start=start)
        self.stdin = _RelayStdin(self) if stdin else None
        self.stderr = _FileFollower(self, self.stderr_path)

    # -- lifecycle -----------------------------------------------------------------

    @classmethod
    def spawn(cls, turn_id: str, argv: list[str], *, cwd, env: dict, stdin: bool,
              executor: str) -> RelayProc:
        base = _turn_dir(turn_id)
        if base is None:
            raise OSError(f"no state directory for turn {turn_id!r}")
        slug = getattr(_TURN_ENV, "relay_slug", "") or ""
        if _turn_user_for(slug):
            try:
                attempt = _turn_user_attempt(turn_id, argv, cwd, env, stdin)
            except OSError as exc:
                # Never a turn lost to turn users: one the broker refuses is relayed as before.
                _log(f"turn {turn_id[:8]}: not as its agent's own user ({exc}); as the runner")
                _note_turn_user_fallback(turn_id, str(exc), slug)
            else:
                try:
                    info = cls._wait_started(attempt, None)
                except OSError as exc:
                    # The broker started it but the runner never saw its CLI start (a state file
                    # it cannot read, a relay that died). Stop it, so no copy of the turn lives on
                    # as the agent's own user, and relay the turn as the runner instead.
                    _log(f"turn {turn_id[:8]}: its turn user's relay did not start ({exc}); as the runner")
                    _note_turn_user_fallback(turn_id, f"its relay did not start: {exc}")
                    try:
                        _turn_broker("clear", turn=str(turn_id))
                    except OSError as exc2:
                        _log(f"turn {turn_id[:8]}: could not clear its turn user's attempt: {exc2}")
                else:
                    _update_turn_state(turn_id, attempt=attempt.name, attempt_dir=str(attempt),
                                       executor=executor, turn_user=True)
                    _note_turn_user(turn_id, _TURN_USER_RUNS, slug)
                    _watch_turn_memory(turn_id, int(info.get("host_pid") or 0))
                    return cls(attempt, info, stdin=stdin, turn_user=True)
        TURN_STATE_ROOT.mkdir(parents=True, exist_ok=True)
        os.chmod(TURN_STATE_ROOT, 0o700)
        base.mkdir(mode=0o700, exist_ok=True)
        n = 1
        while (base / f"attempt-{n}").exists():
            n += 1
        attempt = base / f"attempt-{n}"
        attempt.mkdir(mode=0o700)
        # The argv carries the prompt, as /proc/<pid>/cmdline already does; the
        # environment (every secret the turn holds) is inherited, never written.
        _write_json_atomic(attempt / "spawn.json", {"argv": argv, "cwd": str(cwd), "stdin": bool(stdin)})
        log = open(attempt / "host.log", "ab")
        try:
            host = subprocess.Popen(
                [sys.executable, RUNNER_FILE, "--turn-host", str(attempt)],
                cwd=str(cwd), env=env, stdin=subprocess.DEVNULL, stdout=log, stderr=log,
                start_new_session=True, close_fds=True)
        finally:
            log.close()
        info = cls._wait_started(attempt, host)
        _update_turn_state(turn_id, attempt=attempt.name, executor=executor)
        _watch_turn_memory(turn_id, getattr(host, "pid", 0))
        return cls(attempt, info, host=host, stdin=stdin)

    @staticmethod
    def _wait_started(attempt: pathlib.Path, host) -> dict:
        deadline = time.monotonic() + RELAY_START_TIMEOUT
        while True:
            info = _read_json(attempt / "host.json")
            if info and info.get("child_pid"):
                return info
            done = "code" in _read_json(attempt / "exit.json")
            if (host is not None and host.poll() is not None) or done or time.monotonic() > deadline:
                # A turn user's relay has no host.log (systemd has its output): its stderr.log.
                log = next((attempt / n for n in ("host.log", "stderr.log") if (attempt / n).exists()), None)
                why = log.read_text(errors="replace")[-500:] if log else ""
                if host is not None:
                    try:
                        host.kill()
                    except OSError:
                        pass
                raise OSError(f"the turn's relay did not start its CLI ({why.strip() or 'no output'})")
            time.sleep(0.05)

    @classmethod
    def attach(cls, attempt: pathlib.Path) -> RelayProc:
        info = _read_json(attempt / "host.json") or {}
        spec = _read_json(attempt / "spawn.json") or {}
        return cls(attempt, info, stdin=bool(spec.get("stdin")), turn_user=bool(spec.get("turn_user")))

    def poll(self):
        if self.returncode is not None:
            return self.returncode
        if self._host is not None:
            self._host.poll()  # reap our own relay once it is done
        done = _read_json(self.dir / "exit.json")
        if done is not None and "code" in done:
            self.returncode = int(done["code"])
            return self.returncode
        if not _is_relay(self.host_pid, self.dir):
            # One more look: the relay writes its exit status just before it exits.
            done = _read_json(self.dir / "exit.json")
            if done is not None and "code" in done:
                self.returncode = int(done["code"])
                return self.returncode
            alive = _pid_alive(self.pid)
            self.lost = (f"[runner] the turn's process (pid {self.pid}) "
                         + ("is running without its relay" if alive else "is gone")
                         + f" and its relay (pid {self.host_pid}) left no exit status — "
                         "killed with the runner (an OOM kill, a reboot, or a stop of "
                         "the runner unit)")
            if alive:
                try:
                    os.kill(self.pid, signal.SIGKILL)
                except OSError:
                    pass
            self.returncode = 255
        return self.returncode

    def wait(self, timeout: float | None = None):
        deadline = None if timeout is None else time.monotonic() + timeout
        while self.poll() is None:
            if deadline is not None and time.monotonic() > deadline:
                raise subprocess.TimeoutExpired("relayed turn", timeout)
            time.sleep(RELAY_POLL_SECONDS)
        return self.returncode

    def send_signal(self, sig) -> None:
        if self.poll() is None and self.pid:
            if self.turn_user:
                # Another user's process: only the broker may signal it. TERM goes to the relay,
                # which passes it on; anything stronger stops the whole attempt.
                name = "TERM" if sig == signal.SIGTERM else "KILL"
                n = self.dir.name.partition("-")[2]
                try:
                    _turn_broker("signal", turn=self.dir.parent.name, attempt=int(n), sig=name)
                except (OSError, ValueError) as exc:
                    _log(f"turn {self.dir.parent.name[:8]}: could not signal its relay: {exc}")
                return
            try:
                os.kill(self.pid, sig)
            except ProcessLookupError:
                pass

    def terminate(self) -> None:
        self.send_signal(signal.SIGTERM)

    def kill(self) -> None:
        self.send_signal(signal.SIGKILL)

    def record_progress(self, progress: dict) -> None:
        """How far through this attempt's stream the turn has emitted and shipped."""
        try:
            _write_json_atomic(self.dir / "progress.json", progress)
        except OSError:
            pass


def _relay_turn_id() -> str:
    """The turn this worker thread is running under a relay, or ""."""
    return getattr(_TURN_ENV, "relay_turn", "") or ""


def _spawn_cli(turn_id: str, cmd: list[str], workdir: pathlib.Path, env: dict,
               stderr_path: pathlib.Path):
    """Start one `claude -p` attempt: under a relay when this turn is adoptable,
    else as this process's child. Returns (proc, stderr file to close or None)."""
    if _relay_turn_id() == turn_id:
        try:
            return RelayProc.spawn(turn_id, cmd, cwd=workdir, env=env, stdin=False,
                                   executor="cli"), None
        except OSError as exc:
            _log(f"turn {turn_id[:8]}: {exc}; running it as the daemon's child (it will not "
                 "survive a restart)")
            _update_turn_state(turn_id, adoptable=False)
            _TURN_ENV.relay_turn = ""
    stderr_file = stderr_path.open("w")
    proc = subprocess.Popen(cmd, cwd=str(workdir), stdout=subprocess.PIPE, stderr=stderr_file,
                            text=True, env=env)
    _watch_turn_memory(turn_id, getattr(proc, "pid", 0))
    return proc, stderr_file


def _acp_spawn_for(turn_id: str):
    """canopy_acp's `spawn` hook for an adoptable turn, or None."""
    if _relay_turn_id() != turn_id:
        return None

    def spawn(argv, *, cwd, env):
        try:
            return RelayProc.spawn(turn_id, list(argv), cwd=cwd, env=env, stdin=True, executor="acp")
        except OSError as exc:
            _log(f"turn {turn_id[:8]}: {exc}; running the adapter as the daemon's child")
            _update_turn_state(turn_id, adoptable=False)
            _TURN_ENV.relay_turn = ""
            proc = subprocess.Popen(argv, cwd=str(cwd), env=env, stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                                    encoding="utf-8", errors="replace", bufsize=1)
            _watch_turn_memory(turn_id, getattr(proc, "pid", 0))
            return proc
    return spawn


def _acp_progress_hooks(turn_id: str):
    """(position, on_flushed) for drive_turn: what a later adopter must not emit again."""
    holder: dict = {}

    def position():
        proc = holder.get("proc")
        if proc is None:
            agent = _acp_agent_for(turn_id)
            proc = getattr(agent, "proc", None)
            if not isinstance(proc, RelayProc):
                return None
            holder["proc"] = proc
        return proc.stdout.last_offset

    def on_flushed(marker):
        proc = holder.get("proc")
        if proc is not None:
            proc.record_progress({"emitted_offset": marker})
    return position, on_flushed


# -- the relay ---------------------------------------------------------------------

#: How often a turn user's relay opens its new conversation files to the runner, and how long the
#: pass over the rest of the turn's folders may take when the CLI has ended.
OPEN_FILES_EVERY = 2.0
OPEN_FILES_BUDGET = 10.0


def open_to_runner(tree: pathlib.Path, deadline: float | None = None) -> int:
    """Give the other user (the runner; for `_open_staged`, the turn user) what the folder's ACL
    already grants it, on this user's own files under `tree`. A file made 0600 (Claude Code's
    transcripts, a keyring, a staged login) or a folder made 0700 or 0755 has a mode that masks
    the ACL: the runner could not read the conversation, so its reply never reached canopy-web,
    nor clean the folder up. Links are not followed. -> how many it changed."""
    uid, changed = os.getuid(), 0

    def fix(path: str) -> None:
        nonlocal changed
        try:
            st = os.lstat(path)
            want = 0o070 if stat.S_ISDIR(st.st_mode) else 0o060 if stat.S_ISREG(st.st_mode) else 0
            if want and st.st_mode & 0o200 == 0:
                want &= ~0o020   # read-only for its owner (a git object): so for the runner
            if st.st_uid == uid and want & ~st.st_mode:
                os.chmod(path, stat.S_IMODE(st.st_mode) | want)
                changed += 1
        except OSError:
            pass

    fix(str(tree))
    for top, dirs, files in os.walk(tree, onerror=lambda e: None):
        if deadline is not None and time.monotonic() > deadline:
            break
        for name in dirs + files:
            fix(os.path.join(top, name))
    return changed


def own_browsers(env: dict) -> None:
    """A turn user's own Playwright browsers folder, holding a link to every shared build. The
    shared folder is read-only and holds only the builds plugins pin, so a tool on another
    Playwright (canopy's Python runtime takes the newest) could neither find its browser there
    nor install it; here `playwright install` adds just the missing one, kept in the agent's
    home. Runs as the turn user. On any failure the turn keeps the shared folder."""
    shared = pathlib.Path(env.get("PLAYWRIGHT_BROWSERS_PATH") or "")
    home = pathlib.Path(env.get("HOME") or "")
    own = home / ".cache" / "ms-playwright"
    if not env.get("CANOPY_SHARED_ENV") or not home.is_absolute() or not shared.is_dir() or shared == own:
        return
    try:
        own.mkdir(parents=True, exist_ok=True)
        for link in own.iterdir():
            if link.is_symlink() and not link.exists():
                link.unlink(missing_ok=True)   # a shared build that has since been removed
        for build in shared.iterdir():
            mine = own / build.name
            if build.name.startswith(".") or not build.is_dir() or os.path.lexists(mine):
                continue
            with contextlib.suppress(FileExistsError):   # another turn of this agent, starting too
                mine.symlink_to(build)
        env["PLAYWRIGHT_BROWSERS_PATH"] = str(own)
    except OSError as exc:
        print(f"turn-host: no browsers folder of its own ({exc})", file=sys.stderr)


def turn_host_main(attempt_dir: str) -> int:
    """`cloud_runner.py --turn-host <dir>`: run one CLI for a turn and outlive the
    daemon that asked for it. Its stdout goes to `wire.log` (`o\\t<line>`), what the
    daemon writes to its stdin arrives on `in.sock` and is logged (`i\\t<line>`)
    before it is passed on, its stderr to `stderr.log`; its exit status to
    `exit.json`, which is what a daemon — this one's or the next — reads."""
    attempt = pathlib.Path(attempt_dir)
    spec = _read_json(attempt / "spawn.json") or {}
    argv = spec.get("argv") or []
    if not argv:
        print("turn-host: no argv in spawn.json", file=sys.stderr)
        return 2
    # A stop reaches the CLI by its own pid; the relay ends only when the CLI does.
    # SIGTERM (the box going down) is passed on, and the relay still records the exit.
    for sig in (signal.SIGHUP, signal.SIGINT, signal.SIGUSR1):
        signal.signal(sig, signal.SIG_IGN)
    child_box: dict = {}

    def _forward(signum, _frame):
        child = child_box.get("child")
        if child is not None and child.poll() is None:
            try:
                child.send_signal(signum)
            except OSError:
                pass
    signal.signal(signal.SIGTERM, _forward)
    wire = open(attempt / "wire.log", "ab", buffering=0)
    wire_lock = threading.Lock()

    def wire_write(tag: bytes, data: bytes) -> None:
        with wire_lock:
            wire.write(tag + b"\t" + data.rstrip(b"\r\n") + b"\n")

    # A turn run as its agent's own user (turn_broker.py): the environment arrives in a file only
    # this user can read, and is gone before anything is started.
    env = None
    if spec.get("turn_user"):
        env_file = attempt / "env.json"
        try:
            env = json.loads(env_file.read_text())
        except (OSError, ValueError):
            print("turn-host: no environment for the turn", file=sys.stderr)
            return 2
        finally:
            env_file.unlink(missing_ok=True)
        if not isinstance(env, dict):
            return 2
        own_browsers(env)
    stderr = open(attempt / "stderr.log", "ab")
    want_stdin = bool(spec.get("stdin"))
    # Under its agent's own user the relay's files are read by the RUNNER (through the folder's
    # ACL): a 0600 one masks that ACL, and the daemon never sees the CLI start (host.json) or end.
    state_mode = 0o660 if spec.get("turn_user") else 0o600
    # The CLI gets its cwd from the spec; the relay itself sits in the attempt's dir.
    os.chdir(attempt)
    child = subprocess.Popen(argv, cwd=spec.get("cwd") or None, env=env,
                             stdin=subprocess.PIPE if want_stdin else subprocess.DEVNULL,
                             stdout=subprocess.PIPE, stderr=stderr, bufsize=0)
    child_box["child"] = child
    _write_json_atomic(attempt / "host.json",
                       {"host_pid": os.getpid(), "child_pid": child.pid, "started_at": time.time()},
                       mode=state_mode)
    if want_stdin:
        threading.Thread(target=_turn_host_inbox, args=(attempt, child, wire_write, state_mode),
                         daemon=True, name="relay-inbox").start()
    cwd = pathlib.Path(spec.get("cwd") or attempt)
    transcripts = None
    if spec.get("turn_user"):
        home = pathlib.Path(env.get("HOME") or "/nonexistent")
        transcripts = home / ".claude" / "projects" / _encode_project_dir(cwd)

        def _keep_open() -> None:
            while child.poll() is None:
                open_to_runner(transcripts)
                time.sleep(OPEN_FILES_EVERY)
        threading.Thread(target=_keep_open, daemon=True, name="relay-open").start()
    try:
        for line in iter(child.stdout.readline, b""):
            wire_write(b"o", line)
    except Exception as exc:  # noqa: BLE001 — still record the exit below
        print(f"turn-host: reading the CLI failed: {exc}", file=sys.stderr)
    code = child.wait()
    if transcripts is not None:
        # Before exit.json: the daemon reads the conversation as soon as that is there.
        open_to_runner(transcripts)
        end = time.monotonic() + OPEN_FILES_BUDGET
        for tree in (env.get("GOG_HOME"), str(cwd)):
            if tree:
                open_to_runner(pathlib.Path(tree), end)
    _write_json_atomic(attempt / "exit.json", {"code": code, "at": time.time()}, mode=state_mode)
    try:
        (attempt / "in.sock").unlink(missing_ok=True)
    except OSError:
        pass
    return 0


def _turn_host_inbox(attempt: pathlib.Path, child, wire_write, sock_mode: int = 0o600) -> None:
    """The relay's stdin side: one daemon at a time connects to `in.sock`; its lines
    go to the CLI. A daemon that disconnects (it was restarted) leaves the CLI's
    stdin open for the next one; `\\x00close` closes it."""
    import socket as _socket  # noqa: PLC0415
    path = attempt / "in.sock"
    try:
        path.unlink(missing_ok=True)
    except OSError:
        pass
    srv = _socket.socket(_socket.AF_UNIX, _socket.SOCK_STREAM)
    # Bound by its name inside the attempt's directory (the relay's own cwd, set in
    # turn_host_main): a unix socket's full path is capped near 108 bytes.
    srv.bind("in.sock")
    # 0660 for a turn under its agent's own user: the runner reaches it through the folder's ACL.
    os.chmod(path, sock_mode)
    srv.listen(2)
    while child.poll() is None:
        try:
            conn, _ = srv.accept()
        except OSError:
            return
        with conn, conn.makefile("rb") as fh:
            for line in fh:
                if line == b"\x00close\n":
                    try:
                        child.stdin.close()
                    except OSError:
                        pass
                    continue
                wire_write(b"i", line)
                try:
                    child.stdin.write(line if line.endswith(b"\n") else line + b"\n")
                    child.stdin.flush()
                except (OSError, ValueError):
                    pass


# -- the supervisor ----------------------------------------------------------------

#: A daemon that exits this many times inside SUPERVISOR_CRASH_WINDOW hands the
#: problem to systemd (the supervisor exits; the unit restarts as it always has).
SUPERVISOR_CRASH_LIMIT = 5
SUPERVISOR_CRASH_WINDOW = 300.0
SUPERVISOR_RESTART_DELAY = 10.0
#: How long a handing-off daemon gets to leave before it is killed (its turns are not).
HANDOFF_EXIT_TIMEOUT = 60.0


def supervise_main(*, popen=subprocess.Popen, sleep=time.sleep, clock=time.monotonic) -> int:
    """The unit's main process: run the daemon as a child, and on SIGHUP replace it
    with the bytes now on disk WITHOUT stopping the unit — every turn's relay is in
    the unit's cgroup and keeps running. SIGTERM (a stop of the unit) is passed to
    the daemon, which drains as it always did. Deliberately small: this code runs
    from the unit's start until its stop, through every update."""
    state = {"child": None, "stopping": False, "handoff": False, "started": 0.0}

    def _log_s(msg: str) -> None:
        _log(f"supervisor: {msg}")

    def _on_term(signum, _frame):
        state["stopping"] = True
        child = state["child"]
        if child is not None and child.poll() is None:
            try:
                child.send_signal(signal.SIGTERM)
            except OSError:
                pass

    def _on_hup(_signum, _frame):
        state["handoff"] = True
        child = state["child"]
        if child is not None and child.poll() is None:
            try:
                child.send_signal(signal.SIGUSR1)
            except OSError:
                pass

    signal.signal(signal.SIGTERM, _on_term)
    signal.signal(signal.SIGINT, _on_term)
    signal.signal(signal.SIGHUP, _on_hup)
    exits: list[float] = []
    env = {**os.environ, "CANOPY_RUNNER_SUPERVISED": "1"}
    # A runner of a machine of several reads its env from root's file at the unit's start. A
    # handoff starts the next daemon with that file AS IT NOW STANDS, as a restart would: root
    # rewrites it to switch a box feature on (`apply_egress`) and hands off a busy runner
    # instead of waiting for it to be idle. Unreadable: the env this unit started with.
    env_file = RUNNER_ETC / f"{RUNNER_INSTANCE}.env" if RUNNER_INSTANCE else None
    from_file = read_env_file(env_file) if env_file else {}
    last_code = 0
    while True:
        state["handoff"] = False
        child = popen([sys.executable, RUNNER_FILE, "--daemon"], env=env)
        state["child"] = child
        state["started"] = time.time()
        try:
            SUPERVISOR_FILE.parent.mkdir(parents=True, exist_ok=True)
            _write_json_atomic(SUPERVISOR_FILE, {"pid": os.getpid(), "daemon_pid": child.pid,
                                                 "daemon_started_at": state["started"],
                                                 "handoff": 1}, mode=0o644)
        except OSError as exc:
            _log_s(f"could not write {SUPERVISOR_FILE}: {exc}")
        _log_s(f"daemon started (pid {child.pid})")
        handoff_at = None
        while True:
            code = child.poll()
            if code is not None:
                break
            if state["handoff"] and handoff_at is None:
                handoff_at = clock()
            if handoff_at is not None and clock() - handoff_at > HANDOFF_EXIT_TIMEOUT:
                _log_s(f"daemon {child.pid} did not leave within {HANDOFF_EXIT_TIMEOUT:.0f}s "
                       "of a handoff; killing it (its turns keep running)")
                try:
                    child.kill()
                except OSError:
                    pass
                handoff_at = clock() + 3600
            sleep(0.5)
        last_code = code
        if state["stopping"]:
            _log_s(f"daemon exited {code}; the unit is stopping")
            try:
                SUPERVISOR_FILE.unlink(missing_ok=True)
            except OSError:
                pass
            return code if code and code > 0 else 0
        if state["handoff"]:
            _log_s(f"daemon {child.pid} handed off (exit {code}); starting the installed bytes")
            now_file = read_env_file(env_file) if env_file else {}
            if now_file and now_file != from_file:
                for key in set(from_file) - set(now_file):
                    env.pop(key, None)
                env.update(now_file)
                changed = sorted(k for k in set(from_file) | set(now_file) if from_file.get(k) != now_file.get(k))
                _log_s(f"its env file changed ({', '.join(changed)}): the next daemon takes it")
                from_file = now_file
            continue
        if code == REFRESH_EXIT_CODE:
            # A self-refresh (`_exit_for_refresh`): a new daemon re-runs the bootstrap.
            _log_s(f"daemon {child.pid} exited to refresh; starting it again")
            continue
        if code == 0:
            # A daemon that chose to stop (nothing to pair yet, …): so does the unit,
            # exactly as when the daemon was the unit's main process.
            _log_s("daemon exited 0; stopping")
            return 0
        now = clock()
        exits = [t for t in exits if now - t < SUPERVISOR_CRASH_WINDOW] + [now]
        if len(exits) >= SUPERVISOR_CRASH_LIMIT:
            _log_s(f"daemon exited {len(exits)} times in {SUPERVISOR_CRASH_WINDOW:.0f}s "
                   f"(last {code}); leaving it to systemd")
            return last_code if last_code and last_code > 0 else 1
        _log_s(f"daemon exited {code} unexpectedly; restarting it in "
               f"{SUPERVISOR_RESTART_DELAY:.0f}s (its turns keep running)")
        waited = 0.0
        while waited < SUPERVISOR_RESTART_DELAY and not state["stopping"] and not state["handoff"]:
            sleep(0.5)
            waited += 0.5
        if state["stopping"]:
            return last_code if last_code and last_code > 0 else 0


def _handle_handoff(*_a):
    """SIGUSR1 from the supervisor: an update. Stop claiming and leave WITHOUT
    waiting on the turns — the next daemon adopts them. Flags only (see _handle_stop)."""
    global _stop, _HANDOFF
    _stop = True
    _HANDOFF = True


# -- adoption ----------------------------------------------------------------------

def _wire_scan(attempt: pathlib.Path) -> dict:
    """What an ACP attempt's wire log says the adopter needs: the `session/prompt`
    in flight (its id, session and offset), the first id not yet used, the agent
    requests already answered, and the adapter's `initialize` result."""
    out = {"prompt_id": None, "prompt_offset": None, "session_id": "", "next_id": 1,
           "answered": set(), "size": 0, "init": {}}
    init_id = None
    try:
        data = (attempt / "wire.log").read_bytes()
    except OSError:
        return out
    offset = 0
    for raw in data.splitlines(keepends=True):
        here = offset
        offset += len(raw)
        if not raw.endswith(b"\n"):
            break
        tag, _, body = raw.rstrip(b"\n").partition(b"\t")
        awaiting_init = init_id is not None and not out["init"]
        if tag != b"i" and not (tag == b"o" and awaiting_init):
            continue
        try:
            msg = json.loads(body)
        except ValueError:
            continue
        if not isinstance(msg, dict):
            continue
        mid = msg.get("id")
        if tag == b"o":
            if mid == init_id and not msg.get("method") and isinstance(msg.get("result"), dict):
                out["init"] = msg["result"]
            continue
        if msg.get("method") == "initialize":
            init_id = mid
        if msg.get("method"):
            if isinstance(mid, int):
                out["next_id"] = max(out["next_id"], mid + 1)
            if msg["method"] == "session/prompt" and mid is not None:
                out["prompt_id"], out["prompt_offset"] = mid, here
                out["session_id"] = ((msg.get("params") or {}).get("sessionId") or "")
        elif mid is not None:
            out["answered"].add(mid)  # our reply to an agent request
    out["size"] = offset
    return out


def adopt_turns(runner_id: str) -> dict:
    """At start, before any sweep: take over every turn a previous daemon left.

    A turn whose relay is alive, or whose CLI exited while no daemon was there, is
    ADOPTED (`_adopt_turn`, on its own worker). One whose process is gone with no
    exit status is reported failed with the reason; one still being set up when the
    daemon went is reported failed without a session (canopy-web runs it again).
    Never touches what an adopted turn holds. Returns {adopted, reported, swept}."""
    summary = {"adopted": [], "reported": [], "swept": []}
    if not TURN_STATE_ROOT.is_dir():
        return summary
    for d in sorted(TURN_STATE_ROOT.iterdir()):
        try:
            _adopt_one(runner_id, d, summary)
        except Exception as exc:  # noqa: BLE001 — one turn never costs the others theirs
            _unstage_connections(d.name)  # nothing reserved for it outlives the failure
            _log(f"adopt: could not take over {d.name[:8]}: {exc}")
    _log(f"adopt: {len(summary['adopted'])} turn(s) adopted [{', '.join(summary['adopted'])}]; "
         f"{len(summary['reported'])} reported failed [{', '.join(summary['reported'])}]; "
         f"{len(summary['swept'])} swept [{', '.join(summary['swept'])}]")
    return summary


def _state_attempt(d: pathlib.Path, state: dict) -> pathlib.Path | None:
    """The attempt a turn's state names. A turn run as its agent's own user keeps it in the
    broker's folder (`attempt_dir`), not under the runner's own state directory `d`."""
    if state.get("attempt_dir"):
        return pathlib.Path(state["attempt_dir"])
    return d / state["attempt"] if state.get("attempt") else None


def _adopt_one(runner_id: str, d: pathlib.Path, summary: dict) -> None:
    """`adopt_turns`, for one turn's state directory."""
    turn_id = d.name
    if not d.is_dir() or not _CHAT_ID.match(turn_id):
        return
    state = _read_json(d / "turn.json") or {}
    turn = state.get("turn") or {}
    if not turn or state.get("runner_id") not in (None, runner_id):
        shutil.rmtree(d, ignore_errors=True)
        summary["swept"].append(f"{turn_id[:8]} (no usable state)")
        return
    turn["_resume_id"] = turn.get("_resume_id") or ""
    if state.get("reported"):
        # Its finish was posted; only the cleanup was cut short.
        _adopted_cleanup(turn_id, state)
        summary["swept"].append(f"{turn_id[:8]} (already reported)")
        _lifecycle(turn_id, "swept", post=False, why="finish already reported")
        return
    if turn.get("job"):
        # A job the last daemon held: `_job_restart_sweep` has already stopped whatever it
        # left. It may have written, so it is reported, and never run again.
        fstatus, _ = _post_finish(turn_id,
                          {"status": "failed", "result_note": JOB_RESTARTED_NOTE})
        _lifecycle(turn_id, "lost", reason="restarted during a job", agent=state.get("slug"), http=fstatus)
        _unstage_connections(turn_id)
        _adopted_cleanup(turn_id, state)
        summary["reported"].append(f"{turn_id[:8]} (job)")
        return
    attempt = _state_attempt(d, state)
    if state.get("phase") != "running" or attempt is None or not attempt.is_dir():
        note = ("[runner] the runner restarted while this turn was being set up; "
                "its agent never started, so canopy-web may run it again")
        _post_finish(turn_id, {"status": "failed", "result_note": note})
        _lifecycle(turn_id, "lost", reason="restarted during setup", agent=state.get("slug"))
        _adopted_cleanup(turn_id, state)
        summary["reported"].append(f"{turn_id[:8]} (setup)")
        return
    info = _read_json(attempt / "host.json") or {}
    exited = (attempt / "exit.json").exists()
    if state.get("executor") == "acp" and _wire_scan(attempt)["prompt_id"] is None:
        # An ACP adapter the last daemon started but never sent `session/prompt`: the
        # relay logs every stdin line BEFORE it forwards it (`wire_write(b"i", ...)`), so
        # no prompt in the log proves the agent never got the message. That is a turn
        # cut off during its setup, not a failed attempt: stop the adapter and report it
        # WITHOUT a session, so canopy-web runs it again (`finish_turn`'s sessionless
        # requeue). Reporting the session the adapter opened would make a message that
        # reached nobody terminal.
        if not exited:
            try:
                _stop_adopted_cli(RelayProc.attach(attempt))
            except Exception as exc:  # noqa: BLE001 — still reported
                _log(f"adopt: could not stop the unprompted adapter of {turn_id[:8]}: {exc}")
        note = ("[runner] the runner restarted before this turn's agent was given its "
                "message; nothing reached it, so canopy-web may run it again")
        fstatus, _ = _post_finish(turn_id, {"status": "failed", "result_note": note})
        _lifecycle(turn_id, "lost", reason="restarted before the prompt", agent=state.get("slug"),
                   http=fstatus)
        _unstage_connections(turn_id)
        _adopted_cleanup(turn_id, state)
        summary["reported"].append(f"{turn_id[:8]} (never prompted)")
        return
    if not exited and not _is_relay(info.get("host_pid"), attempt):
        proc = RelayProc.attach(attempt)
        proc.poll()
        note = proc.lost or "[runner] the turn's process was gone when the runner restarted"
        body = {"status": "failed", "result_note": _result_note(note, turn)}
        if state.get("cli_session_id"):
            body["session_key"] = state["cli_session_id"]
        fstatus, _ = _post_finish(turn_id, body)
        _lifecycle(turn_id, "lost", reason="process gone at adoption", pid=info.get("child_pid"),
                   agent=state.get("slug"), session=state.get("cli_session_id"), http=fstatus)
        _adopted_cleanup(turn_id, state)
        summary["reported"].append(f"{turn_id[:8]} (process gone)")
        return
    if not _adopted_confined(state):
        # Before the start clear, which spares what an adopted turn holds.
        _reserve_adopted_connections(runner_id, turn_id, state.get("slug") or "",
                                     state.get("connections"))
    try:
        with _TURNS_LOCK:
            _IN_FLIGHT[turn_id] = None
        thread = threading.Thread(target=_adopt_turn, args=(runner_id, turn_id, state),
                                  daemon=True, name=f"adopted-{turn_id[:8]}")
        with _TURNS_LOCK:
            _IN_FLIGHT[turn_id] = thread
        _ADOPTED.add(turn_id)
        thread.start()
    except Exception as exc:  # noqa: BLE001 — one turn never costs the others theirs
        # No worker will follow it: it ends as `_adopt_turn` ends a turn it cannot
        # follow — connections released, CLI stopped, reported failed, state kept.
        _ADOPTED.discard(turn_id)
        with _TURNS_LOCK:
            _IN_FLIGHT.pop(turn_id, None)
            _STARTED_AT.pop(turn_id, None)
        _log(f"adopt: could not start a worker for {turn_id[:8]}: {exc}")
        _unstage_connections(turn_id)
        proc = None
        try:
            proc = RelayProc.attach(attempt)
        except Exception:  # noqa: BLE001 — nothing to stop, still reported
            pass
        _stop_adopted_cli(proc)
        _conclude_adopted(runner_id, turn_id, turn, state, False,
                          f"runner error while adopting the turn: {exc}",
                          state.get("cli_session_id") or "", pathlib.Path(state["cwd"]) if state.get("cwd") else None,
                          state.get("slug") or "")
        _adopted_cleanup(turn_id, state, keep_state=True)
        summary["reported"].append(f"{turn_id[:8]} (worker did not start)")
        return
    summary["adopted"].append(f"{turn_id[:8]} ({state.get('executor') or '?'}"
                              f"{', exited' if exited else ''})")


#: Turn ids this daemon adopted: the start sweeps leave what they hold alone.
_ADOPTED: set = set()


def _adopted_confined(state: dict) -> bool:
    """Whether an adopted turn is a confined (caller's) one, which holds no credential:
    as its daemon recorded it, or as its turn says (a state file from before `confined`)."""
    return bool(state.get("confined")) or _confined_profile(state.get("turn") or {}) is not None


def _adopted_cwds() -> set[str]:
    """The worktrees adopted turns are working in."""
    out = set()
    for tid in list(_ADOPTED):
        state = _read_json(TURN_STATE_ROOT / tid / "turn.json") or {}
        if state.get("cwd"):
            out.add(str(state["cwd"]))
    return out


def _adopted_cleanup(turn_id: str, state: dict, *, keep_state: bool = False) -> None:
    """What `_run_turn`'s `finally` does for a turn, for one this daemon did not run.
    `keep_state` keeps its (secret-free) state file: a turn that failed to be adopted,
    kept for diagnosis; the next daemon sweeps it as already reported."""
    remove_turn_env(str(turn_id))
    _remove_agent_token(str(turn_id))
    _remove_scoped_token(str(turn_id))
    if not keep_state:
        _drop_turn_state(turn_id)


def _stop_adopted_cli(proc) -> None:
    """A turn concluded failed while its CLI may still run: stop it, then wait for the
    relay to record its exit (SIGKILL after a grace). Never raises."""
    if proc is None:
        return
    try:
        if proc.poll() is not None:
            return
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
    except Exception as exc:  # noqa: BLE001
        _log(f"warn: could not stop an adopted turn's CLI (pid {getattr(proc, 'pid', '?')}): {exc}")


def _adopt_turn(runner_id: str, turn_id: str, state: dict) -> None:
    """Finish a turn a previous daemon started: renew its lease, read its CLI's
    output from where that daemon was, and report it exactly as `_run_turn` would."""
    turn = state.get("turn") or {}
    cwd = pathlib.Path(state["cwd"]) if state.get("cwd") else None
    slug = state.get("slug") or ""
    attempt = _state_attempt(TURN_STATE_ROOT / turn_id, state)
    executor = state.get("executor") or "cli"

    def emit(events, _tid=turn_id):
        _note_server_calls(_tid, events)
        _api("POST", f"/turns/{_tid}/events", {"events": events})

    _TURN_ENV.relay_turn = turn_id
    keep_state = False
    # Everything inside the try whose finally unstages: any raise lets go of what
    # adoption reserved (`_reserve_adopted_connections`).
    try:
        proc = None
        try:
            proc = RelayProc.attach(attempt)
            exited = proc.poll() is not None
            if not exited:
                _watch_turn_memory(turn_id, proc.host_pid, state.get("memory"))
            _lifecycle(turn_id, "adopted", pid=proc.pid, agent=slug, executor=executor,
                       session=state.get("cli_session_id"), attempt=attempt.name, exited=exited)
            lease_stop = _start_lease_renewal(runner_id, turn_id)
        except Exception as exc:  # noqa: BLE001
            # The turn cannot be followed: it ends failed as the read below would, its
            # CLI is stopped, and its state stays (marked reported) for diagnosis.
            keep_state = True
            _unstage_connections(turn_id)
            _stop_adopted_cli(proc)
            _conclude_adopted(runner_id, turn_id, turn, state, False,
                              f"runner error while adopting the turn: {exc}",
                              state.get("cli_session_id") or "", cwd, slug)
            return
        try:
            if exited or _adopted_confined(state):
                # A CLI that already exited needs no token; a confined turn holds none.
                _unstage_connections(turn_id)
            else:
                # As a new turn's start.
                _adopt_connections(runner_id, turn_id, slug)
                _update_turn_state(turn_id, connections=_held_connections(turn_id))
            if executor == "acp":
                ok, text, cli_session_id = _adopt_acp(turn_id, proc, emit, cwd, state)
            else:
                _register_cli_proc(turn_id, proc)
                ok, text, cli_session_id, _n, _err = _stream_claude(
                    proc, turn_id, emit, proc.stderr_path,
                    progress=_read_json(attempt / "progress.json") or {})
        except Exception as exc:  # noqa: BLE001
            ok, text, cli_session_id = False, f"runner error while adopting the turn: {exc}", ""
        finally:
            lease_stop.set()
            _unstage_connections(turn_id)
        cli_session_id = cli_session_id or state.get("cli_session_id") or ""
        fault = _CREDENTIAL_FAULT.pop(turn_id, None)
        _CAP_RESET_HINT.pop(turn_id, None)
        if not ok and fault:
            # The old daemon would have run it again on the next credential; an
            # adopted turn ends on the attempt it was in, and says why.
            text = (f"{text}\n\n[runner] this credential was {fault}; the turn was adopted "
                    "after a runner restart, so it was not retried on the next credential")
        _conclude_adopted(runner_id, turn_id, turn, state, ok, text, cli_session_id, cwd, slug)
    except Exception as exc:  # noqa: BLE001 — a worker must never take the loop down
        _log(f"adopted turn {turn_id[:8]} worker crashed: {exc}")
    finally:
        _TURN_ENV.relay_turn = ""
        _ADOPTED.discard(turn_id)
        _unstage_connections(turn_id)   # idempotent: whatever exit skipped the one above
        if keep_state:
            _adopted_cleanup(turn_id, state, keep_state=True)
        else:
            _adopted_cleanup(turn_id, state)
        with _TURNS_LOCK:
            _IN_FLIGHT.pop(turn_id, None)
            _STARTED_AT.pop(turn_id, None)
        _clear_stop(turn_id)


def _adopt_acp(turn_id: str, proc: RelayProc, emit, cwd, state) -> tuple[bool, str, str]:
    core = _acp_core()
    if core is None:
        raise RuntimeError("canopy_acp did not import, so the ACP turn cannot be read")
    from canopy_acp.turn import TurnError, adopt_turn  # noqa: PLC0415
    scan = _wire_scan(proc.dir)
    if scan["prompt_id"] is None:
        raise RuntimeError("the adapter was never prompted (no session/prompt in its log)")
    progress = _read_json(proc.dir / "progress.json") or {}
    session_id = scan["session_id"] or state.get("cli_session_id") or ""
    workdir = cwd if cwd is not None else pathlib.Path(WORK_DIR) / turn_id[:8]
    started = float(state.get("started_at") or time.time())
    position = lambda: proc.stdout.last_offset  # noqa: E731

    def attach(on_update):
        return core.AcpAgent.attach(
            proc, cwd=workdir, session_id=session_id, prompt_id=scan["prompt_id"],
            next_id=scan["next_id"], answered=scan["answered"], on_update=on_update,
            ask_human=_ask_human_for_turn(_RUNNER_ID, turn_id, _chat_session_id(state.get("turn") or {})))

    def on_start(agent):
        # The previous daemon had the adapter's `initialize`; its log still does, so this
        # box goes on reporting `midturn` without waiting for a new turn to start.
        if not getattr(agent, "init_result", None):
            agent.init_result = scan["init"]
        _acp_register(turn_id, agent)

    reducer = core.UpdateReducer()
    try:
        res = adopt_turn(
            attach=attach, reducer=reducer, emit=emit,
            session_id=session_id, live_from=scan["prompt_offset"],
            emitted_through=progress.get("emitted_offset"), position=position,
            on_flushed=lambda m: proc.record_progress({"emitted_offset": m}),
            on_start=on_start,
            on_end=lambda agent: _acp_unregister(turn_id),
            cancelled=lambda: stop_requested(turn_id),
            flush_seconds=TRANSCRIPT_FLUSH_SECONDS, clock=time.time, log=_log)
    except TurnError as exc:
        if fault := _transcript_fault(workdir, exc.session_id, started):
            _CREDENTIAL_FAULT[turn_id] = fault
        return False, f"runner error (acp, adopted): {exc.detail}", exc.session_id or session_id
    text = res.text
    if fault := _transcript_fault(workdir, res.session_id, started):
        _CREDENTIAL_FAULT[turn_id] = fault
        return False, text, res.session_id
    return res.ok, text, res.session_id


def _conclude_adopted(runner_id, turn_id, turn, state, ok, text, cli_session_id, cwd, slug) -> None:
    """`_run_turn`'s ending, for an adopted turn (never confined, never a sensitive
    conversation: those are not adopted)."""
    _FINISHING.add(turn_id)
    try:
        if cli_session_id and cwd is not None:
            try:
                _record_session_cwd(cli_session_id, cwd)
            except Exception as exc:  # noqa: BLE001 — never cost the turn its finish
                _log(f"warn: could not record session cwd for {turn_id[:8]}: {exc}")
        if cli_session_id:
            for step, fn in (("record session resume", _record_session_resume),
                             ("ship transcript rows", None)):
                if fn is _record_session_resume and state.get("cli_session_id") == cli_session_id:
                    continue  # recorded when the session started
                try:
                    if fn is None:
                        _ship_transcript_rows(runner_id, turn, cwd, cli_session_id, 0)
                    else:
                        fn(runner_id, turn, cli_session_id)
                except Exception as exc:  # noqa: BLE001
                    _log(f"warn: could not {step} for {turn_id[:8]}: {exc}")
        finish = "done" if ok else "failed"
        if not ok and stop_requested(turn_id):
            finish = "cancelled"
            text = f"stopped on request — {text}" if text else "stopped on request"
        body = {"status": finish, "result_note": _result_note(text, turn)}
        if cli_session_id:
            body["session_key"] = cli_session_id
        fstatus, _ = _post_finish(turn_id, body)
        _update_turn_state(turn_id, reported=True)
        _lifecycle(turn_id, "reported", status=finish, http=fstatus, agent=slug,
                   session=cli_session_id, adopted=True)
        if ok and state.get("off_disk_env") and slug:
            note_off_disk_success(slug)
        if cwd is not None:
            try:
                _release_agent_worktree(cwd)
            except Exception as exc:  # noqa: BLE001
                _log(f"warn: could not release {cwd}: {exc}")
    finally:
        _FINISHING.discard(turn_id)


def _running_turns() -> set[str]:
    """Every turn running on this box: the ones this daemon carries, and any a previous
    daemon left whose relay is alive (between a daemon's start and `adopt_turns`)."""
    ids = set(_in_flight_ids())
    if TURN_STATE_ROOT.is_dir():
        for d in TURN_STATE_ROOT.iterdir():
            if d.name in ids:
                continue
            state = _read_json(d / "turn.json") or {}
            attempt = _state_attempt(d, state)
            if attempt is None or state.get("reported"):
                continue
            if _is_relay((_read_json(attempt / "host.json") or {}).get("host_pid"), attempt):
                ids.add(d.name)
    return ids


def _adoptable_in_flight() -> tuple[int, int]:
    """(turns in flight, how many of them could NOT be adopted by a new daemon)."""
    with _TURNS_LOCK:
        ids = list(_IN_FLIGHT)
    pinned = 0
    for tid in ids:
        if tid in _ADOPTED:
            continue
        state = _read_json(TURN_STATE_ROOT / str(tid) / "turn.json") if _CHAT_ID.match(str(tid)) else None
        if not state or not state.get("adoptable"):
            pinned += 1
    return len(ids), pinned


def _update_check() -> None:
    """The `update` check: the auto-updater's last decision, which it leaves on disk
    because it never calls canopy-web itself (update_runner.sh)."""
    d = _read_json(UPDATE_DECISION_FILE)
    if not isinstance(d, dict) or not d.get("verdict"):
        return
    at = d.get("at") or 0
    when = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(float(at))) if at else "?"
    verdict = str(d["verdict"])
    detail = f"{verdict}: {d.get('detail') or ''}".strip().rstrip(":") + f" · checked {when}"
    # `refused`: canopy-web named a commit that is not on main (update_runner.sh
    # `trusted_commit`) and the box kept its code. Loud, because nothing else is.
    status = "ok" if verdict in ("current", "installed") else (
        "fail" if verdict in ("failed", "refused") else "warn")
    if verdict == "deferred" and time.time() - float(at or 0) < 3 * 3600:
        status = "ok"  # waiting on a pinned turn is the updater working, not a fault
    _set_check("update", status, detail)


def _box_check() -> None:
    """The `box` check: what root's repair pass (`heal_box`) last found on this machine.
    Absent on a box whose root code predates it, or that is not a box of runners."""
    d = _read_json(BOX_HEAL_FILE)
    if not isinstance(d, dict) or not d.get("at"):
        return
    problems = [str(p) for p in d.get("problems") or []]
    age = time.time() - float(d.get("at") or 0)
    if age > 15 * 60:
        _set_check("box", "warn", f"root's repair pass last ran {int(age // 60)} min ago "
                                  "(canopy-egress-sync.timer)")
    elif problems:
        _set_check("box", "fail", "; ".join(problems))
    else:
        fixed = [str(f) for f in d.get("fixed") or []]
        _set_check("box", "ok", "first-boot pieces in place" + (f" (repaired: {'; '.join(fixed)})"
                                                                 if fixed else ""))


def _run_turn(runner_id: str, turn: dict) -> None:
    """Execute one claimed turn to completion. Runs on its own thread."""
    turn_id = turn["id"]
    # What a sensitive-data turn's cleanup needs, filled in as the turn gets that
    # far; the cleanup itself runs in the `finally` below, however the turn ends.
    forget = {"cwd": None, "confined": False, "cli_session_id": "", "resumed": "", "keep": "",
              "attachments": ""}
    _TURN_ENV.session_ids = []
    _TURN_ENV.attachment_dir = None
    _TURN_ENV.mcp_config = None
    _TURN_ENV.connection_mcp = None
    _TURN_ENV.fresh_start = None
    _TURN_ENV.model = _turn_model(turn)
    _TURN_ENV.relay_turn = turn_id if adoptable_turn(turn) else ""
    _TURN_ENV.relay_slug = str(turn.get("agent_slug") or "")
    # A lean page turn (`_lean_page`): never a confined one, which has its own profile.
    _TURN_ENV.lean = False
    _TURN_ENV.live_text = None
    _TURN_ENV.page_brief = ""
    brief = None
    # A plain job: no model, no CLI, no session, no agent checkout. It branches at each of
    # those below and takes `execute_prompt`'s place (`_run_job`).
    job = bool(turn.get("job"))
    # A turn claimed for an agent CLI this box's executor does not drive is never
    # run on another: canopy-web picked that CLI (`apps/harness/clis.py`), and its
    # conversation's history lives there. Refused before anything is built.
    if not job and (refused := _cli_refusal(turn)) is not None:
        _post_finish(turn_id, {"status": "failed", "result_note": refused})
        _log(f"turn {turn_id[:8]} NOT run — {refused}")
        _TURN_ENV.model = None
        return
    # A sensitive conversation's kept session is never swept while a turn runs in it.
    conversation = _kept_conversation(turn)
    _kept_busy(conversation, 1)
    try:
        confined = _confined_profile(turn) is not None
        forget["confined"] = confined
        if job and confined:
            # canopy-web never sends one (a job starts only from a schedule); nor would
            # this box run a caller's turn as one.
            _post_finish(turn_id,
                 {"status": "failed", "result_note": "A caller's turn can't run a job."})
            _log(f"turn {turn_id[:8]} NOT run — a confined turn named a job")
            return
        # Decided FIRST, before any environment is built: a confined (caller's)
        # turn's env is an allowlist (`_confined_env`), so nothing below — the
        # cwd's own git pull included — can hand it a credential.
        _TURN_ENV.confined = _confined_profile(turn) if confined else None
        _TURN_ENV.lean = _lean_page(turn) and not confined and not job and not SENSITIVE_DATA_MODE
        if _TURN_ENV.lean and not (turn.get("_resume_id") or ""):
            # Fetched while the working copy and the CLI get ready; joined just before the prompt.
            brief = _PageBrief(str(turn_id))
        if turn.get("page_site") and not confined and not job and _chat_session_id(turn):
            _TURN_ENV.live_text = _LiveText(str(turn_id))
        if SENSITIVE_DATA_MODE and not confined:
            # A sensitive-data box runs only confined turns (a profile that handles
            # sensitive data is confined for everyone). canopy-web decides that; this is the box refusing to trust it
            # blindly.
            note = ("sensitive_data_unconfined: a sensitive-data runner runs only turns confined "
                    "to a profile that handles sensitive data; this turn's envelope is not confined")
            _post_finish(turn_id, {"status": "failed", "result_note": note})
            _log(f"turn {turn_id[:8]} NOT run — {note}")
            return
        # A turn held on a site's page never holds the agent's own login there
        # (canopy-web `page_site`): those names are kept out of every env this turn
        # builds (`_agent_env`, `write_turn_env`), and CANOPY_PAGE_SITE says why.
        _TURN_ENV.withheld = page_site(turn)[1]
        if confined:
            # No GitHub identity (canopy refuses one for a caller's turn anyway),
            # no chat key, no repo worktrees: only what says who and which turn.
            per_turn = {**_write_envelope(turn), **_lineage_env(turn), **ONE_SHOT_TURN_ENV,
                        **_page_site_env(turn), **_isolation_env(turn), **CONFINED_ARTIFACT_ENV,
                        **(SENSITIVE_DATA_ENV if SENSITIVE_DATA_MODE else {})}
        else:
            # What this turn alone carries: its GitHub identity (first — the cwd's
            # own git pull needs it), its caller envelope and, for a chat, that
            # chat's key.
            try:
                scoped_env = _scoped_token_env(turn)
            except ConfineError as exc:
                _post_finish(turn_id,
                     {"status": "failed", "result_note": f"turn not run: {exc}"})
                _log(f"turn {turn_id[:8]} NOT run — {exc}")
                return
            per_turn = {**_github_turn_env(runner_id, turn), **_write_envelope(turn),
                        **_chat_key_env(turn), **_lineage_env(turn), **scoped_env,
                        **_agent_token_env(runner_id, turn), **ONE_SHOT_TURN_ENV,
                        **_page_site_env(turn), **_isolation_env(turn), **_artifact_env(turn),
                        **(SENSITIVE_DATA_ENV if SENSITIVE_DATA_MODE else {})}
        _clear_canopy_needs_auth()
        _TURN_ENV.extra = dict(per_turn)
        _TURN_ENV.app_job = bool((turn.get("origin_ref") or {}).get("app_job"))
        _TURN_ENV.settings = None
        # The chat a person is watching, whose agent may ask them (run_acp). Not a
        # confined turn's: it is never recorded, so there is no binding to show on.
        _TURN_ENV.chat_session = "" if confined else _chat_session_id(turn)
        slug = _turn_agent_slug(turn)
        off_disk_env = False
        if not job and not confined and slug and secrets_off_disk():
            # This turn's secrets, on tmpfs, for this turn only (spec §4). Removed in
            # the `finally` below however the turn ends, and swept at start. A turn
            # whose env cannot be had is NOT run without one: it fails with the
            # reason and no session, which the server re-queues (a sessionless
            # failure is a non-attempt, bounded by MAX_SESSIONLESS_RETRIES).
            # The clone first: whether the agent has an env to resolve at all is read
            # from its template (an agent this box has never seen is bootstrapped now,
            # cloned with this turn's GitHub identity).
            _ensure_agent_clone(slug, per_turn, stored=_is_stored_agent(slug, turn))
            if _turn_values(slug) is None:
                note = (f"[runner] could not resolve {slug}'s credentials: "
                        f"{_TURN_ENV_ERRORS.get(slug) or 'no answer from the canopy CLI'}")
                until = note_cred_failure(slug)
                _log(f"{slug}: not claiming its turns until "
                     f"{time.strftime('%H:%M:%S', time.gmtime(until))}Z (credentials)")
                _post_finish(turn_id, {"status": "failed", "result_note": note})
                _log(f"turn {turn_id[:8]} NOT run — {note}")
                return
            env_path = write_turn_env(slug, str(turn_id), withheld=_withheld())
            if env_path is None:
                note = (f"[runner] could not write {slug}'s per-turn credentials file: "
                        f"{_TURN_ENV_ERRORS.get(slug) or 'no tmpfs root'}")
                _post_finish(turn_id, {"status": "failed", "result_note": note})
                _log(f"turn {turn_id[:8]} NOT run — {note}")
                return
            per_turn["CANOPY_AGENT_ENV_FILE"] = str(env_path)
            _TURN_ENV.extra["CANOPY_AGENT_ENV_FILE"] = str(env_path)
            off_disk_env = True
        try:
            prep_started = time.time()
            cwd = None if job else _turn_cwd(turn, turn_id, env=_agent_env(slug))
            if not job:
                # After the claim installed the pulled clone, before Claude starts.
                _note_loaded_plugins(turn_id, lean=bool(_TURN_ENV.lean))
            if _TURN_ENV.lean:
                _lifecycle(turn_id, "prepared", lean=True, secs=round(time.time() - prep_started, 2))
        except StoredAgentError as exc:
            # Never run a stored agent from no clone, or from one this box cannot move.
            _post_finish(turn_id, {"status": "failed", "result_note": f"[runner] {exc}"})
            _log(f"turn {turn_id[:8]} NOT run — {exc}")
            return
        forget["cwd"] = cwd
        resume_id = turn.get("_resume_id") or None
        prompt = turn.get("prompt", "")
        if not confined:
            # A caller's confined turn gets no repo checkouts; everyone else may ask.
            _TURN_ENV.extra.update(_repo_worktree_env(turn, turn_id))
            handoff_ref = (turn.get("origin_ref") or {}).get("handoff") or {}
            if handoff_ref.get("id") and cwd is not None:
                # A transfer's work, restored before Claude starts in this directory.
                resumed = _restore_handoff(runner_id, handoff_ref, cwd, _agent_env(slug))
                if resumed:
                    resume_id = resumed
                elif handoff_ref.get("resume"):
                    # Planned to resume, could not: the prompt that does not claim it.
                    prompt = handoff_ref.get("cold_prompt") or prompt
            prompt = _with_attachments(prompt, *_fetch_attachments(runner_id, turn))
        if confined:
            # Never resume, never be resumed: an email thread can hold a staff turn
            # (full) and a partner's (confined) on ONE canopy Session, and resuming
            # would carry the full turn's context into the caller's session. Except
            # inside a SENSITIVE conversation, every turn of which is confined to the
            # same profile for the same people, or a HOST-PAGE CHAT (same profile, same
            # site, resumed only by the caller who left it): it resumes the session
            # this box kept for it (`kept_resume`), and otherwise is told it starts
            # fresh. Either kind also gets its attachments, below.
            resume_id = (kept_resume(turn, cwd) if conversation else "") or None
            forget["resumed"] = resume_id or ""
            if conversation:
                _TURN_ENV.fresh_start = lambda _turn=turn: _note_fresh_start(_turn)
                if not resume_id:
                    _note_fresh_start(turn)
            try:
                prompt = _confined_prompt(turn)
                attachment_paths: list[pathlib.Path] = []
                if conversation and cwd is not None and profiles_supported() < ATTACHMENT_DIRS_GUARD_VERSION:
                    # The installed guard cannot let the turn read them without widening
                    # its profile, so they are not fetched: named as not available.
                    refs = [r for r in (turn.get("origin_ref") or {}).get("attachments") or [] if r.get("id")]
                    prompt = _neutralise_mentions(_with_attachments(
                        prompt, [], [], [f"attachment {n}" for n in range(1, len(refs) + 1)],
                        WITHHELD_BY_THIS_BOX))
                elif conversation and cwd is not None:
                    # A private conversation's files are its people's words, sent for
                    # this turn: fetched into its own directory, readable by it alone,
                    # gone when it ends (`_sensitive_data_forget_turn`).
                    att_dir = _sensitive_attachment_dir(cwd, str(turn_id))
                    forget["attachments"] = str(att_dir)
                    attachment_paths, missing = _fetch_sensitive_attachments(runner_id, turn, att_dir)
                    prompt = _neutralise_mentions(_with_attachments(prompt, attachment_paths, missing))
                    if attachment_paths:
                        _TURN_ENV.attachment_dir = att_dir
                else:
                    # Any other confined session reads only its profile's paths, so
                    # the files are not fetched — but they are NAMED, never silently lost.
                    withheld = [_attachment_name(r.get("filename", "")) for r in
                                (turn.get("origin_ref") or {}).get("attachments") or [] if r.get("id")]
                    prompt = _neutralise_mentions(_with_attachments(prompt, [], [], withheld))
                confine_env, caller_path = _confine(
                    turn, read_dirs=[_sensitive_attachment_dir(cwd, str(turn_id))] if attachment_paths else ())
                _TURN_ENV.extra = {**per_turn, **confine_env}
                _TURN_ENV.settings = _native_settings(
                    turn, cwd if cwd is not None else pathlib.Path(WORK_DIR) / turn_id[:8],
                    caller_path)
                if prompt.startswith("/"):
                    first, sep, rest = prompt.partition("\n")
                    prompt = f"{first} --caller {caller_path}{sep}{rest}"
            except ConfineError as exc:
                _post_finish(turn_id,
                     {"status": "failed", "result_note": f"a caller's turn was not run: {exc}"})
                _log(f"turn {turn_id[:8]} NOT run — cannot confine: {exc}")
                return

        if SENSITIVE_DATA_MODE:
            # Every sensitive-data turn runs under the locked profile, a confined one with its
            # own rules folded in, and with canopy-web's MCP alone. Without any of them, the
            # turn is not run. `_native_settings` is best-effort on an ordinary box
            # (profile_guard is the fail-closed layer there); here a confined turn without
            # its own layer would run under the whole default allow list, so it does not run.
            try:
                if confined and not _TURN_ENV.settings:
                    raise ConfineError("the turn's own permission layer could not be built "
                                       "(see the runner log)")
                # Rewritten with every session the turn opens or resumes (`_claude_cmd`):
                # its reads reach those sessions' tool output and no other's.
                _TURN_ENV.read_settings = functools.partial(
                    _sensitive_data_settings_file, turn, _TURN_ENV.settings,
                    cwd=cwd if cwd is not None else pathlib.Path(WORK_DIR) / turn_id[:8],
                    caller_path=str(CALLER_ROOT / f"{turn_id}.json") if confined else None,
                    attachment_dir=getattr(_TURN_ENV, "attachment_dir", None))
                _TURN_ENV.read_sessions = []
                _TURN_ENV.settings = _TURN_ENV.read_settings(sessions=())
                _TURN_ENV.mcp_config = _sensitive_data_mcp_config(turn)
            except ConfineError as exc:
                _post_finish(turn_id,
                     {"status": "failed", "result_note": f"a sensitive-data turn was not run: {exc}"})
                _log(f"turn {turn_id[:8]} NOT run — {exc}")
                return

        if turn.get("_fork") and not resume_id and not confined and cwd is not None:
            try:
                resume_id = _cut_fork(cwd, turn["_fork"], _turn_agent_slug(turn))
            except ForkError as exc:
                _post_finish(turn_id,
                     {"status": "failed", "result_note": f"Could not fork: {exc}"})
                _log(f"turn {turn_id[:8]} NOT run — could not fork: {exc}")
                return
            _record_session_resume(runner_id, turn, resume_id)

        if resume_id and cwd is not None:
            _adopt_resume_transcript(cwd, resume_id, _turn_agent_slug(turn))

        def emit(events, _tid=turn_id):
            _note_server_calls(_tid, events)
            _api("POST", f"/turns/{_tid}/events", {"events": events})

        # Record the turn's session the moment it exists, so the binding is live
        # while the turn runs and the stream tail follows it (_announce_session).
        # A confined turn is never recorded: see the confined branch above.
        recorded = {"sid": ""}

        def _on_session(sid, _turn=turn, _cwd=cwd):
            if sid != recorded["sid"]:
                _record_session_cwd(sid, _cwd)
                _record_session_resume(runner_id, _turn, sid)
                recorded["sid"] = sid
                if _relay_turn_id() == turn_id:
                    _update_turn_state(turn_id, cli_session_id=sid)

        # A confined chat turn is never a binding, so `/streams` never lists it: it
        # tails its own transcript while it runs (`_TurnTail`), through the same
        # `session-stream` route its turn-end ship takes.
        tail = (_TurnTail(runner_id, _chat_session_id(turn), cwd, resumed=resume_id or "",
                          held=_transcript_held(turn, resume_id))
                if confined and _chat_session_id(turn) and cwd is not None else None)
        # What a sensitive conversation's resumed session already holds from its
        # earlier turns, by canopy-web's own count (`_transcript_held`): the turn-end
        # ship starts after them, and an earlier turn's failed ship is sent again.
        # (Any other resume — a fork among them, whose copied history canopy-web
        # holds under another id — ships it all, and canopy-web keeps each row once.)
        held_before = tail.shipped_through(resume_id) if tail is not None and resume_id else 0
        with _SESSION_HOOKS_LOCK:
            if not confined:
                _SESSION_HOOKS[turn_id] = _on_session
            elif tail is not None:
                _SESSION_HOOKS[turn_id] = tail.follow
        if _relay_turn_id() == turn_id:
            # Everything a new daemon needs to finish this turn if this one goes.
            _update_turn_state(turn_id, phase="running", cwd=str(cwd) if cwd is not None else "",
                               slug=slug or "", off_disk_env=off_disk_env, started_at=time.time(),
                               resume_id=resume_id or "", confined=confined)
        # An agent's ordinary (non-confined) turn only: a confined turn holds no
        # credentials. Staged immediately inside the try whose finally unstages it, so no
        # exit leaves a file behind.
        lease_stop = _start_lease_renewal(runner_id, turn_id)
        try:
            if not confined and not _TURN_ENV.lean and not _is_definition_check(turn):
                # A lean page turn loads no agent plugin to use them, and a draft's tests get
                # no token (`DEFINITION_JOB_PREFIX`): nothing to stage.
                staged = _stage_connections(runner_id, turn_id, slug or "")
                _TURN_ENV.connection_mcp = _connection_mcp(runner_id, turn_id, slug or "", staged)
                if _relay_turn_id() == turn_id:
                    # Provider names only (never a token): what an adopting daemon keeps.
                    _update_turn_state(turn_id, connections=_held_connections(turn_id))
            try:
                if tail is not None:
                    tail.start()
                if job:
                    ok, text = _run_job(runner_id, turn, emit)
                    cli_session_id = ""
                else:
                    if brief is not None:
                        # Into the session's system prompt (`_lean_session_meta`), never the
                        # person's message.
                        _TURN_ENV.page_brief = brief.wait()
                    ok, text, cli_session_id = execute_prompt(
                        prompt, turn_id, emit, cwd=cwd,
                        agent_slug=_turn_agent_slug(turn), resume_session_id=resume_id,
                    )
            except Exception as exc:  # never let one turn kill the runner
                ok, text, cli_session_id = False, f"runner error: {exc}", ""
        finally:
            lease_stop.set()
            _drop_connection_mcp()
            _unstage_connections(turn_id)
            if tail is not None:
                # Before the turn-end ship below, which is the final flush: two
                # posts of one transcript must never race.
                tail.stop()
            with _SESSION_HOOKS_LOCK:
                _SESSION_HOOKS.pop(turn_id, None)
        forget["cli_session_id"] = cli_session_id
        # The session a sensitive conversation's next turn resumes: kept BEFORE the
        # rows ship and the cleanup runs, so neither can lose it.
        if conversation and cli_session_id:
            try:
                forget["keep"] = keep_conversation(turn, cwd, cli_session_id)
            except Exception as exc:  # noqa: BLE001 — the next turn starts fresh, that's all
                _log(f"warn: could not keep {str(turn_id)[:8]}'s session: {exc}")
        _TURN_ENV.extra = {}
        _TURN_ENV.settings = None
        _TURN_ENV.read_settings = None
        _TURN_ENV.mcp_config = None
        _TURN_ENV.confined = None
        _TURN_ENV.withheld = frozenset()
        _TURN_ENV.chat_session = ""
        if cli_session_id and cwd is not None:
            _record_session_cwd(cli_session_id, cwd)
        if cli_session_id:
            # Never let bookkeeping cost us the finish below — an exception here
            # would strand the turn exactly like a dead socket.
            for step, fn in (("record session resume", _record_session_resume),
                             ("ship transcript rows", None)):
                if confined and fn is _record_session_resume:
                    continue  # never a resume target: see the confined branch above
                if fn is _record_session_resume and recorded["sid"] == cli_session_id:
                    continue  # already recorded when the session started
                try:
                    if fn is None:
                        since = held_before if cli_session_id == resume_id else 0
                        if tail is not None:
                            since = max(since, tail.shipped_through(cli_session_id))
                        _ship_transcript_rows(runner_id, turn, cwd, cli_session_id, since)
                    else:
                        fn(runner_id, turn, cli_session_id)
                except Exception as exc:  # noqa: BLE001
                    _log(f"warn: could not {step} for {turn_id[:8]}: {exc}")
        # ALWAYS over REST. A turn is orphaned when the WebSocket dies mid-turn and
        # the finish frame raises; the worker never touches the socket at all, so
        # that failure class is structurally impossible here rather than merely handled.
        if not job and _killed_by_shutdown(ok, turn_id):   # a job may have written: never again
            # Left running: canopy-web queues it again for another box. The guard
            # must live here, in the worker that finishes turns: otherwise a turn is
            # reported failed with "turn ended: cancelled" as its fleet member
            # terminates.
            _log(f"stopping: the box is shutting down — leaving turn {turn_id[:8]} to be queued again")
            _lifecycle(turn_id, "left_for_requeue", reason="the box is shutting down",
                       session=cli_session_id)
            return
        finish = "done" if ok else "failed"
        if not ok and stop_requested(turn_id):
            # Stopped on request — CANCELLED, never FAILED: a failure starts a
            # debugger turn and, sessionless, would be re-queued and run again.
            # A turn that completed anyway stays DONE; the server notes the
            # ignored stop on its own (services.finish_turn).
            finish = "cancelled"
            text = f"stopped on request — {text}" if text else "stopped on request"
        finish_body = {"status": finish, "result_note": _result_note(text, turn)}
        if cli_session_id:
            # The session this turn drove — the key its close-out report and the
            # Turns page's link join on (Turn.session_key, which holds an
            # emdash task name on a laptop and the CLI session id here). Also
            # what tells the server a FAILED turn did reach an agent, so it is
            # never re-run blind as "sessionless" (services.finish_turn).
            finish_body["session_key"] = cli_session_id
        if latency := _lat_take(turn_id):
            finish_body["latency"] = latency
        if loaded := _loaded_plugins_take(turn_id):
            finish_body["loaded_plugins"] = loaded
        _FINISHING.add(turn_id)
        fstatus, _ = _post_finish(turn_id, finish_body)
        if _relay_turn_id() == turn_id:
            _update_turn_state(turn_id, reported=True)
        _lifecycle(turn_id, "reported", status=finish, http=fstatus, agent=slug or "",
                   session=cli_session_id)
        _FINISHING.discard(turn_id)
        if ok and off_disk_env:
            # Proven: this agent works off disk, so its legacy files can go.
            note_off_disk_success(slug)
        if fstatus == 200:
            _log(f"finished turn {turn_id[:8]}: {finish}")
        elif _finish_retryable(fstatus):
            _log(f"turn {turn_id[:8]} not finished yet ({finish} here; canopy-web said "
                 f"{fstatus}) — the finish is kept and re-sent until it lands")
        else:
            _log(f"COULD NOT FINISH turn {turn_id[:8]} ({finish} here; canopy-web said "
                 f"{fstatus}) — it will sit EXECUTING until the lease sweep")
        if confined:
            # AFTER the finish, which writes result_note: a caller's turn hands its
            # `For <Agent>'s owner:` line to the note the owner reads, even when the
            # reply above it ran past the 2000 characters kept.
            try:
                from canopy_transcript.owner_ask import find  # noqa: PLC0415

                line = find(text)
                if line:
                    _api("POST", f"/turns/{turn_id}/events",
                         {"events": [{"kind": "owner_ask", "payload": {"line": line}}]})
            except Exception as exc:  # noqa: BLE001 — the transcript is still the record
                _log(f"warn: could not send turn {turn_id[:8]} its owner line: {exc}")
        if cwd is not None:
            # After the finish, never before it: the transcript rows above are
            # read from ~/.claude/projects, not the worktree, but a release that
            # raised must not cost the turn its finish.
            try:
                _release_agent_worktree(cwd)
            except Exception as exc:  # noqa: BLE001
                _log(f"warn: could not release {cwd}: {exc}")
    except Exception as exc:  # noqa: BLE001 — a worker must never take the loop down
        _log(f"turn {turn_id[:8]} worker crashed: {exc}")
    finally:
        # A sensitive-data turn's leftovers go however it ended: refused, unconfinable,
        # failed, raised or done. AFTER the rows above shipped, on the way that got
        # there: they are how a confined turn's reply reaches the asker, and canopy-web
        # keeps the words sealed for the conversation's own people (`sensitivity.seal`).
        try:
            _sensitive_data_forget_turn(
                str(turn_id), forget["cwd"],
                [*(getattr(_TURN_ENV, "session_ids", None) or []), forget["resumed"],
                 forget["cli_session_id"]],
                forget["confined"], keep=forget["keep"], attachments=forget["attachments"])
        except Exception as exc:  # noqa: BLE001 — the secrets below must still go
            _log(f"warn: sensitive-data cleanup for {str(turn_id)[:8]} failed: {exc}")
        try:
            # A learning run's turn keeps nothing of what it read on this box (canopy-web `harness.isolation`).
            _isolated_forget_turn(turn, forget["cwd"],
                                  [*(getattr(_TURN_ENV, "session_ids", None) or []), forget["resumed"],
                                   forget["cli_session_id"]])
        except Exception as exc:  # noqa: BLE001 — the secrets below must still go
            _log(f"warn: isolated-turn cleanup for {str(turn_id)[:8]} failed: {exc}")
        _TURN_ENV.session_ids = None
        _TURN_ENV.attachment_dir = None
        _TURN_ENV.mcp_config = None
        _TURN_ENV.fresh_start = None
        _TURN_ENV.model = None
        _TURN_ENV.read_settings = None
        _TURN_ENV.read_sessions = None
        _TURN_ENV.lean = False
        _TURN_ENV.page_brief = ""
        live = getattr(_TURN_ENV, "live_text", None)
        if live is not None:
            live.stop()
        _TURN_ENV.live_text = None
        _kept_busy(conversation, -1)
        # The turn's secrets end with it — done, failed, raised, stopped or timed out.
        remove_turn_env(str(turn_id))
        _remove_agent_token(str(turn_id))
        _remove_scoped_token(str(turn_id))
        _FINISHING.discard(turn_id)
        _drop_turn_state(turn_id)
        _TURN_ENV.relay_turn = ""
        with _TURNS_LOCK:
            _IN_FLIGHT.pop(turn_id, None)
            _STARTED_AT.pop(turn_id, None)
        _clear_stop(turn_id)


def _start_turn(runner_id: str, turn: dict) -> bool:
    """Start a claimed turn on its own thread. False if at the concurrency cap."""
    turn_id = turn["id"]
    with _TURNS_LOCK:
        if len(_IN_FLIGHT) >= MAX_CONCURRENT_TURNS:
            return False
        _IN_FLIGHT[turn_id] = None
        _STARTED_AT[turn_id] = time.monotonic()
    adoptable = adoptable_turn(turn)
    if adoptable or turn.get("job"):
        # Before anything is built: a restart during the setup is then reported
        # (`adopt_turns`), never left to the lease sweep. A job writes this too, marked not
        # adoptable: a restart reports it failed, and the updater waits for it to end.
        _update_turn_state(turn_id, turn=_without_secrets(turn), runner_id=_RUNNER_ID,
                           phase="setup", adoptable=adoptable, claimed_at=time.time())
    _lifecycle(turn_id, "claimed", agent=_turn_agent_slug(turn) or "", target=turn.get("target"),
               adoptable=adoptable)
    thread = threading.Thread(
        target=_run_turn, args=(runner_id, turn), daemon=True,
        name=f"turn-{turn_id[:8]}",
    )
    with _TURNS_LOCK:
        _IN_FLIGHT[turn_id] = thread
    thread.start()
    return True


# ── the vault keeper ────────────────────────────────────────────────────────
# A box that holds an agent's vault key passes it on to whoever canopy-web says is
# waiting and this box trusts (`canopy vault zk keep`), so a new vault member or an
# approved machine gets the key without anyone being asked. Background, fail-open;
# `VAULT_KEEP=0` turns it off.
#
# When to run: canopy-web moves this box's keeper version (`keeper_version` in its
# `/sync` answer) in the same transaction as any write that gives it vault work, so
# a pass runs when that differs from the version the last finished pass kept at, and
# otherwise every KEEP_RECONCILE_SECONDS, for anything no write rang. A server whose
# `/sync` says nothing about it (or a box not on `/sync`) keeps the clock:
# every KEEP_INTERVAL_SECONDS. A pass that failed is tried again on that clock too.

KEEP_INTERVAL_SECONDS = 120
#: The keeper's reconcile while `/sync` carries a keeper version.
KEEP_RECONCILE_SECONDS = float(os.environ.get("KEEP_RECONCILE_SECONDS", "900"))
#: The shortest gap between two passes a moved version starts.
KEEP_MIN_GAP_SECONDS = 15
#: at: when the last pass started. kept: the keeper version the last finished pass
#: started at (None: none finished, or the last one failed).
_KEEP_STATE = {"at": 0.0, "thread": None, "last": "", "kept": None}


def _keep_vaults(version: int | None = None) -> None:
    try:
        out = subprocess.run([_canopy_cli(), "vault", "zk", "keep"], capture_output=True, text=True,
                             env={**_child_safe_env(), **_cli_base_env()}, timeout=KEEP_INTERVAL_SECONDS)
    except Exception as exc:  # noqa: BLE001 — a keeper hiccup never touches the loop
        _log(f"vault keeper: could not run ({exc})")
        _KEEP_STATE["kept"] = None
        return
    text = ((out.stdout or "") + (out.stderr or "")).strip()
    # Say it once: the same "waiting" every pass is noise, a grant is news.
    if text and (text != _KEEP_STATE["last"] or "granted:" in text):
        _log("vault keeper: " + text.replace("\n", " | ")[:1500])
    _KEEP_STATE["last"] = text
    _KEEP_STATE["kept"] = version if getattr(out, "returncode", 0) == 0 else None


def sync_keeper_version() -> int | None:
    """The keeper version of the last `/sync` answer; None when there is none to go by
    (no answer yet, a server without `/sync`, or one whose answer does not carry it)."""
    answer = _SYNC["answer"] if _SYNC["supported"] else None
    v = answer.get("keeper_version") if isinstance(answer, dict) else None
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def _keep_due(now: float, version: int | None) -> bool:
    since = now - _KEEP_STATE["at"] if _KEEP_STATE["at"] else float("inf")
    if version is None or _KEEP_STATE["kept"] is None and _KEEP_STATE["at"]:
        return since >= KEEP_INTERVAL_SECONDS
    if version != _KEEP_STATE["kept"]:
        return since >= KEEP_MIN_GAP_SECONDS
    return since >= KEEP_RECONCILE_SECONDS


def maybe_keep_vaults(*, now: float | None = None) -> bool:
    """Start a keeper pass if one is due and none is running. True when started."""
    if os.environ.get("VAULT_KEEP", "1") == "0":
        return False
    now = time.time() if now is None else now
    running = _KEEP_STATE["thread"]
    if running is not None and running.is_alive():
        return False
    version = sync_keeper_version()
    if not _keep_due(now, version):
        return False
    _KEEP_STATE["at"] = now
    t = threading.Thread(target=_keep_vaults, args=(version,), name="vault-keeper", daemon=True)
    _KEEP_STATE["thread"] = t
    t.start()
    return True


# ── the work this box owes, in one read: GET /runners/{id}/sync ─────────────
# canopy-web moves the runner's sync version (`v`) whenever it records work for
# this box, and puts `v` on every heartbeat reply, heartbeat ack and doorbell
# frame. The box reads `/sync` (behind an ETag, so an unchanged version is a 304)
# when `v` differs from the version it last read, when a frame arrives, when its
# socket (re)connects, and every SYNC_RECONCILE_SECONDS in full — the reconcile is
# what finds work whose doorbell and bump were both missed. The answer replaces
# the per-tick drain GETs (session interrupts, menu answers, backfills, handoffs,
# streams, the sign-in poll). A server without `/sync` (404/405) is read the old
# way, drain by drain, for the life of this process.

#: How often the box reads `/sync` whole whatever `v` says.
SYNC_RECONCILE_SECONDS = float(os.environ.get("SYNC_RECONCILE_SECONDS", "300"))
#: The socket heartbeat's cadence while `/sync` is in use (`v` rides its ack).
SYNC_WS_HEARTBEAT_SECONDS = int(os.environ.get("SYNC_WS_HEARTBEAT_SECONDS", "30"))
#: The socket's safety claim while `/sync` is in use; a `wake` frame claims at once.
SYNC_SAFETY_CLAIM_SECONDS = float(os.environ.get("SYNC_SAFETY_CLAIM_SECONDS", "60"))
#: The REST heartbeat's cadence while `/sync` is in use (no socket).
SYNC_REST_HEARTBEAT_SECONDS = float(os.environ.get("SYNC_REST_HEARTBEAT_SECONDS", "15"))

#: supported: None until the first read, then whether canopy-web serves `/sync`.
#: version/answer: the last 200. at: monotonic time of the last read (200 or 304).
#: want: read when next due (ETag). full: read whole (no ETag) when next due.
_SYNC: dict = {"supported": None, "version": None, "answer": None, "at": 0.0,
               "want": True, "full": True}
_SYNC_LOCK = threading.Lock()


def _reset_sync() -> None:
    """Forget everything `/sync` said (a fresh process, and between tests)."""
    with _SYNC_LOCK:
        _SYNC.update(supported=None, version=None, answer=None, at=0.0, want=True, full=True)


def sync_in_use() -> bool:
    """Whether this box reads its work through `/sync` (until a server says it has none)."""
    return _SYNC["supported"] is not False


def sync_streams() -> list | None:
    """The stream list of the last `/sync` answer, or None when there is none to use."""
    answer = _SYNC["answer"] if _SYNC["supported"] else None
    return list(answer.get("streams") or []) if isinstance(answer, dict) else None


def note_version(v) -> None:
    """A `v` off a reply, ack or frame. One that differs from the version last read —
    or no `v` at all (an older reply) — makes `/sync` due."""
    with _SYNC_LOCK:
        try:
            same = v is not None and _SYNC["version"] is not None and int(v) == _SYNC["version"]
        except (TypeError, ValueError):
            same = False
        if not same:
            _SYNC["want"] = True


def sync_refresh() -> None:
    """Read `/sync` whole on the next pass: this box changed something the version
    does not count (it recorded a new session)."""
    with _SYNC_LOCK:
        _SYNC["want"] = _SYNC["full"] = True


def _sync_due(now: float) -> tuple[bool, bool]:
    """(due, whole)."""
    reconcile = _SYNC["version"] is None or now - _SYNC["at"] >= SYNC_RECONCILE_SECONDS
    whole = reconcile or _SYNC["full"]
    return (whole or _SYNC["want"]), whole


def fetch_sync(runner_id: str, *, whole: bool, now: float | None = None) -> dict | None:
    """One `/sync` read. Returns the answer on a 200, None on a 304 or a failure
    (a failure leaves it due, so the next pass asks again)."""
    headers = {}
    if not whole and _SYNC["version"] is not None:
        headers["If-None-Match"] = f'"v{_SYNC["version"]}"'
    status, body = _api("GET", f"/runners/{runner_id}/sync", headers=headers, quiet=True)
    now = time.monotonic() if now is None else now
    with _SYNC_LOCK:
        if status in (404, 405):
            if _SYNC["supported"] is not False:
                _log("canopy-web has no /sync; reading work drain by drain")
            _SYNC["supported"] = False
            return None
        if status == 304:
            _SYNC.update(supported=True, at=now, want=False)
            return None
        if status != 200 or not isinstance(body, dict):
            _log(f"GET /runners/{runner_id}/sync -> {status}; will ask again")
            return None
        try:
            version = int(body.get("version") or 0)
        except (TypeError, ValueError):
            version = 0
        _SYNC.update(supported=True, version=version, answer=body, at=now, want=False, full=False)
    return body


def act_on_sync(runner_id: str, answer: dict) -> None:
    """Carry out what a `/sync` answer lists. Each list is whole, so acting on one
    twice is what the drains did every tick: idempotent on the server's side."""
    for name, act in (
        ("session interrupts", lambda: _carry_out_interrupts(runner_id, answer.get("interrupts") or [])),
        ("menu answers", lambda: _deliver_menu_answers(runner_id, answer.get("answers") or [])),
        ("stops", lambda: honour_stops({"cancel_turn_ids": answer.get("cancel_turn_ids") or []})),
    ):
        try:
            act()
        except Exception as exc:  # noqa: BLE001 — one list never costs the others
            _log(f"sync {name} failed: {exc}")
    if not SENSITIVE_DATA_MODE:
        ct = _transcript_core()
        if ct is not None and answer.get("backfills"):
            try:
                _ship_backfills(runner_id, ct, answer.get("backfills") or [])
            except Exception as exc:  # noqa: BLE001
                _log(f"sync backfills failed: {exc}")
        hc = _handoff_core() if answer.get("handoffs") else None
        if hc is not None:
            try:
                _act_on_handoffs(runner_id, hc, answer.get("handoffs") or [])
            except Exception as exc:  # noqa: BLE001
                _log(f"sync handoffs failed: {exc}")


def maybe_sync(runner_id: str, *, now: float | None = None) -> bool:
    """Read `/sync` and act on it when it is due. Returns whether it was read (a
    304 counts). False on a server without it: the caller drains the old way."""
    if _SYNC["supported"] is False:
        return False
    now = time.monotonic() if now is None else now
    due, whole = _sync_due(now)
    if not due:
        return False
    answer = fetch_sync(runner_id, whole=whole, now=now)
    if answer is not None:
        act_on_sync(runner_id, answer)
    return _SYNC["supported"] is not False


#: A `mint` frame: `/mint/claim` has work for this box.
_MINT_RUNG = threading.Event()


def mint_wanted() -> bool:
    """Whether to read `/mint/claim` now: always on a server without `/sync`;
    otherwise when the last answer says a sign-in is due, a `mint` frame rang, or a
    sign-in is in flight on this box (it steps on that read until it ends)."""
    if not sync_in_use():
        return True
    answer = _SYNC["answer"] if isinstance(_SYNC["answer"], dict) else {}
    rung = _MINT_RUNG.is_set()
    _MINT_RUNG.clear()
    return bool(rung or answer.get("mint_due") or _MINT_SESSION is not None or _MINT_ID)


def _maybe_drain_mint(runner_id: str) -> None:
    if mint_wanted():
        _drain_mint(runner_id)


def run_over_rest(runner_id: str) -> None:
    _log(f"polling {BASE_URL} every {POLL_SECONDS}s (REST fallback), "
         f"as many turns as memory holds (at most {MAX_CONCURRENT_TURNS})")
    while not _stop:
        # Every in-flight turn rides the heartbeat so the server renews all of
        # their leases — with concurrency, reporting only the newest would let
        # the others expire mid-run.
        _, beat = _api("POST", f"/runners/{runner_id}/heartbeat", _heartbeat_body(_in_flight_ids()))
        _observe_beat(beat)
        honour_stops(beat)
        maybe_retry_pending_finishes()
        maybe_self_refresh(bool((beat or {}).get("refresh_pending")))
        # The work this box owes: one `/sync` read when `v` moved (or the reconcile
        # is due), else the drains, on a server without it.
        maybe_sync(runner_id)
        if not sync_in_use():
            _drain_session_interrupts(runner_id)
        maybe_sweep_disk()
        maybe_keep_vaults()
        maybe_sweep_kept(runner_id)
        # Attached viewers are served on this path too — a runner that fell back
        # to REST must not also silently stop being watchable.
        _sync_session_views(runner_id)
        # Likewise a sign-in: a box on the REST fallback is EXACTLY the box most
        # likely to need one, and leaving this on the WS path only would strand
        # the operator on the runners that fail most.
        _maybe_drain_mint(runner_id)
        _maybe_reread_credentials()
        _credential_tick()
        _job_cap_tick()
        _drain_inbox(runner_id)
        wait = SYNC_REST_HEARTBEAT_SECONDS if sync_in_use() else POLL_SECONDS
        claiming, reason, _ = claim_gate()
        if not claiming:
            if not _claim_rider(runner_id, reason):
                time.sleep(wait)
            continue
        paused = backed_off_slugs()
        status, turn = _api("POST", f"/runners/{runner_id}/claim"
                            + (f"?paused={','.join(paused)}" if paused else ""))
        if status != 200 or not turn:
            time.sleep(wait)
            continue
        turn_id = turn["id"]
        _log(f"claimed turn {turn_id[:8]} target={turn.get('target')} (REST) "
             f"{_provenance_brief(turn)}")
        if _take_rider(turn):
            continue
        resume_id = _session_resume_plan(runner_id, turn)
        turn["_resume_id"] = resume_id or ""
        _api("POST", f"/turns/{turn_id}/start",
             {"session_id": resume_id or f"cloud-{turn_id[:8]}"})
        if not _start_turn(runner_id, turn):
            # At the cap between the check and the start — rare, and the server
            # re-offers the turn on the next claim, so nothing is lost.
            _log(f"turn {turn_id[:8]}: at concurrency cap, will re-claim")
        # No sleep on a successful claim: drain the queue as fast as the gate allows.


# ── WebSocket control channel (RC2) ─────────────────────────────────────────
class _WsChores:
    """The WS loop's periodic work, on a thread of its own: the poll tick's chores every
    POLL_SECONDS (interrupts, session views with backfills, mints, credentials, the job
    cap, the inbox) and the live stream sync on its own clock (`_stream_interval`), rung
    early by a `stream` frame. All of it is REST and disk, never the socket, so the socket's
    thread is left to heartbeat and claim the moment a wake arrives."""

    def __init__(self, runner_id: str, clock=time.monotonic):
        self.runner_id = runner_id
        self._clock = clock
        self._stopped = threading.Event()
        self._stream_now = threading.Event()
        # Ends the loop's wait early: a stream frame, or a `v` that made `/sync` due.
        self._wake = threading.Event()
        self._thread = threading.Thread(target=self._loop, daemon=True, name="ws-chores")

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stopped.set()
        self._stream_now.set()
        self._wake.set()

    def ring_stream(self) -> None:
        self._stream_now.set()
        self._wake.set()

    def ring_sync(self) -> None:
        """Look at `/sync` now (it reads only when due: a `v` it has not read)."""
        self._wake.set()

    @contextlib.contextmanager
    def _chore(self, name: str):
        """One chore: an error is logged and never stops the others; a slow one is named."""
        started = self._clock()
        try:
            yield
        except Exception as exc:  # noqa: BLE001
            _log(f"chore {name} error: {exc}")
        took = self._clock() - started
        if took > 5:
            _log(f"slow chore: {name} took {took:.1f}s")

    def _poll_tick(self) -> None:
        rid = self.runner_id
        if not sync_in_use():
            with self._chore("session interrupts"):
                _drain_session_interrupts(rid)
        with self._chore("session views"):
            _sync_session_views(rid)          # incl. backfills without `/sync`
        with self._chore("mints"):
            _maybe_drain_mint(rid)
        with self._chore("credentials"):
            _maybe_reread_credentials()
            _credential_tick()
            _refresh_credentials_if_idle()
        with self._chore("job cap"):
            _job_cap_tick()
        with self._chore("inbox"):
            _drain_inbox(rid)

    def _loop(self) -> None:
        last_poll = self._clock()
        last_stream = 0.0
        while not self._stopped.is_set() and not _stop:
            now = self._clock()
            # `/sync` first: what it lists (streams, backfills, stops) is what the
            # chores below act on. A no-op unless `v` moved or the reconcile is due.
            with self._chore("sync"):
                maybe_sync(self.runner_id, now=now)
            if _MINT_RUNG.is_set():
                with self._chore("mints"):
                    _maybe_drain_mint(self.runner_id)
            if now - last_poll >= POLL_SECONDS:
                self._poll_tick()
                last_poll = last_stream = self._clock()
                continue
            rung = self._stream_now.is_set()
            if rung or now - last_stream >= _stream_interval(now):
                self._stream_now.clear()
                try:
                    # A `stream` frame syncs everything at once, backfills included, as it
                    # did on the socket's thread; the clock syncs the live tail only.
                    _sync_session_views(self.runner_id, with_backfills=rung)
                except Exception as exc:  # noqa: BLE001
                    _log(f"session view sync error: {exc}")
                last_stream = self._clock()
                continue
            self._wake.wait(0.5)
            self._wake.clear()


def _ws_url(runner_id: str) -> str:
    base = BASE_URL.replace("https://", "wss://", 1).replace("http://", "ws://", 1)
    return f"{base.replace('/api', '')}/ws/runner/{runner_id}/"


def _ws_request(ws, frame: dict, want_type: str, timeout: float = 120.0):
    """Send an action frame and read until the matching ack/result, skipping
    unrelated frames (a wake that arrives mid-request is not what we're waiting
    on right now). Returns the matched frame, or None on close/timeout."""
    import websocket  # local: only the WS path needs the dep

    # ws.settimeout() also governs sends, not just recv. A large event frame (e.g.
    # drill doctor output) can take longer to write than the short WS_POLL_TIMEOUT
    # allows; if the socket times out mid-write, OpenSSL has already handed part of
    # the frame to the kernel and a subsequent SSL_write MUST resend the exact same
    # buffer or it raises ssl.SSLError BAD_LENGTH — killing the process. Give sends
    # a generous timeout, then restore the short poll timeout for the recv loop.
    ws.settimeout(60)
    try:
        ws.send(json.dumps(frame))
    finally:
        ws.settimeout(WS_POLL_TIMEOUT)
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            raw = ws.recv()
        except websocket.WebSocketTimeoutException:
            continue  # socket idle; keep waiting for our ack
        if not raw:
            return None
        msg = json.loads(raw)
        if msg.get("type") == want_type:
            return msg
        # A doorbell passed over while waiting still says `/sync` has work.
        note_version(msg.get("v"))
    return None


def _claim_and_run_once(ws, runner_id: str) -> bool:
    """Claim at most one turn and DISPATCH it. Returns True if a turn was started.

    Dispatches rather than runs: the worker thread executes the turn while this
    loop goes back to claiming, so a burst of queued turns (a drill wave enqueues
    one per agent at once) runs concurrently instead of single-file.

    The worker emits and finishes over REST, never over `ws` — a shared socket
    is not safe across threads, the same constraint `_start_lease_renewal`
    observes.
    """
    claiming, reason, _ = claim_gate()
    if not claiming:
        # The poll tick retries; the queued turn waits, nothing is lost. The
        # heartbeat's `claim` check says which limit held it. A message for a turn
        # already running here does not wait.
        return _claim_rider(runner_id, reason)
    paused = backed_off_slugs()
    res = _ws_request(ws, {"action": "claim", **({"paused": paused} if paused else {})}, "claim.result")
    turn = res.get("turn") if res else None
    if not turn:
        return False
    tid = turn["id"]
    _log(f"claimed turn {tid[:8]} target={turn.get('target')} (WS) {_provenance_brief(turn)}")
    if _take_rider(turn):
        return True
    resume_id = _session_resume_plan(runner_id, turn)
    turn["_resume_id"] = resume_id or ""
    _ws_request(ws, {"action": "start", "turn_id": tid,
                     "session_id": resume_id or f"cloud-{tid[:8]}"}, "start.ack")
    return _start_turn(runner_id, turn)


def _drain(ws, runner_id: str, max_turns: int = 20) -> int:
    """Claim and run queued turns until there are none left. Returns how many ran.

    `_claim_and_run_once` takes at most ONE turn per call, which was the whole problem:
    a drill wave enqueues one turn per agent at once, so five queued turns needed
    five separate triggers. With claims driven only by connects and wakes, the
    tail of a burst simply aged out — the last agent in every wave died as LOST
    with "lease expired mid-drill".

    `max_turns` is a runaway guard, not a throttle: it caps one drain pass so a
    server that always returns a turn cannot spin here forever without ever
    heartbeating. Whatever is left is picked up by the next poll tick.

    Since turns now DISPATCH rather than run inline, this counts turns started,
    and `claim_gate` is the real throttle — the loop stops claiming once the box
    has no room for another and resumes when it does.
    """
    ran = 0
    while ran < max_turns and not _stop:
        before = ran
        try:
            if _claim_and_run_once(ws, runner_id):
                ran += 1
        except Exception as exc:
            _log(f"drain error: {exc}")
            break
        if ran == before:
            break  # nothing claimed — queue is empty for us
    return ran


def run_over_ws(runner_id: str) -> bool:
    """Persistent control channel: heartbeat, claim-on-wake, run + stream over the
    socket. Returns False if the WS lib/endpoint is unavailable (caller falls back
    to REST); loops until _stop otherwise, reconnecting on drops."""
    try:
        import websocket
    except ImportError:
        _log("websocket-client not installed; using REST")
        return False
    url = _ws_url(runner_id)
    connected_ever = False
    while not _stop:
        try:
            ws = websocket.create_connection(
                url, header=[f"Authorization: Bearer {_bearer()}"], timeout=HEARTBEAT_SECONDS,
            )
        except Exception as exc:
            if not connected_ever:
                _log(f"ws connect failed ({exc}); falling back to REST")
                return False
            _log(f"ws reconnect failed ({exc}); retry in {POLL_SECONDS}s")
            time.sleep(POLL_SECONDS)
            continue
        connected_ever = True
        _log(f"ws connected: {url}")
        # Poll on a short timeout so recv() hands control back regularly; the
        # heartbeat is driven on a wall clock below, NOT gated on recv timing out
        # (see WS_POLL_TIMEOUT — server pings would otherwise starve the heartbeat).
        ws.settimeout(WS_POLL_TIMEOUT)

        def _beat():
            # Report in-flight turns, not []: each worker also has its own lease
            # renewer, but a heartbeat that claims nothing is running while four
            # turns are executing is a lie the server acts on.
            # Provenance rides THIS frame too, not just the REST ones: the WS beat
            # is the cloud runner's primary heartbeat, and the server assigns those
            # fields unconditionally — so a frame that omitted them would erase
            # what the REST paths reported, every 20 seconds.
            ack = _ws_request(ws, {"action": "heartbeat", **_heartbeat_body(_in_flight_ids())},
                              "heartbeat.ack", timeout=15)
            _observe_beat(ack)
            honour_stops(ack)
            maybe_retry_pending_finishes()
            # This thread is the one that claims, so "idle" holds until the
            # restart; see maybe_self_refresh.
            maybe_self_refresh(bool((ack or {}).get("refresh_pending")))
            maybe_sweep_disk()
            maybe_keep_vaults()
            maybe_sweep_kept(runner_id)

        chores = _WsChores(runner_id)
        # A (re)connect reads `/sync` whole: frames sent while the socket was down
        # went nowhere.
        sync_refresh()
        try:
            _beat()  # register ONLINE immediately (claim_next_turn gates on a fresh heartbeat)
            last_beat = time.monotonic()
            _drain(ws, runner_id)  # anything already queued gets no wake
            last_poll = time.monotonic()
            chores.start()
            while not _stop:
                try:
                    raw = ws.recv()
                except websocket.WebSocketTimeoutException:
                    raw = None
                if raw:
                    msg = json.loads(raw)
                    mtype = msg.get("type")
                    if mtype != "heartbeat.ack":
                        # Every doorbell carries `v`: one this box has not read (or
                        # none, from an older server) makes `/sync` due.
                        note_version(msg.get("v"))
                        chores.ring_sync()
                    if mtype == "wake":
                        _drain(ws, runner_id)
                    elif mtype == "cancel":
                        # A person stopped a turn. Only signals the executor;
                        # the turn's worker finishes it CANCELLED.
                        request_stop(str(msg.get("turn_id") or ""), "cancel frame")
                    elif mtype == "session_interrupt":
                        # A stop aimed at a session: the turn driving it, if any.
                        # Then the server's record of it, which the stop retires.
                        stop_session(str(msg.get("session_key") or ""), "session interrupt")
                        if not sync_in_use():
                            _drain_session_interrupts(runner_id)
                    elif mtype == "menu_answer":
                        # A person answered an ask. The bell only: the answer is
                        # read from `/sync` (or /menu-answers), which a waiting ask
                        # also polls.
                        if not sync_in_use():
                            _ring_menu_answers(runner_id)
                    elif mtype == "mint":
                        # A sign-in this box owes work on: read /mint/claim now.
                        _MINT_RUNG.set()
                    elif mtype == "check_inbox":
                        # Mark it due; the POLL thread does the read. Same split
                        # the laptop uses, for the same reason: a `gog` subprocess
                        # on the wake-listener would block the socket that keeps
                        # this runner alive.
                        core = _inbox_core()
                        if core is not None:
                            core[1].ring(str(msg.get("mailbox") or ""))
                            _log(f"doorbell: {msg.get('mailbox')} marked due")
                    elif mtype == "stream":
                        # Latency optimization only — /streams is polled by the chores
                        # thread regardless, so a dropped frame costs one tick, never
                        # a permanently unattached viewer.
                        chores.ring_stream()
                    elif mtype == "update_available":
                        _nudge_updater(str(msg.get("expected_sha") or ""))
                    elif mtype == "credentials_changed":
                        _note_credentials_changed(str(msg.get("agent") or ""))
                    elif mtype == "model_call":
                        # A host site's plain model call, if this box has room for it.
                        _site_call_in_background(runner_id, str(msg.get("call_id") or ""))
                    elif mtype == "prepare":
                        # A conversation on a site's page was opened: make its working copy
                        # now, on a thread of its own (git must never block this socket).
                        _prepare_in_background(str(msg.get("agent") or ""),
                                               str(msg.get("session_id") or ""))
                elif raw == "":
                    break  # server closed the socket
                beat_every = SYNC_WS_HEARTBEAT_SECONDS if sync_in_use() else HEARTBEAT_SECONDS
                if time.monotonic() - last_beat >= beat_every:
                    _beat()
                    chores.ring_sync()  # its ack's `v` may have moved
                    last_beat = time.monotonic()
                # Safety net: claim on a wall clock too, never on wakes alone.
                # Wake delivery is the ONLY other trigger, so a wake that is never
                # sent (or is sent while this loop is blocked for minutes inside a
                # turn) used to strand a queued turn indefinitely — on a healthy
                # socket the runner sat idle while turns aged out to LOST. It was
                # masked for months because the WS kept erroring and every
                # reconnect drained one turn; a stable connection exposed it.
                # The REST path (run_over_rest) has always polled — this brings
                # the WS path to parity.
                # Everything else this loop used to do on the poll tick (transcript
                # streams, backfills, the usage report, mints, credentials, the inbox)
                # runs on the chores thread (`_WsChores`): any of it can take seconds,
                # and while it ran here a wake waited in the socket — a page turn sat
                # queued ~10s before this box even asked for it.
                claim_every = SYNC_SAFETY_CLAIM_SECONDS if sync_in_use() else POLL_SECONDS
                if time.monotonic() - last_poll >= claim_every:
                    _drain(ws, runner_id)
                    last_poll = time.monotonic()
        except Exception as exc:
            _log(f"ws loop error: {exc}")
        finally:
            chores.stop()
            try:
                ws.close()
            except Exception:
                pass
        if not _stop:
            time.sleep(2)  # brief backoff before reconnect
    return True


def main() -> None:
    if not BASE_URL:
        # A paired box signs in with its device key, and a new one pairs by its
        # instance role (pair_by_role): neither needs CANOPY_TOKEN.
        _log("FATAL: CANOPY_BASE_URL is required")
        sys.exit(1)
    _npm_offline_when_locked()
    runner_id = pair_or_load()
    global _RUNNER_ID
    _RUNNER_ID = runner_id
    # Whatever a script cut short left is nobody's now.
    try:
        SETUP_HOLD_FILE.unlink(missing_ok=True)
    except OSError as exc:
        _log(f"could not clear {SETUP_HOLD_FILE} (it expires on its own): {exc}")
    beside = may_bootstrap_beside_claims()
    _hold_claims("start", "restarting" if beside else "setting up for the first time")
    # Turns a previous daemon left running, FIRST: their leases are renewing again
    # before anything slow (the bootstrap) runs, and every sweep below skips them.
    # The clone's packages go on sys.path for them (canopy_acp, canopy_transcript).
    if (pathlib.Path(RUNNER_SRC_DIR) / ".git").is_dir():
        _expose_repo_packages(pathlib.Path(RUNNER_SRC_DIR))
    _report_errors(runner_id)
    try:
        _job_restart_sweep()
    except Exception as exc:  # noqa: BLE001 — a job's next start clears the same again
        _log(f"jobs: could not clear what the last daemon left: {exc}")
    try:
        adopt_turns(runner_id)
    except Exception as exc:  # noqa: BLE001 — never cost the start; the lease sweep still notes them
        _log(f"adopt: could not take over the previous daemon's turns: {exc}")
    # Any per-turn env a previous process left is nobody's, but an adopted turn's.
    sweep_turn_envs()
    _clear_stale_connection_tokens()
    # Nor, on a sensitive-data box, anything a turn the last process ran left, but a
    # sensitive conversation's session that is neither idle past its deadline nor closed.
    try:
        sweep_kept_conversations(runner_id)
    except Exception as exc:  # noqa: BLE001 — the leftover sweep below still runs
        _log(f"sensitive-data mode: kept-conversation sweep failed at start ({exc})")
    _KEPT_STATE["at"] = time.time()
    sensitive_data_sweep_leftovers()
    if RUNNER_INSTANCE:
        # This runner's key was registered by canopy-pair; it has no instance role to enroll.
        enrollment = threading.Thread(target=lambda: None, daemon=True)
        enrollment.start()
    else:
        # Canopy Vault: register this box's instance role as its device key
        # (background, fail-open; logs the approve URL while pending).
        enrollment = start_aws_device_key_enrollment(runner_id)
    _retire_shared_github_credentials()
    # (The clone's packages went on sys.path above, before the adoption — and so
    # before the startup credential probes: a probe that reads like a cap parses its
    # reset with canopy_transcript. The clone is synced later, in bootstrap; a stale
    # one is fine for a path.)
    if not fetch_and_stage_credential(runner_id, probe=not beside):
        return  # stopped before a credential was provisioned
    # Registering the key can change what canopy-web will accept from this box (a
    # new key waits on a person): settle that BEFORE the bootstrap checks the token,
    # not halfway through it.
    if beside:
        start_bootstrap_beside_claims(enrollment)
    else:
        enrollment.join(timeout=60)
        bootstrap_agent_fleet()
        _claude_cli_check()
    _release_claims("start")
    # Prefer the WS control channel; fall back to REST polling if it can't be used.
    start_machine_watch(runner_id)
    if not run_over_ws(runner_id):
        run_over_rest(runner_id)


def _system_shutting_down(run=subprocess.run) -> bool:
    """True while the box itself is powering off or rebooting (systemd says
    `stopping`), as against this unit being restarted (an update, a self-refresh)."""
    try:
        out = run(["systemctl", "is-system-running"], capture_output=True, text=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        return False
    return (out.stdout or "").strip() == "stopping"


#: How long a stopping runner waits for its turns to finish before it lets them go
#: (systemd's TimeoutStopSec is 90s by default; the wipe below must run inside it).
STOP_DRAIN_SECONDS = float(os.environ.get("STOP_DRAIN_SECONDS", "60"))


def _handle_stop(*_a):
    """SIGTERM/SIGINT: flags only. A signal handler runs on the main thread between
    any two bytecodes — inside a `with _KEPT_LOCK:` among them — so it takes no lock
    and writes nothing; `_finish_stop` does the work once the loops have returned."""
    global _stop, _SHUTTING_DOWN
    _stop = True
    if SENSITIVE_DATA_MODE and _system_shutting_down():
        # The box is powering off: from now on no turn keeps a session
        # (`keep_conversation`), and what is kept goes once the turns drain.
        _SHUTTING_DOWN = True


def _finish_stop(*, drain_seconds: float | None = None) -> None:
    """After the claim loops return on a stop: let the turns still running finish
    (up to STOP_DRAIN_SECONDS), then, when the box is shutting down, forget every
    kept conversation. A box that is stopped or terminated never sweeps again; a
    restart (an update) keeps them, and the next start sweeps them as usual. A
    turn still running past the drain keeps nothing (`keep_conversation`), and
    what it leaves is swept at the next start, if there is one."""
    stop_bootstrap()
    if _HANDOFF:
        # An update: the turns keep running under their relays, and the next daemon
        # adopts them. Only a finish already being posted is waited for.
        ids = _in_flight_ids()
        _, pinned = _adoptable_in_flight()
        _log(f"handoff: leaving {len(ids)} turn(s) to the next daemon "
             f"[{', '.join(i[:8] for i in ids)}]" + (f"; {pinned} cannot be adopted" if pinned else ""))
        for tid in ids:
            _lifecycle(tid, "handed_off", post=False)
        deadline = time.monotonic() + HANDOFF_FINISH_WAIT_SECONDS
        while _FINISHING and time.monotonic() < deadline:
            time.sleep(0.2)
        return
    _log("stopping: waiting for the turns in flight" if _in_flight_ids() else "stopping")
    deadline = time.monotonic() + (STOP_DRAIN_SECONDS if drain_seconds is None else drain_seconds)
    with _TURNS_LOCK:
        threads = [t for t in _IN_FLIGHT.values() if t is not None]
    for thread in threads:
        thread.join(timeout=max(deadline - time.monotonic(), 0.0))
    if _SHUTTING_DOWN:
        try:
            forget_all_kept_conversations("the box is shutting down")
        except Exception as exc:  # noqa: BLE001 — the stop must still happen
            _log(f"sensitive-data mode: could not forget kept conversations at shutdown ({exc})")


def _runners_cli(argv: list[str]) -> int:
    """Root's box-wide steps for a machine of several runners (systemd runs them; see runner.cfn.yaml):
    `--install-runners` (the systemd units, once — cloud-init, or an operator moving a
    live box), `--setup-runners` (users, env files, secrets, the IMDS and job rules; every
    start) and `--pair-runners` (canopy-pair: every runner in one pair-by-role call)."""
    if os.geteuid() != 0:
        print("--install-runners / --setup-runners / --pair-runners run as root", file=sys.stderr)
        return 2
    if argv[0] == "--install-runners":
        services = install_runners()
        _log(f"install-runners: {', '.join(services) or 'no runners'} enabled")
        return 0
    if argv[0] == "--setup-runners":
        box = read_env_file(BOX_ENV_FILE)
        runners = setup_runners(box, role_name=_role_name())
        imds_rules()
        applied = apply_egress(box, runners, boot=True)
        if setup_jobs(box, locked=any(applied.values())):
            install_job_broker()
        else:
            subprocess.run(["systemctl", "disable", "--now", "canopy-job-broker.service"], capture_output=True)
        changed = [_install_unit_file(n, run=subprocess.run)
                   for n in ("canopy-egress-sync.service", "canopy-egress-sync.timer")]
        if any(changed):
            subprocess.run(["systemctl", "daemon-reload"], capture_output=True)
        subprocess.run(["systemctl", "enable", "--now", "--no-block", "canopy-egress-sync.timer"],
                       capture_output=True)
        _log("setup-runners: egress " + ", ".join(f"{u} {'locked' if on else 'open'}"
                                                for u, on in sorted(applied.items())))
        _log("setup-runners: " + ", ".join(f"{u['id']} ({u['user']}, {u['name']})" for u in runners))
        install_aws_broker()
        # Box-wide pieces on when box.env or canopy-web (for any runner) says so: what
        # apply_egress just applied (its state's `features`).
        wide = dict(box)
        for feat in (_read_json(EGRESS_STATE_FILE).get("features") or {}).values():
            for flag in BOX_FEATURE_FLAGS.values():
                if str((feat or {}).get(flag) or "").strip():
                    wide[flag] = "1"
        install_shared_env(wide)
        install_turn_broker(wide)
        enable_sysstat()
        # A runner added to Runners later: start it, and pair it.
        for u in runners:
            subprocess.run(["systemctl", "enable", "--now", "--no-block",
                            f"canopy-runner@{u['id']}.service"], capture_output=True)
        if any(not _runner_state(u).get("runner_id") for u in runners):
            subprocess.run(["systemctl", "restart", "--no-block", "canopy-pair.service"], capture_output=True)
        return 0
    return pair_runners_main()


if __name__ == "__main__":
    if sys.argv[1:2] == ["repo-worktree"]:
        sys.exit(_repo_worktree_cli(sys.argv[2:]))
    if sys.argv[1:2] == ["--egress-proxy"]:
        sys.exit(egress_proxy_main())
    if sys.argv[1:2] == ["--egress-sync"]:
        if os.geteuid() != 0:
            print("--egress-sync runs as root", file=sys.stderr)
            sys.exit(2)
        sys.exit(egress_sync_main())
    if sys.argv[1:2] == ["--fleet-ready"]:
        if os.geteuid() != 0:
            print("--fleet-ready runs as root", file=sys.stderr)
            sys.exit(2)
        sys.exit(fleet_ready_main())
    if sys.argv[1:2] in (["--install-runners"], ["--setup-runners"], ["--pair-runners"]):
        sys.exit(_runners_cli(sys.argv[1:]))
    if sys.argv[1:2] == ["--turn-host"]:
        sys.exit(turn_host_main(sys.argv[2]))
    if sys.argv[1:2] == ["--sweep-home"]:
        sys.exit(sweep_home_main())
    if sys.argv[1:2] != ["--daemon"] and os.environ.get("RUNNER_SUPERVISOR", "1") != "0":
        # The unit's main process (see "turns that outlive the daemon").
        sys.exit(supervise_main())
    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)
    signal.signal(signal.SIGUSR1, _handle_handoff)
    try:
        main()
    finally:
        if _stop:
            _finish_stop()
    if _EXIT_FOR_REFRESH:
        sys.exit(REFRESH_EXIT_CODE)

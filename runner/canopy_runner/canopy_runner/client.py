"""Control-plane HTTP client. stdlib urllib; every call is short and synchronous."""
from __future__ import annotations

import functools
import http.client
import json
import logging
import pathlib
import socket
import time
import urllib.error
import urllib.request

TIMEOUT = 10

# A transient fault gets a few short attempts before it's allowed to fail a turn.
# Sized against what it guards, not tuned for its own sake: these calls run AFTER
# an emdash session has already launched, so the whole point is to outlive a blip
# (the labs network routinely produces `[Errno 54] Connection reset by peer` and
# SSL-handshake timeouts). Three attempts at 0.5s/1.0s adds at most ~1.5s to a
# failing call — cheap next to burning the turn, and bounded so a struggling
# server is never hammered.
RETRY_ATTEMPTS = 3
RETRY_BACKOFF = 0.5

logger = logging.getLogger("canopy_runner.client")



def _emdash_plan(payload: dict | None) -> dict:
    """A session plan in this runner's terms. The server calls the session's key
    `session_key` (it is engine-agnostic — a cloud runner's is a Claude session
    id); on a laptop it is always an emdash task, which is what the rest of this
    package calls it, so the wire name is translated here, at the boundary.
    Falls back to the pre-rename `emdash_task_id` a server mid-deploy may send."""
    plan = dict(payload or {})
    plan["emdash_task_id"] = plan.get("session_key") or plan.get("emdash_task_id") or ""
    return plan

class ClientError(Exception):
    """A control-plane call failed.

    ``transient`` marks the faults worth re-sending — a 5xx, or a network fault
    (DNS, reset, handshake timeout) — as opposed to a 4xx, which will fail
    identically however many times it is sent.
    """

    def __init__(self, message: str, *, transient: bool = False, status: int | None = None,
                 body: bytes = b""):
        super().__init__(message)
        self.transient = transient
        # The HTTP status when canopy answered; None for a network fault.
        self.status = status
        # The start of the error response, for a caller that shows canopy's own reason.
        self.body = body


#: How long `Client.runner_mailboxes` reuses its last answer.
MAILBOXES_TTL_SECONDS = 600.0
#: Turns whose claim a `Client` remembers: many more than a box runs at once.
CLAIMS_KEPT = 200


class Client:
    # Where a finish canopy-web could not take waits (finish_outbox.py); None = it raises.
    finish_box = None
    # {turn: the claim this box took it by}, which its finish names; the latest CLAIMS_KEPT.
    _claims: dict[str, str] = {}

    def __init__(self, base_url: str, token):
        """`token`: the owner's PAT, or a `runner_token.RunnerCredential` — this
        runner signing in with its device key, the PAT only as its fallback."""
        self.base_url = base_url.rstrip("/")
        self._token = token
        # (fetched_at monotonic, rows) of the last `runner_mailboxes` answer.
        self._mailboxes: tuple[float, list[dict]] | None = None
        # This box's id, once the loop knows it: `runner_mailboxes` names it.
        self.runner_id = ""
        # The `/sync` answer the drains read while canopy-web serves it
        # (runner_sync.py); None (or inactive) = each drain asks its own route.
        self.sync_box = None
        # The (project, emdash task) set of the last session report: a change is
        # a binding the server adds without moving the sync version.
        self._reported: frozenset | None = None
        self._claims = {}

    @property
    def token(self) -> str:
        """The bearer the next call sends."""
        from .runner_token import bearer_of

        return bearer_of(self._token)

    def _call(self, method: str, path: str, body: dict | None = None, *,
              retry: bool = True) -> tuple[int, dict | None]:
        return self._call_api(f"/harness{path}", method=method, body=body, label=path,
                              retry=retry)

    def _call_api(self, path: str, *, method: str, body: dict | None = None,
                  label: str = "", retry: bool = True) -> tuple[int, dict | None]:
        """Same transport as ``_call`` but rooted at ``/api`` rather than
        ``/api/harness`` — for the handful of runner calls that live in another
        app's namespace (the Gmail watch report is in ``apps/inbound``).

        Retries transient faults by default. Pass ``retry=False`` for a call that
        is NOT safe to re-send: today that is `claim` alone, which is not
        idempotent — a retry after the server already claimed a turn would risk a
        double-claim. Everything else is either a pure state transition
        (`start`/`finish`/`fail_turn`), an upsert (`record_session`), a level
        report (`heartbeat`), or idempotency-keyed (`enqueue_turn`).
        """
        label = label or path
        attempts = RETRY_ATTEMPTS if retry else 1
        for attempt in range(1, attempts + 1):
            try:
                return self._attempt(path, method=method, body=body, label=label)
            except ClientError as exc:
                # The final iteration always re-raises, so this loop cannot fall
                # through — every path either returns a response or raises.
                if not exc.transient or attempt == attempts:
                    raise
                delay = RETRY_BACKOFF * (2 ** (attempt - 1))
                logger.warning(
                    "transient fault on %s %s (attempt %d/%d), retrying in %.1fs: %s",
                    method, label, attempt, attempts, delay, exc,
                )
                time.sleep(delay)

    def _attempt(self, path: str, *, method: str, body: dict | None,
                 label: str, _reauthed: bool = False) -> tuple[int, dict | None]:
        """One HTTP round trip. Classifies its own failure as transient or not so
        the retry policy above stays a policy and not a second parser of errors."""
        url = f"{self.base_url}/api{path}"
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        bearer = self.token
        if bearer:  # "" = a browser-paired runner whose key is not approved yet: no PAT to send
            req.add_header("Authorization", f"Bearer {bearer}")
        _identify(req)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                status = resp.status
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            from .runner_token import PREFIX, RunnerCredential

            # A runner token can die mid-hour (its device key revoked): get a fresh
            # bearer — or fall back to the PAT — and send this call once more.
            if (exc.code == 401 and not _reauthed and bearer.startswith(PREFIX)
                    and isinstance(self._token, RunnerCredential) and self._token.drop()):
                return self._attempt(path, method=method, body=body, label=label, _reauthed=True)
            # Checked before URLError — HTTPError subclasses it. A 5xx is the
            # server having a bad moment; a 4xx is us being wrong, and re-sending
            # it just spends the same error again.
            try:
                full_body = exc.read()[:4096]
            except Exception:
                full_body = b"(could not read error body)"
            error_body = full_body[:200]
            raise ClientError(f"{method} {label} -> {exc.code}: {error_body!r}",
                              transient=exc.code >= 500, status=exc.code,
                              body=full_body) from exc
        except urllib.error.URLError as exc:
            raise ClientError(f"{method} {label} -> {exc.reason}", transient=True) from exc
        except (TimeoutError, ConnectionError, http.client.HTTPException) as exc:
            # Siblings of URLError under OSError, not subclasses — a read timeout
            # on urlopen(timeout=) surfaces as a bare TimeoutError and would
            # otherwise escape this handler entirely. So does a body cut short
            # after the headers (IncompleteRead) or a garbled status line: neither
            # is an OSError, and an escaped one cost a turn its finish.
            raise ClientError(f"{method} {label} -> {exc!r}", transient=True) from exc
        if status == 204 or not raw:
            return status, None
        return status, json.loads(raw)

    def download_attachment(self, runner_id: str, turn_id: str, attachment_id: str,
                            dest: "pathlib.Path") -> None:
        """Fetch a chat attachment's bytes to `dest`, for a turn this runner holds.

        Authorized by the TURN (`/harness/runners/{rid}/turns/{tid}/attachments/…`),
        not by whether this box's owner can read the chat: the person who sent the
        file is often not the box's owner, and the session-read route 404s
        every one of their files.

        NOT via _call: that one json-decodes the body; these are raw bytes.
        """
        url = (f"{self.base_url}/api/harness/runners/{runner_id}/turns/{turn_id}"
               f"/attachments/{attachment_id}/content")
        req = urllib.request.Request(url, method="GET")
        req.add_header("Authorization", f"Bearer {self.token}")
        _identify(req)
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                raw = resp.read()
        except urllib.error.HTTPError as exc:
            raise ClientError(f"GET attachment {attachment_id} -> {exc.code}") from exc
        except urllib.error.URLError as exc:
            raise ClientError(f"GET attachment {attachment_id} -> {exc.reason}") from exc
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(raw)

    def heartbeat(self, runner_id: str, active_turn_ids: list[str], degraded: bool = False,
                  note: str = "", host: str = "", ready: bool = True, ready_note: str = "",
                  code_branch: str | None = None, code_version: str | None = None,
                  code_sha: str | None = None, code_committed_at: int | None = None,
                  projects: list[str] | None = None, profiles: int | None = None,
                  mailboxes_readable: list[str] | None = None,
                  health: dict | None = None) -> dict:
        """Report liveness. Code provenance is stamped HERE, not by callers.

        `services.heartbeat` assigns these unconditionally, so any heartbeat that
        omits one RESETS it server-side. There are six call sites in the loop
        (lease renewal, the CDP-down leg, drain-one, pause…) and four historically
        passed no branch at all — so the wrong-branch banner would blink off
        whenever one of those landed between two loop ticks. Defaulting to None
        and filling it in once, here, makes that unmissable rather than a
        convention every future call site has to remember.

        `projects` is the OPPOSITE contract, and deliberately so: the repos this
        box can drive, where None OMITS the field entirely and the server treats
        absence as "no report, keep the list you have". It cannot be defaulted
        here the way provenance is — only the caller knows whether it actually
        read emdash. Pass an empty LIST only when the box genuinely has none;
        never [] for a failed read, which would blank the list and make every
        repo turn on this runner unclaimable.

        `mailboxes_readable` follows the `projects` contract: None omits it (no
        probe has finished yet), and the server keeps ringing this box.

        So does `health`: a laptop reports one only once it has refreshed (refresh.py),
        and its `bootstrapped_at` is what discharges the runner page's Refresh.
        """
        body = self.heartbeat_body(
            active_turn_ids, degraded=degraded, note=note, host=host, ready=ready,
            ready_note=ready_note, code_branch=code_branch, code_version=code_version,
            code_sha=code_sha, code_committed_at=code_committed_at, projects=projects,
            profiles=profiles, mailboxes_readable=mailboxes_readable, health=health)
        # Every heartbeat path ends here, so this is where the menu bar learns
        # whether canopy still accepts this box (server_status.py).
        from . import server_status
        try:
            _, payload = self._call("POST", f"/runners/{runner_id}/heartbeat", body)
        except Exception as exc:
            server_status.refused(exc)
            raise
        server_status.accepted(payload or {})
        if self.sync_box is not None and isinstance(payload, dict):
            self.sync_box.see(payload.get("sync_version"))
        return payload or {}

    def heartbeat_body(self, active_turn_ids: list[str], degraded: bool = False,
                       note: str = "", host: str = "", ready: bool = True, ready_note: str = "",
                       code_branch: str | None = None, code_version: str | None = None,
                       code_sha: str | None = None, code_committed_at: int | None = None,
                       projects: list[str] | None = None, profiles: int | None = None,
                       mailboxes_readable: list[str] | None = None,
                       health: dict | None = None) -> dict:
        """The heartbeat's body (see `heartbeat`): the REST beat posts it, and the
        control socket sends it as a `heartbeat` action (`main.run_once`)."""
        from . import provenance
        body = {"active_turn_ids": active_turn_ids, "degraded": degraded, "note": note,
                "host": host, "ready": ready, "ready_note": ready_note,
                "code_branch": provenance.code_branch() if code_branch is None else code_branch,
                "code_version": provenance.version() if code_version is None else code_version,
                "code_sha": provenance.code_sha() if code_sha is None else code_sha,
                "code_committed_at": (provenance.code_committed_at()
                                      if code_committed_at is None else code_committed_at)}
        if projects is not None:
            body["projects"] = projects
        if mailboxes_readable is not None:
            body["mailboxes_readable"] = mailboxes_readable
            from .mailbox_probe import unreadable
            if refused := unreadable():
                body["mailboxes_unreadable"] = refused
        if health is not None:
            body["health"] = health
        # Sent on EVERY beat, from every call site: the server writes whatever it
        # gets (absent = 0), so one caller that left it out would flap this runner
        # between "may be given a caller's turn" and "may not" beat to beat.
        from . import caller
        body["profiles"] = caller.profiles_supported() if profiles is None else profiles
        # What this CODE reads in a caller envelope — canopy-web withholds caller
        # turns from a runner that does not say it reads `profile: "confined"`.
        body["envelope"] = caller.ENVELOPE_VERSION
        # Delivers a follow-up into a running chat turn.
        from .chat_bridge import MIDTURN_VERSION
        body["midturn"] = MIDTURN_VERSION
        # Says whether a session could be packed whole while its run goes on (`transfer.check`).
        from .handoff import PACK_CHECK_VERSION
        body["pack_check"] = PACK_CHECK_VERSION
        # Makes a stored agent's checkout its emdash project, so it may be handed the
        # agent's confined turns (`stored_agents.ensure_emdash_project`).
        from .stored_agents import STORED_PROJECTS_VERSION
        body["stored_projects"] = STORED_PROJECTS_VERSION
        # The reply this loop reads is the slim one (`RunnerHeartbeatSlimOut`): its
        # fields are exactly what server_status, honour_stops and the observers read.
        body["slim_reply"] = 1
        # This code reads its work through `GET /runners/{id}/sync` when `v` moves
        # (runner_sync.py), and each drain route on a server without it.
        body["sync"] = 1
        # The model this box's sessions start on (`claude_model.configured`), so
        # the chat can size a session's context window. Every beat, absent = "".
        from . import claude_model
        body["claude_model"] = claude_model.configured()
        # Which OS this is, so the server's fix-it text fits the box (Runner.platform).
        from .browser_pair import platform_name
        body["platform"] = platform_name()
        return body

    def set_paused(self, runner_id: str, paused: bool, note: str = "",
                   until: str = "") -> dict:
        """Push a LOCAL pause change up as a command on the one shared state.

        Called only when the `~/.canopy/PAUSED` sentinel CHANGES, never on a level
        every tick: the server is the source of truth, and a runner re-asserting
        "not paused" every five seconds would silently lift any remote pause the
        moment it landed. Also called once per Claude usage cap, with `until` (ISO
        8601) — the server then schedules the unpause at the reset.
        """
        path = f"/runners/{runner_id}/{'pause' if paused else 'unpause'}"
        body = {"note": note, **({"until": until} if until else {})} if paused else {}
        _, payload = self._call("POST", path, body)
        return payload or {}

    def set_engine(self, runner_id: str, engine: str) -> dict:
        """Set this runner's session runtime on canopy-web (emdash|claude-desktop|claude-cli).
        The loop picks it up off its next heartbeat — see desktop.observe."""
        _, payload = self._call("PUT", f"/runners/{runner_id}/engine", {"engine": engine})
        return payload or {}

    def list_runners(self) -> list[dict]:
        """The fleet this token can see. READ-ONLY, and the only call the updater
        makes: it needs `expected_code_sha` off its own row, and must never
        heartbeat (that would stamp the runner ONLINE and overwrite the provenance
        the real daemon reports — forging liveness for a daemon that may be dead)."""
        _, payload = self._call("GET", "/runners/")
        return payload if isinstance(payload, list) else []

    def deployed_runner_sha(self) -> str:
        """The runner version the deployment ships, read WITHOUT the token off the
        public health check — the updater's fallback when canopy refuses the token
        (update.update_status). "" when the server is unreachable or too old to say."""
        req = urllib.request.Request(f"{self.base_url}/health/", method="GET")
        try:
            with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                doc = json.loads(resp.read() or b"{}")
        except (OSError, ValueError):
            return ""
        return str(doc.get("runner_code_sha") or "").strip() if isinstance(doc, dict) else ""

    def resolve_session(self, runner_id: str, agent_slug: str, thread_key: str, *,
                        project: str = "", workspace: str = "", turn_id: str = "") -> dict:
        """Ask the control plane whether THIS runner can reuse an existing emdash
        session for (target, thread) or must spawn fresh + rehydrate. See SessionLink.

        Pass EITHER agent_slug OR (project + workspace) — a project session is
        tenant-gated on its workspace, which the turn carries. `turn_id` (the turn
        asking) lets the server refuse reuse of a session that is mid-turn;
        the plan's `busy` then says why."""
        body = {"agent_slug": agent_slug, "project": project, "workspace": workspace,
                "thread_key": thread_key}
        if turn_id:
            body["turn_id"] = turn_id
        _, payload = self._call("POST", f"/runners/{runner_id}/resolve-session", body)
        return _emdash_plan(payload)

    def record_session(self, runner_id: str, agent_slug: str, thread_key: str, *,
                       project: str = "", workspace: str = "",
                       emdash_task_id: str = "", session_id: str = "",
                       agent_task_ext_id: str | None = None, summary: str | None = None,
                       title: str = "") -> dict:
        """Record/point the durable thread link at THIS runner's live session.

        `title` names a session the server is creating for this thread; omitted, an
        emdash session is titled from its task name, but a key that is a bare CLI
        session id (a Claude desktop session) would be listed as that uuid."""
        body = {"agent_slug": agent_slug, "project": project, "workspace": workspace,
                "thread_key": thread_key,
                "session_key": emdash_task_id, "session_id": session_id,
                "agent_task_ext_id": agent_task_ext_id, "summary": summary}
        if title:
            body["title"] = title
        _, payload = self._call("POST", f"/runners/{runner_id}/record-session", body)
        return _emdash_plan(payload)

    def report_sessions(
        self, runner_id: str, sessions: list[dict], archived: list[str] | None = None,
        complete: bool = False,
    ) -> None:
        """Report the open emdash sessions this runner can see (wholesale), plus the
        task names it has seen ARCHIVED — the closing signal that lets the server
        retire a session instead of inferring it from absence.

        `complete` says `sessions` is the WHOLE open set, not cut off by the report
        limit. emdash deletes a task it closes, leaving nothing to name, so for an
        ordinary close absence is the only signal — and it is one only when the
        report is complete."""
        self._call(
            "POST",
            f"/runners/{runner_id}/sessions",
            {"sessions": sessions, "archived": archived or [], "complete": complete},
        )
        held = frozenset((str(s.get("project") or ""), str(s.get("emdash_task") or ""))
                         for s in sessions if isinstance(s, dict))
        if held != self._reported:
            self._reported = held
            if self.sync_box is not None:
                self.sync_box.stale()

    def claim_admission_notices(self, runner_id: str, mailboxes: dict[str, str]) -> list[dict]:
        """Lease the automatic replies canopy-web could not send, for the agents
        whose mailboxes this box reads ({slug: address}). See admission_notices.py."""
        _, payload = self._call("POST", f"/runners/{runner_id}/admission-notices",
                                {"mailboxes": mailboxes})
        return (payload or {}).get("notices", [])

    def report_admission_notice(self, runner_id: str, notice_id: int, outcome: str,
                                detail: str = "") -> bool:
        _, payload = self._call("POST", f"/runners/{runner_id}/admission-notices/{notice_id}",
                                {"outcome": outcome, "detail": detail})
        return bool((payload or {}).get("ok"))

    def sync_streams(self, runner_id: str) -> list[dict]:
        """The sessions a viewer is watching, which this runner should tail live."""
        if self._syncing():
            return self.sync_box.streams()
        _, payload = self._call("GET", f"/runners/{runner_id}/streams")
        return (payload or {}).get("streams", [])

    def _syncing(self) -> bool:
        return self.sync_box is not None and self.sync_box.active

    def get_sync(self, runner_id: str, etag: str = "") -> tuple[int, str, dict | None]:
        """`GET /runners/{id}/sync`: (200, etag, body), or (304, etag, None) when
        `etag` is still current. A server without the route raises ClientError with
        status 404/405. Its own request, not `_call`: it sends `If-None-Match` and
        reads `ETag`, and urllib raises a 304 as an HTTPError."""
        url = f"{self.base_url}/api/harness/runners/{runner_id}/sync"
        for attempt in (1, 2):
            req = urllib.request.Request(url, method="GET")
            bearer = self.token
            if bearer:
                req.add_header("Authorization", f"Bearer {bearer}")
            if etag:
                req.add_header("If-None-Match", etag)
            _identify(req)
            try:
                with urllib.request.urlopen(req, timeout=TIMEOUT) as resp:
                    raw = resp.read()
                    return resp.status, resp.headers.get("ETag", ""), (json.loads(raw) if raw else None)
            except urllib.error.HTTPError as exc:
                if exc.code == 304:
                    return 304, exc.headers.get("ETag", "") or etag, None
                from .runner_token import PREFIX, RunnerCredential

                if (exc.code == 401 and attempt == 1 and bearer.startswith(PREFIX)
                        and isinstance(self._token, RunnerCredential) and self._token.drop()):
                    continue
                raise ClientError(f"GET /sync -> {exc.code}", transient=exc.code >= 500,
                                  status=exc.code) from exc
            except (urllib.error.URLError, TimeoutError, ConnectionError,
                    http.client.HTTPException, ValueError) as exc:
                raise ClientError(f"GET /sync -> {exc!r}", transient=True) from exc
        raise ClientError("GET /sync -> 401", status=401)

    def post_session_stream(self, runner_id: str, session_id: str, events: list[dict],
                            transcript_id: str = "") -> None:
        """Ship live assistant events for a session this runner backs.

        `transcript_id` names the transcript these ordinals index into, so the
        server can tell a continuation from a different conversation that merely
        reuses the emdash task name."""
        self._call("POST", f"/runners/{runner_id}/session-stream",
                   {"session_id": session_id, "events": events,
                    "transcript_id": transcript_id})

    def post_session_subagents(self, runner_id: str, session_id: str,
                               subagents: list[dict]) -> bool:
        """What a session's subagents are doing (`canopy_transcript.summarize_subagents`),
        the whole set. False when the server says this runner does not hold it."""
        _, payload = self._call("POST", f"/runners/{runner_id}/session-subagents",
                                {"session_id": session_id, "subagents": subagents})
        return bool((payload or {}).get("ok"))

    def sync_closes(self, runner_id: str) -> list[dict]:
        """Sessions we have been asked to close and have not closed yet."""
        if self._syncing():
            return self.sync_box.take("closes")
        _, payload = self._call("GET", f"/runners/{runner_id}/closes")
        return (payload or {}).get("closes", [])

    def post_close_results(self, runner_id: str, results: list[dict]) -> None:
        """Tell the server what became of close attempts — `{session_key, project,
        ok, error}` each — so a failed close shows in Supervisor ("Close failed:
        <reason>") instead of only in this box's log."""
        self._call("POST", f"/runners/{runner_id}/close-results", {"results": results})

    # ---- a transfer's work (handoff.py; server: canopy_sessions/handoff.py) ----

    def sync_handoffs(self, runner_id: str) -> list[dict]:
        """What we owe as the SOURCE of a transfer: worktrees to pack, tasks to close."""
        if self._syncing():
            return self.sync_box.take("handoffs")
        _, payload = self._call("GET", f"/runners/{runner_id}/handoffs")
        return (payload or {}).get("handoffs", [])

    def upload_handoff(self, runner_id: str, handoff_id: str, archive: bytes,
                       chunks: list[bytes]) -> None:
        """The packed worktree, in order, each chunk under the request ceiling."""
        import base64

        for i, chunk in enumerate(chunks):
            self._call("POST", f"/runners/{runner_id}/handoffs/{handoff_id}/archive",
                       {"part": i, "parts": len(chunks),
                        "data": base64.b64encode(chunk).decode()})

    def post_handoff_captured(self, runner_id: str, handoff_id: str, *, ok: bool,
                              manifest: dict | None = None, error: str = "") -> dict:
        _, payload = self._call("POST", f"/runners/{runner_id}/handoffs/{handoff_id}/captured",
                                {"ok": ok, "manifest": manifest, "error": error[:1000]})
        return payload or {}

    def post_pack_check(self, runner_id: str, session_id: str, why: str) -> None:
        self._call("POST", f"/runners/{runner_id}/pack-checks",
                   {"session_id": session_id, "ok": not why, "why": why[:300]})

    def post_handoff_close(self, runner_id: str, handoff_id: str, *, ok: bool,
                           error: str = "") -> None:
        self._call("POST", f"/runners/{runner_id}/handoffs/{handoff_id}/close-result",
                   {"ok": ok, "error": error[:1000]})

    def download_handoff(self, runner_id: str, handoff_id: str) -> bytes:
        """The snapshot a transfer onto this box carries. Raw bytes, so not `_call`."""
        url = f"{self.base_url}/api/harness/runners/{runner_id}/handoffs/{handoff_id}/archive"
        req = urllib.request.Request(url, method="GET")
        req.add_header("Authorization", f"Bearer {self.token}")
        _identify(req)
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return resp.read()
        except urllib.error.HTTPError as exc:
            raise ClientError(f"GET handoff {handoff_id} -> {exc.code}", status=exc.code) from exc
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            raise ClientError(f"GET handoff {handoff_id} -> {exc}", transient=True) from exc

    def post_handoff_restored(self, runner_id: str, handoff_id: str, report: dict) -> None:
        self._call("POST", f"/runners/{runner_id}/handoffs/{handoff_id}/restored",
                   {"report": report})

    def sync_menu_answers(self, runner_id: str) -> list[dict]:
        """Answers a human has given that we have not pressed yet."""
        if self._syncing():
            return self.sync_box.take("answers")
        _, payload = self._call("GET", f"/runners/{runner_id}/menu-answers")
        return (payload or {}).get("answers", [])

    def post_menu_answer_result(self, runner_id: str, session_id: str,
                                answer_id: str, outcome: str) -> None:
        """Retire an answer we have acted on. Echoing the id back is what stops a
        stale result clearing a NEWER answer — which would drop a real tap."""
        self._call("POST", f"/runners/{runner_id}/menu-answer-result",
                   {"session_id": session_id, "answer_id": answer_id, "outcome": outcome})

    def sync_session_interrupts(self, runner_id: str) -> list[dict]:
        """Stops a person asked of a session here that we have not carried out yet
        (the durable twin of the `session_interrupt` frame)."""
        if self._syncing():
            return self.sync_box.take("interrupts")
        _, payload = self._call("GET", f"/runners/{runner_id}/session-interrupts")
        return (payload or {}).get("interrupts", [])

    def post_session_interrupt_result(self, runner_id: str, session_id: str,
                                      interrupt_id: str, outcome: str) -> None:
        """Retire a stop we have acted on, by its id (a newer stop stays)."""
        self._call("POST", f"/runners/{runner_id}/session-interrupt-result",
                   {"session_id": session_id, "interrupt_id": interrupt_id, "outcome": outcome})

    def sync_section(self, name: str) -> list[dict]:
        """What `/sync` newly answered under `sections`; nothing from a server without `/sync`."""
        return self.sync_box.take_section(name) if self._syncing() else []

    def answer_computer_task(self, runner_id: str, waiting_id: str, answer: str) -> dict:
        """What this computer's owner answered about a task waiting for it (computer_tasks.py)."""
        _, payload = self._call("POST", f"/runners/{runner_id}/tasks/{waiting_id}/answer", {"answer": answer})
        return payload or {}

    def sync_backfills(self, runner_id: str) -> list[dict]:
        """Sessions the server asked this runner to ship full history for."""
        if self._syncing():
            return self.sync_box.take("backfills")
        _, payload = self._call("GET", f"/runners/{runner_id}/backfills")
        return (payload or {}).get("backfills", [])

    def post_errors(self, runner_id: str, report: dict) -> tuple[int, dict | None]:
        """This runner's own errors (error_report.py). Sent once: its reporter tries again itself."""
        try:
            return self._call("POST", f"/runners/{runner_id}/errors", report, retry=False)
        except ClientError as exc:
            return exc.status or 0, None

    def usage_scope(self, runner_id: str) -> dict:
        """{"repos": [...]} — what the usage report scans (canopy-web
        `events.usage.scope`)."""
        _, payload = self._call("GET", f"/runners/{runner_id}/usage-scope")
        return payload or {}

    def put_slash_commands(self, runner_id: str, commands: list[dict]) -> None:
        """Every slash command a session on this box can run (`slash_commands.scan`)."""
        self._call("PUT", f"/runners/{runner_id}/slash-commands", {"commands": commands})

    def post_usage(self, runner_id: str, sessions: list[dict]) -> dict:
        """One chunk of the usage report: per session, per UTC day, tokens — no content."""
        _, payload = self._call("POST", f"/runners/{runner_id}/usage", {"sessions": sessions})
        return payload or {}

    def post_session_backfill(self, runner_id: str, session_id: str, messages: list[dict],
                              final: bool = True, transcript_id: str = "") -> None:
        """Ship a chunk of a session's transcript for the server to write as Message
        rows. `final=False` means more chunks follow, so the server keeps the ask
        set — see streams.chunk_rows for why one request is not enough.
        `transcript_id` names which conversation the history is."""
        self._call("POST", f"/runners/{runner_id}/session-backfill",
                   {"session_id": session_id, "messages": messages, "final": final,
                    "transcript_id": transcript_id})

    def claim(self, runner_id: str, paused_agents: list[str] | None = None) -> dict | None:
        # paused_agents (per-agent pause) → server skips those agents' queued turns.
        path = f"/runners/{runner_id}/claim"
        if paused_agents:
            from urllib.parse import urlencode
            path += "?" + urlencode({"paused": ",".join(sorted(paused_agents))})
        # retry=False — THE non-idempotent call. A 5xx here may mean the server
        # claimed a turn and then failed to tell us; re-sending would risk a
        # second claim. Losing a claim is free (the next tick, ~5s away, claims
        # it again); double-claiming is not.
        status, payload = self._call("POST", path, retry=False)
        if status != 200:
            return None
        if isinstance(payload, dict) and payload.get("claimed_at"):
            self._claims.pop(str(payload.get("id")), None)
            self._claims[str(payload.get("id"))] = payload["claimed_at"]
            while len(self._claims) > CLAIMS_KEPT:
                del self._claims[next(iter(self._claims))]
        return payload

    def post_events(self, turn_id: str, events: list[dict]) -> None:
        self._call("POST", f"/turns/{turn_id}/events", {"events": events})

    def post_transcript(self, turn_id: str, lines: list[str], batch_id: str = "") -> bool:
        """Append raw JSONL to a turn's retained transcript. Returns False once the
        server reports the turn's per-turn ceiling is hit, so the caller can stop
        flushing for this turn (every later batch would be a silent no-op)."""
        _, payload = self._call(
            "POST", f"/turns/{turn_id}/transcript",
            {"lines": lines, "batch_id": batch_id},
        )
        return not (payload or {}).get("truncated", False)

    def enqueue_turn(self, agent_slug: str, origin: str, idempotency_key: str, *,
                     prompt: str = "", origin_ref: dict | None = None,
                     routing: str = "prefer_local") -> dict:
        """Enqueue a turn (idempotent on idempotency_key — safe to re-enqueue the same
        email). Used by the deterministic inbox/slack triggers."""
        status, payload = self._call("POST", "/turns/", {
            "agent_slug": agent_slug, "origin": origin, "idempotency_key": idempotency_key,
            "prompt": prompt, "origin_ref": origin_ref or {}, "routing": routing,
        })
        # 201 = a NEW turn; 200 = idempotent hit on one we already enqueued. Callers log
        # the difference so a re-poll of the same unread mail reads as "nothing new".
        return {**(payload or {}), "_created": status == 201}

    def runner_mailboxes(self) -> list[dict]:
        """[{address, agent_slug, watch_topic, serves}] — every mailbox this box may read.
        `serves` False: canopy would refuse this box the agent's saved logins (absent or
        None: an older server, or no `runner_id` — not known).

        The mailbox probe takes each row as a candidate; the watch re-arm takes
        only rows with a topic. Topics are served from each workspace's
        InboundPushConfig so a tenant sets one in the UI, instead of someone
        hand-editing runner.json on every box. (An older server sends only the
        rows with a topic, and no `agent_slug`.)

        Cached for MAILBOXES_TTL_SECONDS: the rows change when someone edits a
        workspace's push config or an agent's mailbox, and both callers (the probe
        and the watch re-arm) act on day-scale clocks, while the loop ticks every
        few seconds. A failed fetch raises as before and caches nothing.
        """
        now = time.monotonic()
        if self._mailboxes is not None and now - self._mailboxes[0] < MAILBOXES_TTL_SECONDS:
            return list(self._mailboxes[1])
        named = f"?runner={self.runner_id}" if self.runner_id else ""
        _status, payload = self._call_api(f"/inbound/runner-mailboxes{named}", method="GET")
        rows = (payload or {}).get("items", []) if isinstance(payload, dict) else []
        self._mailboxes = (now, rows)
        return list(rows)

    def report_watch(self, address: str, expires_at, error: str = "") -> dict:
        """Tell canopy-web the state of this mailbox's Gmail watch.

        Lives under /api/inbound, not /api/harness — hence _call_api. Reporting
        is what turns the 7-day expiry from a silent cliff into a warn/error row
        (apps/inbound.services.note_watch_state).

        Two things get reported here, and the difference is `error`:

        * ``expires_at`` set — armed, and here is when it lapses.
        * ``error`` set (with a null expiry) — this runner is SUPPOSED to be
          watching this mailbox and cannot. Without it the failure is invisible
          until the last good watch expires days later, and the row that finally
          appears says "expired", which names the wrong cause.

        Both null is the retraction: no watch, no complaint (a parked runner).
        """
        _status, payload = self._call_api(
            "/inbound/watch/",
            method="POST",
            body={"address": address,
                  "expires_at": expires_at.isoformat() if expires_at else None,
                  "error": error},
        )
        return payload or {}

    def post_alert(self, item: dict) -> None:
        """Record one fleet event (`POST /api/events/`) — a credential alert, which
        the server also mails to the people who run this box."""
        self._call_api("/events/", method="POST", body={"items": [item]})

    def start(self, turn_id: str, session_id: str = "") -> None:
        self._call("POST", f"/turns/{turn_id}/start", {"session_id": session_id})

    def finish(self, turn_id: str, note: str = "", status: str = "done",
               emdash_task_id: str = "", latency: dict | None = None,
               capped_attempt: str = "") -> None:
        """`emdash_task_id` is the session this turn drove. It is the key the agent's
        own close-out is matched on later (the agent recovers the same name from its
        cwd), so a turn that created or reused a session should always report it —
        the note has carried it as prose for months, which is not a key.

        `capped_attempt` (with status `failed`) says the Claude usage limit was the
        turn's only output: canopy-web queues the message again, once, and reads a
        repeat of the same attempt as the same report."""
        body = {"status": status, "result_note": note}
        if emdash_task_id:
            body["session_key"] = emdash_task_id
        if latency:
            # The runner's reply-latency marks (latency_marks.py); canopy-web keeps the
            # ones it knows and ignores the rest.
            body["latency"] = latency
        if capped_attempt:
            body["capped_attempt"] = capped_attempt
        self._finish(turn_id, body)

    def _finish(self, turn_id: str, body: dict) -> None:
        """Every way a turn ends here. It names the claim it ends, so canopy-web leaves a later
        run of the same turn alone. One that cannot be delivered now is kept and sent again, and
        then counts as sent: a caller that saw it fail would report the turn a second way."""
        from .finish_outbox import can_pass

        if claimed_at := self._claims.get(str(turn_id)):
            body = {**body, "claimed_at": claimed_at}
        try:
            self._call("POST", f"/turns/{turn_id}/finish", body)
        except ClientError as exc:
            if self.finish_box is None or not can_pass(exc) or not self.finish_box.keep(str(turn_id), body):
                raise
            logger.warning("finish of turn=%s not delivered, kept and sent again: %s", turn_id, exc)

    def retry_finishes(self) -> None:
        if self.finish_box is not None:
            self.finish_box.retry(
                lambda turn_id, body: self._call("POST", f"/turns/{turn_id}/finish", body, retry=False))

    def unfinished_ids(self) -> list[str]:
        """Turns whose finish canopy-web has yet to take."""
        return self.finish_box.ids() if self.finish_box is not None else []

    def report_project_result(self, runner_id: str, request_id: str, ok: bool, detail: str = "") -> dict:
        """How adding one repo as an emdash project went (add_project.py). A 404 means
        the ask was withdrawn meanwhile."""
        _, payload = self._call("POST", f"/runners/{runner_id}/projects/{request_id}/result",
                                {"ok": bool(ok), "detail": (detail or "")[:2000]})
        return payload or {}

    def fail_turn(self, turn_id: str, note: str) -> None:
        self._finish(turn_id, {"status": "failed", "result_note": note})

    def abort_turn(self, turn_id: str, reason: str, tool: str = "") -> None:
        """End a turn FAILED and raise it as a failure investigation — also a turn that
        already reads DONE, as every laptop turn does once its session exists."""
        self._call("POST", f"/turns/{turn_id}/abort", {"reason": reason, "tool": tool})

    def requeue_capped_turn(self, turn_id: str, *, attempt: str, note: str = "") -> None:
        """Queue again a turn this box finished whose session the usage cap answered
        before the agent did anything (`hooks.report_capped_session`)."""
        self._call("POST", f"/turns/{turn_id}/capped", {"attempt": attempt, "note": note})

    def get_turn(self, turn_id: str) -> dict:
        _, payload = self._call("GET", f"/turns/{turn_id}")
        return payload or {}


#: What canopy-web records as this request's program (`X-Canopy-Client`), so a
#: turn or session the runner creates says "canopy-runner" in its provenance and
#: in the server's TURN_CREATED / SESSION_CREATED log line rather than urllib's
#: default user agent.
CLIENT_NAME = "canopy-runner"


@functools.lru_cache(maxsize=1)
def user_agent() -> str:
    """`canopy-runner/<version> host=<hostname>`."""
    from . import provenance

    try:
        host = socket.gethostname()
    except OSError:
        host = "unknown"
    return f"{CLIENT_NAME}/{provenance.version()} host={host}"


def acts_as() -> str:
    """The lower mode this runner put itself in: `CANOPY_ACTS_AS=editor|viewer` in its
    environment, "" for none. Every call then carries `X-Canopy-Acts-As`, so canopy
    judges this box — and the turns of its owner's it claims — at that role, until it
    is restarted without it. Only ever lowers."""
    import os

    cap = os.environ.get("CANOPY_ACTS_AS", "").strip().lower()
    return cap if cap in ("editor", "viewer") else ""


def _identify(req: urllib.request.Request) -> None:
    req.add_header("User-Agent", user_agent())
    req.add_header("X-Canopy-Client", CLIENT_NAME)
    if cap := acts_as():
        req.add_header("X-Canopy-Acts-As", cap)

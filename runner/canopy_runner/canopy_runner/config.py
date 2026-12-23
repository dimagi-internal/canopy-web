"""Runner config: one JSON file, stdlib only."""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path


@dataclass
class Config:
    base_url: str
    token: str
    runner_id: str
    # Empty on a box with no emdash: a `claude-cli` runner needs none.
    emdash_db: str = ""
    # Claim cadence — how fast a queued turn (e.g. a phone "Continue this session")
    # gets picked up. Kept low so delivery feels near-immediate; the claim + heartbeat
    # are cheap HTTP. The heavier session report is throttled separately below.
    poll_seconds: int = 5
    # Idle back-off. A runner with nothing to do would otherwise tick at poll_seconds
    # forever, each /claim answering 204. After `idle_after_ticks` quiet ticks, and
    # ONLY while the WS wake channel is connected (it delivers enqueue, stream,
    # interrupt and inbox doorbells the instant they happen), the loop waits
    # `idle_poll_seconds` instead. Any activity snaps it back. Capped well inside
    # the server's 90s heartbeat window (see main.next_wait); 0 disables it.
    idle_poll_seconds: int = 30
    idle_after_ticks: int = 12
    heartbeat_seconds: int = 30
    # Session report throttle: reading up to session_tail_count transcripts is the one
    # expensive thing per tick, so do it at most this often even as poll_seconds drops.
    # Kept modest so a message you send (and the reply) show up in the phone's tail
    # within ~10s; the bounded tail-read keeps even ~30 transcripts/10s cheap.
    session_report_seconds: int = 10
    # How many emdash tasks the report carries. DISTINCT from session_tail_count
    # below (which bounds the expensive transcript reads): a task truncated off THIS
    # limit stops being reported at all, and after SESSION_LIVE_WINDOW (3 MINUTES —
    # the server treats the report as the liveness signal) it drops out of the
    # supervisor's session list. Silent truncation is therefore not cosmetic — keep
    # it well above any realistic open-task count.
    session_report_limit: int = 100
    # --- Live hook events -------------------------------
    # Claude Code hooks POST every tool call to a loopback listener this runner
    # owns, giving the phone real-time tool activity that transcript tailing
    # cannot (the docs are explicit that the transcript "may lag the in-memory
    # conversation"). Same shape emdash already uses for its own hooks.
    #
    # forward_sessions is THE switch: the listener always accepts and always
    # answers 200 (a hook must never fail, and PreToolUse can block a tool call),
    # but it only forwards to canopy-web when this is on. Off means the plumbing
    # is installed and inert — flip one box, watch it, then decide about the
    # fleet. Default off because live events are a lossy overlay: the transcript
    # is still the durable record either way, so nothing is lost while it's off.
    forward_sessions: bool = False
    # Loopback port for the hook listener. 0 disables the listener entirely (and
    # the hook install), for a box that should never run one.
    hook_port: int = 8787
    state_path: str = ""
    # The runner drives emdash's real UI over CDP (create/reuse sessions); it needs
    # emdash launched with --remote-debugging-port=<cdp_port> (see "Emdash CDP").
    cdp_port: int = 9222
    inbox_poll_seconds: int = 300
    # Pub/Sub topic for Gmail push, e.g. "projects/<p>/topics/canopy-gmail-push".
    # EMPTY = the runner never touches users.watch, so a box with nothing
    # provisioned behaves exactly as before. Arming is a weekly registration call
    # and NOT the delivery path — delivery is Gmail -> Pub/Sub -> canopy-web ->
    # the check_inbox doorbell, which involves this runner only as the receiver.
    gmail_watch_topic: str = ""
    # OPTIONAL OVERRIDE. Which mailboxes this box reads is DISCOVERED
    # (mailbox_probe.py: every mailbox canopy-web serves, kept when a gog token
    # for it answers a search) — nobody has to write this. A non-empty entry
    # {agent_slug: {"account": "<mailbox>", "client": "<gog client>", "query": "<opt>"}}
    # replaces the discovered one for that agent: pin a client, or set "query" to
    # narrow the default Gmail search (e.g. certain senders/labels) so junk never
    # becomes a turn (= a session = tokens).
    mailboxes: dict = field(default_factory=dict)
    # How often to re-probe which mailboxes are readable. One `gog auth tokens
    # list` plus one `--max 1` search per mailbox — cheap, but not per-tick cheap.
    mailbox_probe_seconds: int = 600
    # Hard safety cap: at most this many threads become turns per mailbox per poll,
    # so a flooded/misconfigured inbox can't spawn dozens of sessions at once.
    inbox_max_threads: int = 8
    # Phase B: the recent-message tail attached to reported sessions. `_limit` caps
    # messages per session (a "recent tail", not the full transcript); `_count` caps
    # how many of the top (most-recently-active) sessions get a tail each tick.
    session_tail_limit: int = 8
    # Tell canopy which kinds of error this runner's own code had (error_report.py): the
    # kind, where in the code, how often. Never what an error said. False = send none.
    report_errors: bool = True
    # Cover every reported session (report cap is 30), not just the most-recent few,
    # so a project-grouped list doesn't show tails on some rows and not others. The
    # bounded tail-read (TAIL_BYTES) keeps ~30 transcript reads/tick cheap.
    session_tail_count: int = 30
    # The repos this box drives itself, {project name: checkout path}, for the
    # runtimes that make their own worktrees (claude-desktop, claude-cli). Added to
    # emdash's projects, and wins over them on a name both hold; on a box with no
    # emdash it is the whole list. `canopy-runner projects add` writes it.
    project_paths: dict = field(default_factory=dict)
    # Where this config was read from — not stored in it.
    config_path: str = ""

    @classmethod
    def load(cls, path: Path) -> "Config":
        raw = json.loads(Path(path).read_text())
        # Empty (or absent) for a runner paired from the browser: it signs in with its
        # device key alone (runner_token) and has no PAT at all.
        token = str(raw.get("token") or "")
        if token.startswith("@"):
            token = Path(token[1:]).expanduser().read_text().strip()
        known = {f for f in cls.__dataclass_fields__}
        kwargs = {k: v for k, v in raw.items() if k in known}
        kwargs["token"] = token
        cfg = cls(**kwargs)
        if not cfg.state_path:
            cfg.state_path = str(Path(path).with_name("runner-state.json"))
        cfg.config_path = str(path)
        return cfg

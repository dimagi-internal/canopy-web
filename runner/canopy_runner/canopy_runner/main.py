"""Runner main loop (CDP executor).

One iteration (run_once):
  1. preflight emdash's CDP health — unhealthy => degraded heartbeat, skip the
     claim (queued turns wait rather than being claimed-then-burned), still poll
     the inbox so inbound work keeps enqueuing
  2. heartbeat (with the macOS host, for session-reuse ownership)
  3. report the open emdash sessions the phone can continue (throttled)
  4. claim at most one queued turn and route it to an emdash session (reuse or
     create) via execute.execute_turn

Agent/project turns finish synchronously — the runner owns the routing lifecycle;
the work continues in the visible emdash session — so there is NO injection state to
track and NO emdash-DB write. CHAT turns are the exception: they stay EXECUTING while
the agent works and are pumped tick by tick (chat_pump.pump_chat_bridges), because their reply
has to be carried back into the ledger and an agent turn lasts minutes, which is far
longer than a tick may block. The only emdash-DB access is the two READ-ONLY queries in
`emdash.py` (task_state, list_open_sessions), whose column dependencies are
verified out-of-band by `canopy_runner verify-emdash`.

This module is the LOOP and the CLI. Each subsystem it drives owns its own
module, so "where does X live" has one answer:
  sessions.py    reporting the open emdash sessions this box can see
  chat_pump.py   driving a chat turn to completion across ticks
  streams.py     live transcript push for sessions a viewer is watching
  hooks.py       hook tool-events, and answering a blocked agent's dialog
  cancel.py      the shared "stop this turn" set
  failure_log.py repeat-aware logging for the best-effort retry paths
"""
from __future__ import annotations

import argparse
import datetime as dt
import functools
import json
import logging
import sys
import time
from pathlib import Path

from . import chat_bridge, chat_pump, close, desktop, emdash, hooks, inbox_due, mailbox_probe, sessions
from . import activity, private_runner, refresh, session_interrupt, slash_commands, streams, usage_report
from . import add_project, computer_tasks, cred_sync, error_report, transfer
from . import __version__, provenance
from .cancel import CANCELLED_TURNS
from .client import Client, ClientError
from .config import Config
from .runner_token import RunnerCredential

logger = logging.getLogger("canopy_runner")

# CDP-down throttle. The runner is otherwise stateless (no state file — see
# run_once), but the human-facing "emdash is down" WARNING must fire ONCE per
# outage, not per tick, so this small counter lives at module scope for the loop
# process's lifetime. The per-tick machine signal is the degraded heartbeat (a status
# field, not spam); this gates only the one loud log. Emit it after this many
# consecutive unhealthy ticks so a brief emdash restart (a tick or two) doesn't cry wolf.
CDP_DOWN_SIGNAL_TICKS = 3
_cdp_down_ticks = 0
_cdp_down_signalled = False


#: The last heartbeat this loop sent: when, what it said that matters (its key),
#: the reply, when the last REST beat went (`rest_at`) and how many socket acks were
#: folded into the reply (`acks`). `run_once` beats on its cadence (`_beat_every`),
#: or at once when that state changes, and reuses the reply in between.
_beat: dict = {"at": None, "key": None, "reply": {}, "rest_at": None, "acks": 0}

#: The control socket (wake.WakeListener) once `main` starts it; None in a one-shot run.
_control = None

#: With `/sync` and no socket, the REST heartbeat carries `v`, so it beats this often.
REST_ALONE_HEARTBEAT_SECONDS = 15.0
#: While the socket carries the beat, a REST beat this often still refreshes the
#: reply fields the socket's ack does not hold (status, remedy, private…).
REST_REFRESH_SECONDS = 300.0
#: The socket's `heartbeat.ack` fields folded into the reused reply.
ACK_FIELDS = ("paused", "paused_note", "refresh_pending", "cancel_turn_ids", "engine")
#: While `/sync` and the socket are up, the claim runs on a `wake` frame, after a
#: tick that ran a turn, and at least this often: the safety claim.
SAFETY_CLAIM_SECONDS = 60.0
_claim: dict = {"at": None, "wakes": 0, "last": ""}


def _frozen(value):
    """A hashable, order-stable form of a heartbeat field, for a beat's key."""
    if value is None:
        return None
    return json.dumps(value, sort_keys=True, default=str)


def _reset_heartbeat_state() -> None:
    """Forget the last heartbeat and claim, so the next tick does both (and between tests)."""
    _beat.update(at=None, key=None, reply={}, rest_at=None, acks=0)
    _claim.update(at=None, wakes=0, last="")


def _syncing(client) -> bool:
    box = getattr(client, "sync_box", None)
    return box is not None and box.active


def _socket_up() -> bool:
    return _control is not None and bool(getattr(_control, "connected", False))


def _beat_every(cfg: Config, client) -> float:
    """The heartbeat cadence: `heartbeat_seconds` (30) while the socket is up or the
    server has no `/sync`; REST_ALONE_HEARTBEAT_SECONDS (15) when the REST beat is
    the only thing carrying `v`. The server reads a box as online for
    HEARTBEAT_ONLINE_WINDOW (90s) after a beat, so both stay well inside it."""
    every = float(cfg.heartbeat_seconds or 0)
    if _syncing(client) and not _socket_up():
        every = min(every, REST_ALONE_HEARTBEAT_SECONDS) if every > 0 else every
    return every


def _send_beat(cfg: Config, client, key, now: float, active: list[str], **fields) -> tuple[dict, bool]:
    """Send a heartbeat if one is due — over the control socket while it is up and the
    server reads `/sync`, else over REST — and return (the reply to act on, whether
    it is fresh). Due when none was sent yet, the cadence passed, or what it reports
    changed (health, readiness, the turns it renews, the repos and mailboxes it
    offers). Between beats the reply is reused; a socket ack that arrived since is
    folded into it, and counts as fresh."""
    fresh = False
    acks = int(getattr(_control, "acks", 0) or 0) if _control is not None else 0
    if acks != _beat["acks"]:
        _beat["acks"] = acks
        ack = getattr(_control, "last_ack", None) or {}
        _beat["reply"].update({f: ack[f] for f in ACK_FIELDS if f in ack})
        fresh = True
    every = _beat_every(cfg, client)
    if not (_beat["at"] is None or key != _beat["key"] or every <= 0 or now - _beat["at"] >= every):
        return _beat["reply"], fresh
    if (_syncing(client) and _socket_up() and _beat["rest_at"] is not None
            and now - _beat["rest_at"] < REST_REFRESH_SECONDS):
        if _control.send_json({"action": "heartbeat", **client.heartbeat_body(active, **fields)}):
            _beat.update(at=now, key=key)
            return _beat["reply"], fresh
    reply = client.heartbeat(cfg.runner_id, active, **fields)
    reply = reply if isinstance(reply, dict) else {}
    _beat.update(at=now, key=key, reply=reply, rest_at=now)
    return reply, True


def _claim_due(client, now: float) -> bool:
    """Claim this tick? Always, unless the server reads `/sync` and the socket is up:
    then on a `wake` frame, after a tick that ran a turn (more may be queued), and
    every SAFETY_CLAIM_SECONDS, which catches a wake the socket dropped."""
    if not (_syncing(client) and _socket_up()):
        return True
    wakes = int(getattr(_control, "wakes", 0) or 0)
    return (_claim["at"] is None or wakes != _claim["wakes"] or _claim["last"] != "idle"
            or now - _claim["at"] >= SAFETY_CLAIM_SECONDS)


def _sync_now(cfg: Config, client) -> None:
    """Read `/sync` when it moved (runner_sync.py); the stops it names are honoured
    at once, and the drains read the rest."""
    box = getattr(client, "sync_box", None)
    if box is None:
        return
    if box.refresh(client, cfg.runner_id):
        honour_stops({"cancel_turn_ids": box.take("cancel_turn_ids")})


def _reset_cdp_health_state() -> None:
    """Clear the CDP-down throttle (on recovery, and between tests)."""
    global _cdp_down_ticks, _cdp_down_signalled
    _cdp_down_ticks = 0
    _cdp_down_signalled = False


def _shell_health() -> dict | None:
    from . import hook_install, hooks
    try:
        return hook_install.shell_health_check(hooks.user_settings_path())
    except Exception:  # noqa: BLE001 — a health note never takes the heartbeat down
        logger.debug("shell health check failed", exc_info=True)
        return None


def _claude_cli_health() -> dict | None:
    """The `claude_cli` check, as a cloud box reports it: the Claude Code this laptop's turns run
    on, against canopy_acp's minimum (a laptop updates its own; below the minimum, `claude update`).
    None when canopy_acp is not importable here, so nothing is claimed either way."""
    try:
        from canopy_acp import claude_cli_status  # noqa: PLC0415 — optional on a laptop
    except ImportError:
        return None
    cli = claude_cli_status()
    detail = cli["detail"] if cli["status"] == "ok" else f"{cli['detail']} On a laptop: `claude update`."
    return {"name": "claude_cli", "status": "ok" if cli["status"] == "ok" else "fail", "detail": detail}


def _adapter_health() -> dict | None:
    """The `acp_adapter` check: the ACP adapter a headless turn here starts, beside the one this
    code should run (canopy_acp's pin). None when none is installed: readiness says that where it
    matters, and a first install is still running."""
    from . import headless
    try:
        from canopy_acp import adapter_status  # noqa: PLC0415 — optional on a laptop
        argv = headless.adapter_argv()
    except ImportError:
        return None
    if argv is None:
        return None
    got = adapter_status(argv)
    if got["status"] == "unknown":
        return None
    return {"name": "acp_adapter", "status": "ok" if got["status"] == "ok" else "warn", "detail": got["detail"]}


def _laptop_health(cfg: Config) -> dict | None:
    """The heartbeat's `health`: refresh's report (refresh.py) plus the updater's last
    answer (update.health_check) and the login probe's (login_probe.health_check). None while neither has anything to say, so the
    server keeps what it last had. `bootstrapped_at` is refresh's alone — 0 until
    one finishes, and the server never lets it go backwards."""
    from . import login_probe
    from . import update as update_mod

    from . import cli_refresh

    report = refresh.health()
    # The updater's answer, and when this box's Claude login was last proven
    # (login_probe.py — only once a signed-out box has probed).
    # And, on a Mac, which shell Claude Code's Bash tool runs under (hook_install).
    extra = [c for c in (update_mod.health_check(cfg), login_probe.health_check(cfg),
                         _shell_health(), _claude_cli_health(), _adapter_health()) if c]
    # What canopy this box runs (CLI and plugin), so the runner list can say who is behind.
    versions = {k: v for k, v in cli_refresh.versions().items() if v}
    setting_up = {"setting_up": update_mod.HOLD.setting_up} if update_mod.HOLD.active else {}
    if not extra and not versions and not setting_up:
        return report
    names = {c["name"] for c in extra}
    base = report or {"checks": [], "bootstrapped_at": 0}
    return {**base, **versions, **setting_up, "checked_at": time.time(),
            "checks": [c for c in base.get("checks") or [] if c.get("name") not in names] + extra}


def _frozen_health(health: dict | None):
    """What a health report says, for telling a changed one: `checked_at` moves every tick."""
    return _frozen({k: v for k, v in health.items() if k != "checked_at"}
                   if isinstance(health, dict) else health)


def _pause_paths(cfg: Config) -> tuple[Path, Path]:
    """(sentinel, mirror). The sentinel is the human-facing control surface the
    menu-bar app toggles; the mirror is what we last knew it to be, so a CHANGE can
    be told from a steady state across restarts."""
    d = Path(cfg.state_path).parent if cfg.state_path else Path.home() / ".canopy"
    return d / "PAUSED", d / ".pause-mirror"


def reconcile_pause(cfg, client, server_paused: bool) -> bool:
    """Keep the local sentinel and the server's `paused` as ONE state, and return
    what is now in force.

    The rule: a local CHANGE is a command, anything else defers to the server.

        local != mirror  ->  the human just toggled the file: push it up.
        otherwise        ->  the server is truth: write the file to match.

    Both directions are needed and neither is symmetric with the other. Without
    the edge, a remote pause would be lifted five seconds later by a box whose
    file happens to be absent — the level-report clobber. Without the mirror, we
    could not tell "the human just deleted the file" (an unpause command) from
    "the file was never there and the pause came from the server" (obey it), and
    the local file could then only ever ADD a pause, which breaks the menu-bar
    toggle's off position.

    The mirror records what was last SUCCESSFULLY SYNCED, never merely what is in
    force. That distinction is load-bearing: if a failed push still advanced the
    mirror, the next tick would see local == mirror, fall into the server-wins
    branch, and DELETE the sentinel the human just dropped — silently undoing a
    pause because one HTTP call failed. Leaving it unmoved makes the edge persist
    and retry on the next tick instead.

    On any error, err toward PAUSED (`local or server_paused`). Pausing is the
    conservative direction here: the cost of wrongly pausing is idleness someone
    notices, and the cost of wrongly running is tokens on an account that must not
    spend them.
    """
    sentinel, mirror = _pause_paths(cfg)
    try:
        local = sentinel.exists()
        synced = mirror.exists()
    except OSError:
        # No readable local signal at all — the server's answer is the only one
        # there is, and it is the copy `claim_next_turn` enforces anyway.
        return server_paused

    if local != synced:
        # A local EDGE — the human toggled the file. That is a command, and it is
        # the newest intent, so it wins this tick even against a disagreeing server.
        try:
            client.set_paused(cfg.runner_id, local,
                              note="paused locally (~/.canopy/PAUSED)" if local else "")
            _write_flag(mirror, local)
            logger.warning("pause: local sentinel %s — pushed to the control plane",
                           "set" if local else "cleared")
            return local
        except Exception:  # noqa: BLE001 — never kill the loop over this
            # Mirror deliberately NOT advanced: retry on the next tick.
            logger.warning("pause: could not push the local change; erring toward "
                           "paused until it lands", exc_info=True)
            return local or server_paused

    if local != server_paused:
        # No local change, so the server is truth — write it back down so the
        # menu-bar app shows the real state rather than a stale toggle.
        try:
            _write_flag(sentinel, server_paused)
            _write_flag(mirror, server_paused)
            logger.info("pause: applied the control plane's state locally (paused=%s)",
                        server_paused)
        except OSError:
            logger.warning("pause: could not mirror the server state to %s", sentinel)
            return local or server_paused
    return server_paused


def _write_flag(path: Path, present: bool) -> None:
    """A boolean stored as a file's existence — the shape the menu-bar app and
    `touch ~/.canopy/PAUSED` already speak."""
    if present:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.touch()
    else:
        path.unlink(missing_ok=True)


def _paused_agents(cfg: Config) -> set[str]:
    """Per-agent pause: agent slugs with a `PAUSED.<slug>` sentinel next to the state
    file (dropped by the menu-bar app). Distinct from the global `PAUSED` file, which
    halts everything. A paused agent's inbox is skipped and its queued turns are not
    claimed (the server excludes them), so its work simply waits until resumed."""
    d = Path(cfg.state_path).parent if cfg.state_path else Path.home() / ".canopy"
    try:
        return {p.name[len("PAUSED."):] for p in d.glob("PAUSED.*")}
    except OSError:
        return set()


def _maybe_check_inboxes(cfg: Config, client: Client, now_fn=time.time,
                         paused: set[str] | None = None) -> None:
    """Email trigger, on two clocks: the doorbell and the timer.

    A ``check_inbox`` control frame from canopy-web means Gmail just told the
    server that mailbox changed — that mailbox is checked NOW, bypassing the
    timer. Everything else runs on ``inbox_poll_seconds`` (300s), which is
    not the delivery mechanism but the AUDITOR: a message the
    timer finds is a message push failed to ring for, and the ``discovered_by``
    tag is what lets the server say so.

    Stamps are per mailbox, so a doorbell for eva never defers hal's timer — the
    quiet mailboxes are exactly where a silently-broken watch would hide.

    Best-effort — a failing inbox (auth expired) logs and is skipped, never
    crashes the loop. Paused agents are skipped so no new email turns are
    enqueued for them.

    WHICH mailboxes is the probe's answer (``mailbox_probe.effective_mailboxes``:
    what this box proved it can read, with runner.json entries as overrides), not
    a hand-kept map.
    """
    boxes = mailbox_probe.effective_mailboxes(cfg)
    if not boxes:
        return
    # An agent may have several readable mailboxes: each is read on the agent's tick.
    every = mailbox_probe.all_mailboxes(cfg)
    stamp = Path(cfg.state_path).with_name("inbox-last.json") if cfg.state_path else Path("inbox-last.json")
    try:
        stamps = json.loads(stamp.read_text())
        if not isinstance(stamps, dict):
            stamps = {}
    except (OSError, ValueError):
        stamps = {}

    rung = inbox_due.take_pending()
    now = now_fn()
    due_slugs = inbox_due.due(
        boxes, stamps, now=now, interval=cfg.inbox_poll_seconds, rung=rung
    )
    if not due_slugs:
        return
    rung_slugs = {
        slug for slug in due_slugs
        if any((b.get("account") or "").strip().lower() in rung for b in every.get(slug) or [])
    }

    from . import inbox as inbox_mod
    cap = getattr(cfg, "inbox_max_threads", 8)
    # Which alarm incidents already have an owner — the one piece of dedup state with no
    # server-side equivalent, so it has to survive the runner's own self-update restart.
    # Sibling of inbox-last.json / gmail-watch.json.
    alarm_state = (Path(cfg.state_path).with_name("alarm-incidents.json")
                   if cfg.state_path else Path("alarm-incidents.json"))
    for agent, box in ((a, b) for a in due_slugs for b in every.get(a) or [boxes[a]]):
        if paused and agent in paused:
            continue
        try:
            res = inbox_mod.check_inbox(
                client, agent, mailbox=box["account"], gog_client=box["client"],
                query=box.get("query", inbox_mod.DEFAULT_QUERY), max_threads=cap,
                discovered_by=inbox_due.discovered_by(agent, rung_slugs),
                alarm_state_path=alarm_state,
            )
            n_new, n_seen = len(res["new"]), len(res["seen"])
            n_skip = len(res.get("skipped", []))
            n_coal = len(res.get("coalesced", []))
            n_no_alarm = len(res.get("ok_without_alarm", []))
            n_auto = len(res.get("automated", []))
            n_arch = len(res.get("archived", []))
            # Log EVERY poll, not just ones that enqueue — otherwise a healthy poll that
            # finds nothing new is silent and you can't tell polling is happening at all.
            # `skipped` = unread threads whose newest message is the agent's own reply
            # (already had the last word), suppressed so a re-marked-unread thread can't
            # manufacture a turn with no new inbound.
            # `coalesced` = a CloudWatch `OK:` folded into its `ALARM:` turn (one incident,
            # one session). Logged rather than silent: suppressing a turn is exactly the
            # kind of behaviour that must be visible when someone asks why no turn fired.
            # `ok_without_alarm` = an `OK:` that recovers from something other than ALARM
            # (an alarm announcing its own creation, or a merely-dark metric) — there was
            # no incident to fold into, so it gets its own count for the same visibility
            # reason. Named for what it MEASURES, not for one cause: keying on `N/A -> OK`
            # alone would miss the `INSUFFICIENT_DATA -> OK` spelling.
            logger.info("inbox[%s]: %s — %d unread (%d NEW -> session, %d already tracked, "
                        "%d skipped: agent's own reply, %d coalesced: alarm OK: into its "
                        "ALARM:, %d OK: with no ALARM to recover from, %d archived by the "
                        "inbound-email table, %d archive failed so skipped unread)",
                        agent, "RUNG" if agent in rung_slugs else "polled",
                        n_new + n_seen + n_skip + n_coal + n_no_alarm + n_auto + n_arch,
                        n_new, n_seen, n_skip, n_coal, n_no_alarm, n_arch, n_auto)
            # The row per thread: "which rule did this?" is answerable from
            # the log without re-running the classifier.
            rows = res.get("rows") or {}
            for tid in res.get("new", []) + res.get("archived", []):
                logger.info("inbox[%s]: %s -> %s", agent, tid, rows.get(tid, "?"))
            for tid, err in (res.get("archive_errors") or {}).items():
                logger.warning("inbox[%s]: %s -> %s: archive failed, left unread: %s",
                               agent, tid, rows.get(tid, "?"), err)
        except Exception as exc:  # noqa: BLE001 — one bad inbox never kills the loop
            logger.warning("inbox check for %s failed: %s", agent, exc)
        finally:
            # Stamp per mailbox, and stamp even on failure: a mailbox whose auth
            # has expired would otherwise be retried every single tick, turning
            # one broken credential into a subprocess storm.
            stamps[agent] = now_fn()
    # The automatic replies canopy-web could not send for the mailboxes just
    # polled: it holds no client that can refresh a desktop
    # `canopy` token, and this box does. Same tick, same mailboxes, same pause.
    try:
        from . import admission_notices

        # One call per mailbox position: `deliver` takes one mailbox per agent.
        live = [a for a in due_slugs if not (paused and a in paused)]
        for i in range(max((len(every.get(a) or [boxes[a]]) for a in live), default=0)):
            layer = {a: (every.get(a) or [boxes[a]])[i] for a in live
                     if i < len(every.get(a) or [boxes[a]])}
            admission_notices.deliver(client, cfg.runner_id, layer, log=logger.info)
    except Exception as exc:  # noqa: BLE001 — a notice never costs the inbox tick
        logger.warning("admission notices: %s", exc)
    try:
        stamp.write_text(json.dumps(stamps))
    except OSError:
        pass


#: Failure records live under one reserved key inside gmail-watch.json, beside the
#: ``{address: expiry}`` entries. An address is always an email, so the namespace
#: cannot collide, and an older state file simply has no failures in it.
_FAILURES_KEY = "_failures"


def _watch_state_path(cfg: Config) -> Path:
    return (Path(cfg.state_path).with_name("gmail-watch.json")
            if cfg.state_path else Path("gmail-watch.json"))


def _load_watch_state(path: Path) -> dict:
    try:
        state = json.loads(path.read_text())
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def _save_watch_state(path: Path, state: dict, failures: dict) -> None:
    if failures:
        state[_FAILURES_KEY] = failures
    else:
        state.pop(_FAILURES_KEY, None)
    try:
        path.write_text(json.dumps(state))
    except OSError:
        pass


def _before(now: dt.datetime, stamp: str | None) -> bool:
    """True when `now` is still earlier than an ISO stamp we wrote earlier."""
    if not stamp:
        return False
    try:
        return now < dt.datetime.fromisoformat(stamp)
    except (TypeError, ValueError):
        return False


def _maybe_rearm_watches(cfg: Config, client: Client, now_fn=time.time, *,
                         now: dt.datetime | None = None) -> None:
    """Keep each mailbox's Gmail watch armed, and report the expiry.

    Rides the inbox tick because it needs nothing else, and re-arms 24h early
    against a 7-day ceiling — six chances to succeed before push actually lapses.
    NOT the delivery path: arming is a weekly registration call, while delivery is
    Gmail -> Pub/Sub -> canopy-web -> the check_inbox doorbell, in seconds.

    Off unless `gmail_watch_topic` is set, so a box with no Pub/Sub topic
    provisioned behaves exactly as before. Best-effort per mailbox: one failing
    mailbox (revoked grant, dead OAuth client) never raises into the tick.

    A failure does two things beyond logging: it BACKS OFF (state is left untouched,
    so the 24h window stays open and without a back-off the next tick would retry
    ~5s later — forever), and past the second attempt it TELLS the server the
    mailbox is unwatched. Waiting for `watch.expired` to make it loud would be a
    7-day lie: push is dead the moment the arm starts failing, and the row that
    eventually appeared would blame the clock rather than the credential.

    Arms the mailboxes this box can READ (the probe's map), never one it holds no
    token for — that arm could only fail.
    """
    boxes = mailbox_probe.effective_mailboxes(cfg)
    if not boxes:
        return
    from . import gmail_watch

    # Topics come from canopy-web (each workspace's InboundPushConfig), so a
    # tenant configures its topic once in the UI rather than by editing
    # runner.json on every box. The local `gmail_watch_topic` remains as a
    # fallback for a box running against a server that has no config yet.
    local_topic = getattr(cfg, "gmail_watch_topic", "") or ""
    try:
        # Topic-less rows are served too (they are the probe's candidates); only a
        # row WITH a topic is something to arm.
        served = {row.get("address", "").lower(): row.get("watch_topic", "")
                  for row in client.runner_mailboxes() if row.get("watch_topic")}
    except Exception as exc:  # noqa: BLE001 — a config read never breaks the tick
        logger.debug("runner-mailboxes fetch failed (%s); using local topic", exc)
        served = {}
    if not served and not local_topic:
        return

    state_path = _watch_state_path(cfg)
    state = _load_watch_state(state_path)
    failures = state.get(_FAILURES_KEY)
    if not isinstance(failures, dict):
        failures = {}

    now = now or dt.datetime.now(dt.UTC)
    changed = False
    every = mailbox_probe.all_mailboxes(cfg)
    for agent, box in ((a, b) for a, bs in every.items() for b in bs):
        address = box.get("account") or ""
        if not address:
            continue
        fail = failures.get(address) or {}
        # A failing arm waits out its backoff. Without this the 24h re-arm window
        # stays open and every tick retries — which is how one dead OAuth client
        # became 18,680 token requests and a 20MB log over 35 hours.
        if _before(now, fail.get("next_attempt")):
            continue
        try:
            prev = dt.datetime.fromisoformat(state[address]) if state.get(address) else None
        except (TypeError, ValueError):
            prev = None
        # A mailbox already in failure re-attempts on the backoff clock, not the
        # expiry clock: its last good expiry can still be days out while the watch
        # it needs NEXT is the one that cannot be armed.
        if not fail and not gmail_watch.due(prev, now=now):
            continue
        topic = served.get(address.lower(), "") or local_topic
        if not topic:
            continue
        try:
            expires = gmail_watch.arm(address, box.get("client") or "canopy", topic)
        except Exception as exc:  # noqa: BLE001 — one mailbox never breaks the tick
            failures[address] = _note_failure(client, address, exc, fail, now=now)
            changed = True
            continue
        state[address] = expires.isoformat()
        was_failing = failures.pop(address, None)
        changed = True
        logger.info("gmail watch armed for %s -> expires %s", address, expires.isoformat())
        if was_failing:
            logger.info("gmail watch recovered for %s after %s failed attempt(s)",
                        address, was_failing.get("consecutive"))
        try:
            client.report_watch(address, expires)
        except Exception as exc:  # noqa: BLE001 — reporting is not the arming
            logger.warning("gmail watch report failed for %s: %s", address, exc)
    if changed:
        _save_watch_state(state_path, state, failures)


def _note_failure(client: Client, address: str, exc: Exception, fail: dict, *,
                  now: dt.datetime) -> dict:
    """Record a failed arm, back off, and tell the server once it looks real.

    Reporting is deliberately not on the first failure: a blip costs nothing (six
    days of slack remain before push lapses) and an error someone has to clear is
    not free. It is also not on every retry — the server coalesces by mailbox, but
    a report that says the same thing twice is still noise on the wire.
    """
    from . import gmail_watch

    consecutive = int(fail.get("consecutive") or 0) + 1
    error = str(exc)[:500]
    # "Already said this" is error-sensitive: a mailbox whose failure CHANGES
    # (dead client -> revoked grant) is telling you something new.
    already = bool(fail.get("reported")) and error == (fail.get("error") or "")
    report = consecutive >= gmail_watch.REPORT_AFTER_FAILURES and not already
    nxt = gmail_watch.backoff_until(consecutive, now=now)
    logger.warning("gmail watch re-arm failed for %s (attempt %d): %s — next try %s",
                   address, consecutive, error, nxt.isoformat())
    noted = {"consecutive": consecutive, "next_attempt": nxt.isoformat(),
             "error": error, "reported": already or report}
    if report:
        try:
            # A null expiry is the wire's way of saying "this mailbox has no
            # watch" — the server accepts it.
            client.report_watch(address, None, error=error)
            logger.warning("reported to canopy-web: %s is NOT being watched", address)
        except Exception as rexc:  # noqa: BLE001 — reporting is not the arming
            logger.warning("gmail watch failure report failed for %s: %s", address, rexc)
            noted["reported"] = False
    return noted


def _clear_watch_failures(cfg: Config, client: Client) -> None:
    """Resolve any outstanding "cannot arm" reports. Called when the runner parks.

    A paused runner is not a broken one, and the whole point of pausing is that
    nobody gets paged for it. The global pause returns from ``run_once`` ABOVE the
    re-arm, so a parked box already raises no NEW failures; this retracts the ones
    it raised before it was parked.

    Local state is dropped along with the report, so resuming re-discovers the
    failure and reports it again rather than staying quiet about a mailbox that is
    still broken. Driven by the state file alone — the mailboxes it names are the
    ones that failed, whether or not they are still in the probe's map.
    """
    state_path = _watch_state_path(cfg)
    state = _load_watch_state(state_path)
    failures = state.get(_FAILURES_KEY)
    if not isinstance(failures, dict) or not failures:
        return
    for address, fail in list(failures.items()):
        if fail.get("reported"):
            try:
                client.report_watch(address, None, error="")
            except Exception as exc:  # noqa: BLE001 — never break the pause path
                logger.warning("gmail watch clear failed for %s: %s", address, exc)
                continue
        failures.pop(address, None)
        logger.info("gmail watch failure for %s cleared — runner is paused", address)
    _save_watch_state(state_path, state, failures)


def _mark_in_flight(cfg: Config, *, extra: int = 0) -> None:
    """Publish how much work this runner is carrying, for the auto-updater.

    Chat turns are bridged ACROSS ticks (chat_bridge.IN_FLIGHT), and desktop and
    claude-cli turns run on threads of this process (desktop.in_flight), so the count is
    not derivable from anything the updater can see from outside the process —
    hence a marker file rather than, say, asking the server which turns it thinks
    are executing (that answer lags, and is wrong in exactly the crash cases)."""
    from . import update as update_mod

    update_mod.mark_busy(cfg, len(_active_turn_ids()) + extra)


def _claim_and_execute(cfg: Config, client: Client, paused: set) -> str:
    """Claim at most one eligible turn and route it to an emdash session. The shared
    core of both the loop's iteration and the single-turn primitive, so they can't
    drift. Returns reused:/created:/failed:<id> or "idle" when nothing is queued."""
    from . import execute, readiness

    try:
        turn = client.claim(cfg.runner_id, paused_agents=sorted(paused))
    except ClientError as exc:
        logger.warning("claim failed: %s", exc)
        return "idle"
    if turn is None:
        return "idle"
    # WHO and WHAT this turn came from, before anything else is done with it — the
    # line that lets the runner log answer "what started this session?".
    from . import whois

    logger.info(whois.claim_line(turn))
    # Hold the in-flight marker across the WHOLE claim→execute window, not just the
    # per-tick count: the auto-updater restarts this daemon, and an agent turn is
    # routed synchronously inside this call. Restarting here would leave the turn
    # EXECUTING with nothing to finish it, waiting out the lease sweep.
    _mark_in_flight(cfg, extra=1)
    try:
        return execute.execute_turn(
            cfg, client, cfg.runner_id, turn,
            cancel_check=lambda tid: tid in CANCELLED_TURNS,
        )
    except Exception as exc:  # noqa: BLE001 — one turn must never kill the loop
        logger.exception("execute_turn crashed for %s", turn.get("id"))
        note = f"runner execute crashed: {exc}"
        readiness.mark_failed(cfg, note)
        # A crash AFTER the session was created names it: the prompt is in there, and
        # a failure with no session key is requeued as a non-attempt — a second
        # session doing the same work (execute._CREATED_TURNS).
        task = execute.created_task(turn["id"])
        try:
            if task:
                client.finish(turn["id"], note=note, status="failed", emdash_task_id=task)
            else:
                client.fail_turn(turn["id"], note)
        except ClientError:
            pass
        return f"failed:{turn.get('id')}"
    finally:
        # Evict once the turn is done, regardless of outcome — CANCELLED_TURNS is a
        # transient "stop now" signal, not a durable per-turn record; leaving an id in
        # it forever would wrongly mark any FUTURE turn that reused the same id (turn
        # ids aren't reused today, but leaking membership is a latent footgun either
        # way — and it just keeps a module-level set growing unbounded for the life
        # of the process).
        #
        # UNLESS a chat bridge now owns the turn. `cancel` arrives on the wake-listener
        # THREAD while this one is still inside execute_turn, and that window is long:
        # the CDP send, plus `_wait_for_transcript` — up to 45 SECONDS for a freshly
        # created session. An id added during it was read by nobody (execute_chat_turn
        # hands off without consulting it) and then wiped right here, so the pump never
        # saw the stop, the agent ran the whole turn, and the server's DONE ->
        # CANCELLED backstop labelled the finished turn "cancelled" anyway. Press stop
        # in that window and it looked like it worked; nothing had been interrupted.
        if turn["id"] not in chat_bridge.IN_FLIGHT:
            CANCELLED_TURNS.discard(turn["id"])
        _mark_in_flight(cfg)


def run_once(cfg: Config, client: Client) -> str:
    """One loop iteration: preflight emdash's CDP health → heartbeat (with macOS host, for
    reuse ownership) → pump in-flight chat replies → claim one turn → route it to an
    emdash session (reuse or create). Agent/project turns finish synchronously (the
    runner owns the routing lifecycle; work continues in the visible session); a chat
    turn is registered with the pump and finishes on a later tick, when its transcript
    says the agent handed the floor back.

    Self-heal: the runner CONNECTS to emdash, it never launches it, so a closed/crashed
    emdash (or one launched without --remote-debugging-port) can't run work. If we claimed
    anyway, execute would hit the CDP-connect failure and fail the turn — and a failed turn
    is NOT auto-re-claimed, so one outage would burn a turn per hit agent. So we PREFLIGHT: an unhealthy CDP skips the claim for this tick,
    leaving queued turns queued to auto-drain when emdash returns. Inbox polling
    still runs (inbound work keeps ENQUEUING); only the claim is gated."""
    from . import readiness
    from .cdp_control import cdp_healthy, host_id

    global _cdp_down_ticks, _cdp_down_signalled
    now = time.monotonic()
    # A claude-cli box runs Claude itself: emdash being down costs it nothing.
    healthy = not desktop.needs_emdash() or cdp_healthy(port=cfg.cdp_port)
    host = host_id()
    if healthy:
        if _cdp_down_signalled:
            logger.info("emdash CDP healthy again on :%s — resuming claims after %d down tick(s)",
                        cfg.cdp_port, _cdp_down_ticks)
        _reset_cdp_health_state()
        _ready, _rnote = readiness.compute(cfg)
        # Report in-flight chat turns so the server renews their lease: a bridged
        # turn now outlives the tick that started it, and an unrenewed lease is swept.
        # Report the repos this box can drive alongside readiness — same question
        # ("what can this runner do right now"), same tick. The degraded and paused
        # heartbeats below deliberately omit it: omission is a no-op server-side,
        # and a runner that isn't claiming has no use for a refreshed list.
        active, projects = _leased_turn_ids(client), sessions.reported_projects(cfg)
        readable, health = mailbox_probe.readable(), _laptop_health(cfg)
        key = ("healthy", _ready, _rnote, tuple(sorted(active)), _frozen(projects),
               _frozen(readable),
               _frozen_health(health))
        me, fresh = _send_beat(cfg, client, key, now, active, host=host, ready=_ready,
                               ready_note=_rnote, projects=projects,
                               mailboxes_readable=readable, health=health)
    else:
        _cdp_down_ticks += 1
        # A degraded heartbeat — the machine-readable surface signal the control plane +
        # menu-bar app read ("alive but can't execute") — at once on the transition and
        # then on the heartbeat cadence, like a healthy one.
        # It carries `health` too: a refresh and the canopy CLI's own update run with CDP
        # down, and unreported the server keeps the old version and asks again for a
        # refresh that already finished.
        active, readable = _leased_turn_ids(client), mailbox_probe.readable()
        health = _laptop_health(cfg)
        key = ("degraded", tuple(sorted(active)), _frozen(readable), _frozen_health(health))
        me, fresh = _send_beat(cfg, client, key, now, active, degraded=True,
                               note=f"emdash CDP unreachable on :{cfg.cdp_port} — not claiming",
                               host=host, ready=False,
                               ready_note=f"emdash CDP unreachable on :{cfg.cdp_port}",
                               # The inbox still runs with CDP down, so what this box
                               # can read is still what the doorbell should know.
                               mailboxes_readable=readable, health=health)
        # ...and ONE loud WARNING after sustained downtime (not per tick), for the human log.
        if _cdp_down_ticks >= CDP_DOWN_SIGNAL_TICKS and not _cdp_down_signalled:
            logger.warning(
                "emdash CDP unreachable on 127.0.0.1:%s for %d consecutive ticks — SKIPPING "
                "the claim so queued turns wait instead of failing. Launch emdash with "
                "--remote-debugging-port=%s; the backlog auto-drains when it returns.",
                cfg.cdp_port, _cdp_down_ticks, cfg.cdp_port)
            _cdp_down_signalled = True

    # The stops this box owes ride the heartbeat reply too — the durable copy of
    # the `cancel` frame, which a socket that was reconnecting never delivered.
    # Same set the frame feeds, so the executor/bridge acts on it the same way.
    # Only from a fresh reply: a reused one's stops were taken when it arrived.
    if fresh:
        honour_stops(me)

    # The session runtime canopy-web wants (Supervisor → this runner → Session
    # runtime) rides the heartbeat response; adopting it here is the whole flip.
    desktop.observe(me)

    # Marked private on canopy-web: write this machine's private-runner registration,
    # so direct sessions here are recorded without `canopy private-runner register`.
    _step("private runner", lambda: private_runner.observe(me, base_url=cfg.base_url))

    # Refresh on the runner's page: update this account's plugins and the canopy CLI
    # in the background; the next heartbeat reports when it finished. See refresh.
    _step("refresh", refresh.observe, me)

    # "Add a repo" on canopy-web: clone it here and make it an emdash project, so
    # this box's next report carries it and routing stops skipping it for that
    # agent. The emdash step waits for a healthy CDP; the clone does not. See
    # add_project.
    _step("add projects", add_project.observe, me, cfg, client, healthy=healthy)

    # Before the reports: an in-flight reply is the freshest thing on this box, and
    # finishing a turn here frees the session for the next message. Runs even while
    # CDP is down — the transcript keeps growing whether or not we can drive emdash.
    _step("hooks report", hooks.maybe_report_hooks)
    # The hook config is shared by the whole account and written by anything that
    # starts a listener, so it can be pointed away from us after startup. Checked
    # every tick rather than on the report's cadence: the report is gated on hooks
    # ARRIVING, which is the very thing a drifted config stops.
    _step("hook config", hooks.ensure_hook_config)
    _step("kept finishes", getattr(client, "retry_finishes", lambda: None))
    _step("chat pump", chat_pump.pump_chat_bridges, cfg, client)
    # Before the session report, so a session stopped this tick is reported idle
    # rather than working — otherwise the very next report re-asserts `working`
    # over the interrupt and the web shows the stop undoing itself.
    _step("session interrupts", session_interrupt.drain, cfg, client, cfg.runner_id)

    # THE CLAIM COMES BEFORE THE REPORTING SWEEP. Every step in `_report_sweep` is a
    # canopy-web round trip. On a healthy link that is milliseconds; on a bad one each
    # call can take its full 10s timeout plus retries, so run ahead of the claim they
    # would leave a human's message queued behind five status reports every tick.
    # The sweep reports state; nothing in it gates the claim, so it runs after it.
    try:
        return _decide_and_claim(cfg, client, me, healthy)
    finally:
        _report_sweep(cfg, client)


def _active_turn_ids() -> list[str]:
    """Every turn this box is still carrying, for lease renewal: bridged emdash
    chat replies, and desktop turns still being followed (desktop.py)."""
    return sorted(set(chat_bridge.IN_FLIGHT) | set(desktop.in_flight()))


def _leased_turn_ids(client) -> list[str]:
    """What the heartbeat renews the lease of: those, and turns that ended here whose finish
    canopy-web has yet to take. Those are on disk, so they do not hold a restart up."""
    return sorted({*_active_turn_ids(), *getattr(client, "unfinished_ids", list)()})


def _step(name: str, fn, *args, **kwargs) -> None:
    """Run one tick step that must not take the claim down with it. A step that
    raised would crash the whole `run_once`, and a crashed tick claims nothing — on a
    flaky link that is a run of claim-less ticks."""
    try:
        fn(*args, **kwargs)
    except Exception:  # noqa: BLE001 — a status step must never block the claim
        logger.warning("tick step '%s' failed; continuing", name, exc_info=True)


def _report_sweep(cfg: Config, client: Client) -> None:
    """Status reporting that no claim depends on — see the note in `run_once`."""
    # First: a reply that came back while this tick claimed and delivered leaves
    # now, not after five status reports.
    _step("chat pump (fast)", chat_pump.pump_chat_bridges, cfg, client, fast=True)
    from . import execute

    # Before the report: a created session whose link has not landed yet would be
    # filed as a session of its own.
    _step("deferred records", execute.retry_unrecorded, cfg, client)
    _step("session report", sessions.maybe_report_sessions, cfg, client)
    # The drains below read the newest `/sync` answer when canopy-web serves it
    # (Client.sync_*), and their own routes when it does not.
    _step("sync", _sync_now, cfg, client)
    _step("stream sync", streams.sync_session_streams, cfg, client)
    _step("menu answers", streams.drain_menu_answers, cfg, client)
    _step("closes", streams.drain_closes, cfg, client)
    # Tasks waiting for this computer: its owner is asked in a dialog. See computer_tasks.
    _step("computer tasks", computer_tasks.observe, client, cfg.runner_id)
    # The durable record of a stop, for one whose frame never arrived; the Escape
    # is the "session interrupts" step's, ahead of the next session report.
    _step("session interrupt records", session_interrupt.pull, cfg, client, cfg.runner_id)
    # A transfer off this box: pack the session's work, close its task once the
    # target has it (transfer.py). Here, above the pause gate, like closes.
    _step("handoffs", transfer.drain, cfg, client)
    _step("backfills", streams.drain_backfills, cfg, client)
    _step("usage report", usage_report.maybe_report, cfg, client)
    _step("slash commands", slash_commands.maybe_report,
          lambda commands: client.put_slash_commands(cfg.runner_id, commands))


def _decide_and_claim(cfg: Config, client: Client, me, healthy: bool) -> str:
    # THE PAUSE. One state, settable from either end: reconcile the local sentinel
    # with the server's `paused` (read off the heartbeat response we just got), and
    # obey whatever is in force.
    #
    # Gating HERE, above the inbox trigger, is the point. The server already
    # refuses to hand a paused runner any turn, so routing is safe without us —
    # but the inbox ENQUEUES turns rather than executing them, so a runner that
    # kept polling while parked would build a backlog it cannot touch and then
    # stampede the instant it resumes.
    #
    # A pause stops STARTING work, it never abandons work already running: the chat
    # pump runs above it, and `_report_sweep` runs in `run_once`'s `finally`, so both
    # keep going while parked.
    in_force = reconcile_pause(cfg, client, bool((me or {}).get("paused")))
    if me is _beat["reply"]:
        # The reply is reused until the next beat: carry a pause this tick pushed
        # up, or the next tick would read the old `paused` as the server's word
        # and undo it.
        me["paused"] = in_force
    if in_force:
        # Parked on purpose is not broken. The re-arm below never runs while
        # paused, so no NEW watch failure can be raised; retract any this box
        # raised before it was parked so canopy-web shows a quiet runner rather
        # than a red one nobody is going to act on.
        _clear_watch_failures(cfg, client)
        return "paused"

    paused = _paused_agents(cfg)
    # Which mailboxes this box can read: at startup, then every
    # `mailbox_probe_seconds`. Ahead of the inbox so the very first tick already
    # reads what it found; the readable list rides the NEXT heartbeat.
    _step("mailbox probe", mailbox_probe.maybe_probe, cfg, client)
    # A mailbox canopy serves this box that it cannot read, or a new token canopy rang
    # about: take the agent's token from canopy (`canopy agent bootstrap`), in the
    # background, then probe again. A hand-made sign-in on this laptop is never the
    # only copy (cred_sync).
    _step("agent tokens", cred_sync.maybe_sync, cfg, mailbox_probe.candidates(),
          mailbox_probe.readable(), on_done=mailbox_probe.probe_soon)
    # Inbound triggers run whether or not CDP is up, so inbound work still ENQUEUES while
    # emdash is down (it just waits, queued, until emdash is back). Only the claim is gated.
    _step("inboxes", _maybe_check_inboxes, cfg, client, paused=paused)
    # Keep the Gmail watches armed so push keeps being DELIVERED. Rides the same
    # tick; a no-op unless a topic is configured, and internally throttled to the
    # 24h-before-expiry window rather than firing every cycle.
    _step("gmail watches", _maybe_rearm_watches, cfg, client)
    # Fleet-audit review ingestion was removed when Ada moved to Items: approving
    # an Item dispatches its work server-side (in the decide transaction), so there
    # is no resolved review for the runner to poll. DDD findings reviews are applied
    # by the DDD orchestrator, never here.
    # Schedules are canopy-web's: its own clock fires every due slot
    # (apps/harness/schedule_clock.py) and the turn arrives through the claim.
    if not healthy:
        return "cdp_down"  # nothing claimed -> nothing burned; queued turns stay queued
    from . import readiness

    if readiness.is_signed_out(cfg) and readiness.compute(cfg)[0] is False:
        # Claude's login is gone: a claimed turn would only get the CLI's "Not
        # logged in" back. The server refuses this box too (`Runner.signed_out`),
        # but only once a heartbeat has carried the mark; this closes the gap.
        return "signed_out"
    from . import update as update_mod

    if update_mod.HOLD.check(cfg, len(_active_turn_ids())):
        # A newer runner waits for an idle moment this busy box never has: take nothing
        # new until what is in flight ends. Queued turns stay queued; always bounded.
        return "updating"
    now = time.monotonic()
    if not _claim_due(client, now):
        return "idle"
    _claim.update(at=now, wakes=int(getattr(_control, "wakes", 0) or 0))
    result = _claim_and_execute(cfg, client, paused)
    _claim["last"] = result
    return result


def drain_one(cfg: Config, client: Client) -> str:
    """Take exactly ONE queued turn, then exit — the "take a single turn" primitive.

    Unlike --once (a full loop iteration), this does NOT poll the inbox, so it can only run a turn that is ALREADY queued (dispatch one from the
    composer/API first); it never enqueues or spawns work you didn't ask for. It also
    runs while the daemon is paused — the global PAUSED sentinel gates main()'s loop, not
    this — so you can take one turn with the fleet otherwise off. Per-agent pauses ARE
    honoured (the claim skips a paused agent's turns)."""
    from . import readiness
    from .cdp_control import cdp_healthy, host_id

    # Same self-heal as the loop: claiming with emdash down would immediately fail (=burn)
    # the turn. Refuse instead — the caller re-runs once emdash is back on its debug port.
    if desktop.needs_emdash() and not cdp_healthy(port=cfg.cdp_port):
        logger.warning("emdash CDP unreachable on :%s — refusing to claim a turn (it would "
                       "immediately fail). Launch emdash with --remote-debugging-port=%s.",
                       cfg.cdp_port, cfg.cdp_port)
        client.heartbeat(cfg.runner_id, [], degraded=True,
                         note=f"emdash CDP unreachable on :{cfg.cdp_port}", host=host_id(),
                         ready=False, ready_note=f"emdash CDP unreachable on :{cfg.cdp_port}")
        return "cdp_down"
    _ready, _rnote = readiness.compute(cfg)
    # Report here too: this path claims, and claiming against a stale project list
    # is exactly the failure this reporting exists to remove.
    client.heartbeat(cfg.runner_id, [], host=host_id(), ready=_ready, ready_note=_rnote,
                     projects=sessions.reported_projects(cfg))
    action = _claim_and_execute(cfg, client, _paused_agents(cfg))
    chat_pump.drain_chat_bridges(cfg, client)  # one-shot: pump the reply out before exiting
    return action


def verify_emdash(cfg_path: Path) -> int:
    """Read-only check that canopy's four emdash assumptions still hold. Exit 0 =
    intact; 1 = something drifted (each one named); 2 = the DB itself couldn't be read.

    Run it after an emdash update. It started life as the schema check alone, because
    that was the one emdash assumption believed to fail SILENTLY: task_state() and
    list_open_sessions() swallow sqlite errors (a read failure must never be mistaken
    for "session gone"), so a renamed column doesn't crash — it quietly degrades the
    runner into spawning duplicate sessions and blanking the supervisor, with nothing
    in the log.

    emdash 1.2 showed that reasoning was half right. The schema check did its job and
    named `conversations.last_interacted_at` the moment it went. But the same release
    also changed the WORKTREE LAYOUT, and that assumption is quieter still: a path we
    can no longer derive returns None, and every caller treats None as "no transcript
    yet" — so a session streams nothing and backfills nothing, indefinitely, with no
    error anywhere. Nothing was watching that, so this now checks it, along with the
    DOM contracts and the version itself. See `upgrade_check`.
    """
    from . import upgrade_check

    raw = json.loads(Path(cfg_path).read_text())
    db = raw.get("emdash_db")
    if not db:
        print(f"✗ no 'emdash_db' in {cfg_path}"); return 2
    port = int(raw.get("cdp_port") or 9222)

    checks, code = upgrade_check.run(
        db, port=port, home=Path.home(), claude_home=Path.home() / ".claude" / "projects"
    )
    print("emdash upgrade check" + (" — OK" if code == 0 else " — ATTENTION"))
    print(upgrade_check.render(checks))
    return code


def update_check(cfg_path: Path) -> int:
    """Print `<status> <expected_sha>` for install-runner.sh --if-stale.

    One line, machine-first, so the shell can branch without parsing prose.
    Always exits 0: this runs on a timer, and a non-zero exit for the ordinary
    "nothing to do" case would make launchd's log a wall of false failures."""
    from . import update as update_mod

    cfg = Config.load(cfg_path)
    client = Client(cfg.base_url, RunnerCredential.for_config(cfg))
    status, expected, why = update_mod.check(cfg, client)
    update_mod.record(cfg, status, expected, installed=provenance.code_sha(), detail=why)
    print(f"{status} {expected or '-'}")
    return 0


def install_sidecar() -> int:
    """Provision the CDP sidecar's node deps. Exit code, for the CLI."""
    from . import cdp_control as cdp
    if cdp.sidecar_deps_installed():
        print(f"✓ CDP sidecar deps already present at {cdp.SIDECAR.parent}")
        return 0
    try:
        cdp.ensure_sidecar_deps()
    except cdp.CDPError as exc:
        print(f"✗ {exc}")
        return 1
    print(f"✓ installed CDP sidecar deps at {cdp.SIDECAR.parent}")
    return 0


def _provision_sidecar_or_warn() -> None:
    """Startup provisioning: a freshly installed runner has the sidecar but not its
    node_modules. WARN rather than exit — launchd's KeepAlive would turn a fatal
    startup into a restart loop, and a runner that can still heartbeat (reporting
    itself not-ready once CDP fails) is far more debuggable than one that flaps."""
    from . import cdp_control as cdp
    if cdp.sidecar_deps_installed():
        return
    logger.info("CDP sidecar deps missing at %s — installing (first run after an "
                "install; this takes a moment)", cdp.SIDECAR.parent)
    try:
        cdp.ensure_sidecar_deps()
        logger.info("CDP sidecar deps installed.")
    except cdp.CDPError as exc:
        logger.warning("could not install CDP sidecar deps: %s — turns needing emdash will "
                       "fail until `canopy-runner install-sidecar` succeeds", exc)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="canopy runner (emdash adapter)")
    # `--version` prints what the heartbeat reports, so "which runner is this box
    # actually on?" is answerable at the shell without reading the supervisor.
    parser.add_argument("--version", action="version",
                        version=f"canopy-runner {__version__} (rev {provenance.code_sha()[:12] or 'unknown'})")
    # Top-level --config/--once keep the bare invocation (no subcommand) working —
    # the launchd plist invokes `-m canopy_runner.main --config ...` with no
    # subcommand, and that must keep behaving like `run`.
    parser.add_argument("--config", help="path to runner.json")
    parser.add_argument("--once", action="store_true", help="single iteration (for cron/tests)")
    parser.add_argument("--drain-one", action="store_true",
                        help="claim + run exactly ONE queued turn, then exit (no inbox poll; "
                             "runs even while paused)")
    parser.add_argument("--log-file", default="", help=argparse.SUPPRESS)

    subparsers = parser.add_subparsers(dest="command")

    run_parser = subparsers.add_parser("run", help="run the main loop (default)")
    run_parser.add_argument("--config", required=True)
    run_parser.add_argument("--once", action="store_true", help="single iteration (for cron/tests)")
    run_parser.add_argument("--drain-one", action="store_true",
                            help="claim + run exactly ONE queued turn, then exit")
    run_parser.add_argument("--log-file", default="",
                            help="write the log (and stdout/stderr) to this file instead of "
                                 "the console — the Windows task runs pythonw.exe, which has "
                                 "no console")

    update_parser = subparsers.add_parser(
        "update-check",
        help="print '<current|stale|busy|unknown> <expected_sha>' — whether this box "
             "should install a newer runner right now (read-only; never heartbeats)",
    )
    update_parser.add_argument("--config", required=True)

    subparsers.add_parser(
        "install-sidecar",
        help="install the CDP sidecar's node deps next to the installed sidecar "
             "(idempotent; run after every `uv tool install` of this package)",
    )

    verify_parser = subparsers.add_parser(
        "verify-emdash",
        help="read-only check that canopy's emdash assumptions still hold — DB "
             "columns, worktree layout, DOM contracts, version (run after an "
             "emdash update)",
    )
    verify_parser.add_argument("--config", required=True)

    runtime_parser = subparsers.add_parser(
        "runtime",
        help="show or set where this runner opens NEW sessions: emdash, claude-desktop or "
             "claude-cli (the runner runs Claude headless; open a session in the Claude app "
             "from its resume picker) "
             "(the same switch as canopy-web → Supervisor → this runner → Session runtime; "
             "takes effect on the next heartbeat, no restart; live sessions stay put)",
    )
    runtime_parser.add_argument("action", nargs="?", choices=["show", "set"], default="show")
    runtime_parser.add_argument("engine", nargs="?", choices=list(desktop.RUNTIMES))
    runtime_parser.add_argument("--config", default=str(Path.home() / ".canopy" / "runner.json"))

    projects_parser = subparsers.add_parser(
        "projects",
        help="list, add or remove the repos this box drives itself (runner.json "
             "project_paths) — for the claude-cli and claude-desktop runtimes, and the "
             "whole list on a box with no emdash. The running daemon reports the change "
             "on its next tick",
    )
    projects_parser.add_argument("action", nargs="?", choices=["list", "add", "remove"],
                                 default="list")
    projects_parser.add_argument("name", nargs="?", help="the project's name on canopy-web")
    projects_parser.add_argument("path", nargs="?", help="add: the repo's checkout")
    projects_parser.add_argument("--config", default=str(Path.home() / ".canopy" / "runner.json"))

    close_parser = subparsers.add_parser(
        "close-sessions",
        help="close this box's open sessions (deletes the emdash tasks, as a close from "
             "the phone does; transcripts and canopy's record are kept). --list shows "
             "the open sessions per project; --project closes one project's; --all "
             "closes every one",
    )
    close_parser.add_argument("--config", default=str(Path.home() / ".canopy" / "runner.json"))
    close_scope = close_parser.add_mutually_exclusive_group(required=True)
    close_scope.add_argument("--list", action="store_true",
                             help="print the open sessions per project; close nothing")
    close_scope.add_argument("--project", help="close every open session of this project")
    close_scope.add_argument("--all", action="store_true", help="close every open session")
    close_parser.add_argument("--json", action="store_true", help="machine-readable output")

    # Declared here rather than by local_apps, so the daemon, which builds this parser
    # too, never imports app code.
    app_parser = subparsers.add_parser(
        "app",
        help="unreleased: list, check, start, stop and build user apps, the small "
             "programs a person runs on this computer. The daemon never starts one",
    )
    app_parser.add_argument("--config", default=str(Path.home() / ".canopy" / "runner.json"))
    app_commands = app_parser.add_subparsers(dest="app_command", required=True)
    app_list = app_commands.add_parser("list", help="the apps installed on this computer")
    app_list.add_argument("--json", action="store_true")
    app_check = app_commands.add_parser("check", help="run an app's checks")
    app_check.add_argument("key")
    app_check.add_argument("--json", action="store_true")
    app_start = app_commands.add_parser("start", help="check, then start an app")
    app_start.add_argument("key")
    app_start.add_argument("--accept-notice", action="store_true",
                           help="the person has read the app's notice")
    app_status = app_commands.add_parser("status", help="what is running (never uses the network)")
    app_status.add_argument("key", nargs="?")
    app_status.add_argument("--json", action="store_true")
    app_stop = app_commands.add_parser("stop", help="stop an app (never uses the network)")
    app_stop.add_argument("key", nargs="?")
    app_stop.add_argument("--all", action="store_true", help="stop every running app")
    app_end = app_commands.add_parser(
        "end", help="end the meeting an app is recording and keep it (never uses the network)")
    app_end.add_argument("key")
    app_pack = app_commands.add_parser("pack", help="write a folder's deterministic package")
    app_pack.add_argument("folder")
    app_pack.add_argument("--out", default="")
    app_submit = app_commands.add_parser(
        "submit", help="submit a folder for review; needs CANOPY_WEB_PAT, not the runner's token")
    app_submit.add_argument("folder")
    app_submit.add_argument("--note", default="")
    app_submit.add_argument("--workspace", default="",
                            help="the workspace it's submitted from; needed if you're in more than one")
    app_dev = app_commands.add_parser(
        "dev-install", help="run a folder from disk, unpublished; nothing it calls leaves this computer")
    app_dev.add_argument("folder")
    app_dev.add_argument("--set", action="append", default=[], metavar="NAME=VALUE",
                         help="a setting value (a dev run has no store to configure it)")
    app_remove = app_commands.add_parser("remove", help="remove an app's files from this computer")
    app_remove.add_argument("key")

    pair_parser = subparsers.add_parser(
        "pair",
        help="set this macOS account up as a runner: pair with canopy-web (once — a "
             "config naming a live runner is left alone), pick free CDP/hook ports, "
             "write runner.json, build the Emdash CDP launcher. install-runner.sh "
             "runs this for you on a box with no config",
    )
    pair_parser.add_argument("--config", default=str(Path.home() / ".canopy" / "runner.json"))
    pair_parser.add_argument("--workspace", default="",
                             help="workspace slug; required if you belong to several")
    pair_parser.add_argument("--name", default="",
                             help="runner name (default: <macos-user>-mbp-cdp)")
    pair_parser.add_argument("--agents", default="",
                             help="comma list (default: what your other runners serve)")
    pair_parser.add_argument("--cdp-port", type=int, default=0, help="default: first free from 9222")
    pair_parser.add_argument("--hook-port", type=int, default=0, help="default: first free from 8787")
    pair_parser.add_argument("--runner-id", default="",
                             help="adopt this existing runner instead of pairing a new one")
    pair_parser.add_argument("--base-url", default="", help="canopy-web base url")
    pair_parser.add_argument("--no-launcher", action="store_true",
                             help="don't build ~/Applications/Emdash CDP.app")
    pair_parser.add_argument("--dry-run", action="store_true",
                             help="print the plan; pair nothing, write nothing")
    pair_parser.add_argument("--browser", action="store_true",
                             help="pair from your browser with this computer's device key — "
                                  "no PAT (what the downloadable installer uses)")
    pair_parser.add_argument("--allow-software", action="store_true",
                             help="--browser: allow a software device key where a hardware one "
                                  "cannot be made (a Mac without the canopy-device-key helper)")

    setup_parser = subparsers.add_parser(
        "setup",
        help="what the Canopy Runner installer runs: pair from the browser if this computer "
             "is not paired yet, then start the runner, its auto-updater and (macOS) the "
             "menu-bar app as background jobs pointing at this app. Idempotent",
    )
    setup_parser.add_argument("--config", default=str(Path.home() / ".canopy" / "runner.json"))
    setup_parser.add_argument("--no-pair", action="store_true",
                              help="never pair; only (re)install the background jobs")
    setup_parser.add_argument("--base-url", default="", help="canopy-web base url")
    setup_parser.add_argument("--allow-software", action="store_true",
                              help="allow a software device key (see pair --allow-software)")

    self_update_parser = subparsers.add_parser(
        "self-update",
        help="the installed app's updater: print '<current|stale|busy|unknown> <sha>' and, "
             "with --if-stale, download, verify and install the build canopy-web names",
    )
    self_update_parser.add_argument("--config", default=str(Path.home() / ".canopy" / "runner.json"))
    self_update_parser.add_argument("--if-stale", action="store_true",
                                    help="install when stale (what the updater job runs)")
    self_update_parser.add_argument("--platform", default="",
                                    help="release platform (default: this bundle's)")
    self_update_parser.add_argument("--log-file", default="",
                                    help="write output to this file (pythonw has no console)")

    return parser


def runtime_cmd(args) -> int:
    """`canopy-runner runtime [show | set emdash|claude-desktop|claude-cli]`.

    Reads/writes the ONE switch canopy-web holds for this runner (the same one its
    Supervisor toggle flips), with this runner's own credential. Nothing local is
    written: the daemon adopts the value off its next heartbeat, within seconds,
    and only NEW sessions follow it."""
    cfg = Config.load(Path(args.config))
    client = Client(cfg.base_url, RunnerCredential.for_config(cfg))
    if args.action == "set":
        if not args.engine:
            print("usage: canopy-runner runtime set emdash|claude-desktop|claude-cli", file=sys.stderr)
            return 2
        if args.engine == desktop.CLAUDE_CLI:
            from canopy_acp import ADAPTER_PACKAGE

            from . import headless

            print("checking the ACP adapter (installs it under ~/.canopy/acp if missing)…")
            if not headless.ensure_adapter():
                print(f"could not install {ADAPTER_PACKAGE}; the runtime was not changed",
                      file=sys.stderr)
                return 1
        row = client.set_engine(cfg.runner_id, args.engine)
        print(f"{row.get('name', cfg.runner_id)}: new sessions now open in "
              f"{row.get('engine', args.engine)} (live sessions stay where they are)")
        return 0
    # The app's gate is read from this Mac alone, so it prints first: a slow or
    # failing canopy-web must not hide it.
    print(desktop.describe_app_features(desktop.app_features()))
    try:
        runners = client.list_runners()
    except ClientError as exc:
        print(f"{cfg.runner_id}: runtime unknown, canopy-web did not answer ({exc})",
              file=sys.stderr)
        return 1
    row = next((r for r in runners if r.get("id") == cfg.runner_id), {})
    print(f"{row.get('name', cfg.runner_id)}: {row.get('engine', 'emdash')}")
    return 0


def projects_cmd(args) -> int:
    """`canopy-runner projects [list | add NAME PATH | remove NAME]`."""
    cfg = Config.load(Path(args.config))
    if args.action == "list":
        paths = desktop.project_paths(cfg)
        found = emdash.list_projects(cfg.emdash_db) if cfg.emdash_db else []
        for name in sorted(set(paths) | set(found)):
            print(f"{name}\t{paths.get(name) or 'emdash'}")
        if not paths and not found:
            print("no projects — `canopy-runner projects add <name> <checkout>`")
        return 0
    if not args.name or (args.action == "add" and not args.path):
        print("usage: canopy-runner projects add NAME PATH | remove NAME", file=sys.stderr)
        return 2
    if args.action == "remove":
        desktop.set_project_path(cfg.config_path, args.name, None)
        print(f"{args.name}: removed")
        return 0
    checkout = Path(args.path).expanduser().resolve()
    if not (checkout / ".git").exists():
        print(f"{checkout} is not a git checkout", file=sys.stderr)
        return 1
    desktop.set_project_path(cfg.config_path, args.name, str(checkout))
    print(f"{args.name}: {checkout} (driven by the claude-cli and claude-desktop runtimes)")
    return 0


def close_sessions_cmd(args) -> int:
    """`canopy-runner close-sessions --list | --project P | --all [--json]`."""
    from . import close_all

    cfg = Config.load(Path(args.config))
    try:
        rows = close_all.open_sessions(cfg)
    except emdash.EmdashReadError as exc:
        print(f"close-sessions: could not read emdash: {exc}", file=sys.stderr)
        return 1
    if args.list:
        counts = close_all.counts_by_project(rows)
        if args.json:
            print(json.dumps({"projects": counts, "total": len(rows)}))
        else:
            for project, n in counts.items():
                print(f"{n:4d}  {project or '(no project)'}")
            print(f"{len(rows):4d}  total")
        return 0
    result = close_all.close_all(cfg, project=None if args.all else args.project, rows=rows)
    client = Client(cfg.base_url, RunnerCredential.for_config(cfg))
    if result["closed"] or result["absent"]:
        try:
            close_all.report_closes(cfg, client)
        except Exception:  # noqa: BLE001 — absence says the same thing, minutes later
            logger.debug("close report failed (non-fatal)", exc_info=True)
    # Every outcome, failures and skips included, so a session left open says why
    # in Supervisor — not only in this box's log, which may be another macOS
    # user's and unreadable from where the person is looking.
    close_all.report_outcomes(cfg, client, result)
    if args.json:
        print(json.dumps(result))
    else:
        print(f"closed {len(result['closed'])}, already gone {len(result['absent'])}, "
              f"failed {len(result['failed'])}, skipped {len(result['skipped'])}")
        for f in result["failed"]:
            print(f"  failed {f['project']}/{f['task']}: {f.get('reason') or f['error']}")
        for task in result["skipped"]:
            print(f"  skipped {task}: {close_all.close.NO_PROJECT}")
        if result["failed"] or result["skipped"]:
            print("Each one left open says why in Supervisor.")
    return 1 if (result["failed"] or result["skipped"]) else 0


def pair_cmd(args) -> int:
    from . import pair

    if getattr(args, "browser", False):
        from . import browser_pair

        try:
            return browser_pair.run_browser_pair(
                Path(args.config), base_url=args.base_url or pair.DEFAULT_BASE_URL,
                allow_software=True if args.allow_software else None)
        except pair.PairError as exc:
            print(f"pair: {exc}", file=sys.stderr)
            return 1
    try:
        return pair.run_pair(
            Path(args.config), name=args.name, workspace=args.workspace,
            agents=[a.strip() for a in args.agents.split(",") if a.strip()],
            cdp_port=args.cdp_port, hook_port=args.hook_port, runner_id=args.runner_id,
            base_url=args.base_url or pair.DEFAULT_BASE_URL,
            launcher=not args.no_launcher, dry_run=args.dry_run)
    except (pair.PairError, ClientError) as exc:
        print(f"pair: {exc}", file=sys.stderr)
        return 1


#: The longest an idle runner waits between ticks. The server reads a runner as
#: online for 90s after its last heartbeat (HEARTBEAT_ONLINE_WINDOW), so this
#: leaves room for a slow or retried tick without the box flickering to stale.
IDLE_POLL_CAP_SECONDS = 45


def next_wait(cfg: Config, *, quiet_streak: int, wake_connected: bool) -> float:
    """How long the loop waits before its next tick.

    `poll_seconds` normally. After `idle_after_ticks` quiet ticks in a row, and
    only while the WS wake channel is up, `idle_poll_seconds` (capped). The
    channel is the condition because it is what makes a long wait safe: every
    enqueue, viewer attach, session stop and inbox doorbell still sets the wake
    event and ends the wait at once, so the back-off only stretches the ticks
    nobody was waiting on. With the channel down the poll is the only way work
    arrives, and the cadence stays exactly as it was."""
    base = float(cfg.poll_seconds)
    idle = float(min(max(cfg.idle_poll_seconds, 0), IDLE_POLL_CAP_SECONDS))
    if not wake_connected or idle <= base or quiet_streak < max(cfg.idle_after_ticks, 1):
        return base
    return idle


def wait_pumping(seconds: float, wait_slice, pump, *, in_flight=None,
                 slice_seconds: float | None = None, clock=time.monotonic) -> None:
    """Wait `seconds` (or until `wait_slice` reports a wake), running `pump` every
    `slice_seconds` while a chat reply is in flight. With nothing in flight it is one
    plain wait, exactly as before."""
    from .chat_pump import FAST_PUMP_SECONDS

    in_flight = in_flight if in_flight is not None else (lambda: bool(chat_bridge.IN_FLIGHT))
    step = FAST_PUMP_SECONDS if slice_seconds is None else slice_seconds
    deadline = clock() + seconds
    while in_flight():
        remaining = deadline - clock()
        if remaining <= step:
            break
        if wait_slice(step):
            return
        pump()
    remaining = deadline - clock()
    if remaining > 0:
        wait_slice(remaining)


def honour_stops(reply) -> None:
    """Feed `cancel_turn_ids` from a heartbeat reply into CANCELLED_TURNS — the
    set the `cancel` frame feeds, so a stop the socket missed is acted on the
    same way one tick later. A failed beat (None / non-dict) is not a stop."""
    owed = reply.get("cancel_turn_ids") if isinstance(reply, dict) else None
    CANCELLED_TURNS.update(str(t) for t in owed or [])


def make_control_handler(cfg: Config, waker, client=None):
    """The runner's control-frame dispatch, built as a factory so it is testable.

    Lifted out of a closure inside `main()` because this dispatch silently LOST a
    frame type. The server has published `runner.stream` since the viewer-stream
    work, `wake.py` documents routing it here, and there was no branch for it —
    so every "Load full session" waited out a full poll tick before the runner
    even learned it had been asked. Nothing failed loudly: an unhandled frame is
    indistinguishable from one that never arrived, which is exactly why five
    untested branches on a live socket were the wrong shape.

    Every branch must be non-raising. This runs on the wake-listener thread,
    which also carries `wake` and `cancel`, and losing that socket would cost the
    runner its liveness — so anything that touches CDP or a subprocess only marks
    work due and lets the poll thread do it.
    """

    def _on_control(msg: dict) -> None:
        if msg.get("type") == "cancel" and msg.get("turn_id"):
            CANCELLED_TURNS.add(str(msg["turn_id"]))
        elif msg.get("type") == "session_interrupt" and msg.get("session_key"):
            # A stop aimed at a SESSION, not a turn — the only route that reaches an
            # agent/board/scheduled turn, which is terminal seconds after its prompt
            # is delivered and so owns nothing for a turn-cancel to find.
            # Only marks it due: pressing Escape is a CDP round trip, and this thread
            # also carries cancel, wake and menu_answer.
            session_interrupt.ring(str(msg["session_key"]), str(msg.get("session_id") or ""),
                                   str(msg.get("interrupt_id") or ""),
                                   project=str(msg.get("project") or ""))
            waker.event.set()
        elif msg.get("type") == "check_inbox" and msg.get("mailbox"):
            # THE DOORBELL. Gmail told canopy-web this mailbox changed; check it
            # on the next tick instead of waiting out inbox_poll_seconds. Only
            # marks it due — the read itself stays on the poll thread, because a
            # `gog` subprocess on the wake-listener thread would block the socket
            # that also carries cancel and wake.
            inbox_due.ring(str(msg["mailbox"]))
            # Wake the loop too: an idle runner may be in a long back-off wait
            # and the doorbell is the whole point of not polling.
            waker.event.set()
        elif msg.get("type") == "credentials_changed" and msg.get("agent"):
            # canopy-web stored a new Google token for an agent this box may run.
            # Only marks it due; the sync (a subprocess) runs off the poll thread.
            cred_sync.ring(str(msg["agent"]))
            waker.event.set()
        elif msg.get("type") == "stream":
            # The viewer/backfill doorbell — the frame that had no branch. Wakes
            # the loop so sync_session_streams + drain_backfills run now rather
            # than up to poll_seconds later; the cloud runner handles it the same way
            # (`mtype == "stream"`).
            # Only nudges: the transcript read stays on the poll thread, for the
            # same reason the inbox doorbell does.
            waker.event.set()
        elif msg.get("type") == "update_available":
            # A deploy moved this kind's expected runner sha; kickstart the
            # SEPARATE updater job now instead of waiting out its 30-min timer.
            # nudge() never installs in-process, never raises, throttles itself,
            # and skips when the frame raced an install that already happened —
            # the updater keeps the busy/stale decision either way.
            from . import update as update_mod

            update_mod.nudge(cfg, str(msg.get("expected_sha") or ""))
        elif msg.get("type") == "menu_answer" and msg.get("session_key"):
            # A human answered, from the web, the dialog an agent is blocked on.
            # Runs on the wake-listener thread and must never raise: this socket
            # also carries cancel and wake, and losing it would cost the runner
            # its liveness for a keystroke.
            # `answer_menu` classifies its own failures and never raises, so the
            # outcome is data rather than an exception — which is what lets it
            # ride the next session report back to the phone. Reporting is forced
            # rather than left to the change-driven tick: a blocked session writes
            # nothing, so nothing would mark it changed, and the answer to "did my
            # tap work?" would wait out the whole heartbeat window.
            session_key = str(msg["session_key"])
            outcome, screen = hooks.answer_menu(session_key, msg.get("option"),
                                                selections=msg.get("selections"),
                                                texts=msg.get("texts"),
                                                cdp_port=cfg.cdp_port,
                                                project=str(msg.get("project") or ""),
                                                emdash_db=getattr(cfg, "emdash_db", None))
            hooks.note_answer_outcome(session_key, outcome, screen)
            # RETIRE IT. The server holds the answer until a runner reports on it
            # (that is what makes it survive a dead control channel), so a fast
            # path that pressed the key and said nothing left the answer queued —
            # and the very next poll tick pressed it a SECOND time. Harmless on a
            # permission prompt, destructive on a multi-select, where a number
            # key toggles: one tap, two presses, box back to where it started.
            # `client` is optional only so the dispatch stays constructible in a
            # test with no server; in the runner it is always supplied, and
            # without it the poll tick is still the (double-pressing) backstop.
            if client is not None:
                try:
                    client.post_menu_answer_result(cfg.runner_id,
                                                   str(msg.get("session_id") or ""),
                                                   str(msg.get("answer_id") or ""), outcome)
                except Exception:  # noqa: BLE001 — the poll tick is the backstop
                    logger.debug("could not retire menu answer from the control frame",
                                 exc_info=True)
            sessions.request_report_now()
        elif msg.get("type") == "close_session" and msg.get("session_key"):
            # A human closed this session from the web. Runs on the wake-listener
            # thread and must never raise: this socket also carries cancel and wake,
            # and losing it would cost the runner its liveness for one delete.
            try:
                close.close_session(str(msg["session_key"]),
                                    project=str(msg.get("project") or ""),
                                    cdp_port=cfg.cdp_port,
                                    emdash_db=getattr(cfg, "emdash_db", None), cfg=cfg)
            except Exception:  # noqa: BLE001
                logger.warning("close failed for %s", msg.get("session_key"),
                               exc_info=True)
        elif msg.get("type") == "listen_start" and client is not None:
            # A phone wants to record through this laptop: a pipe of opaque frames to
            # canopy-listen, on its own thread (listen_pipe.py). Never raises.
            try:
                from . import listen_pipe

                listen_pipe.start(msg, base_url=cfg.base_url, bearer=lambda: client.token)
            except Exception:  # noqa: BLE001
                logger.warning("listen pipe did not start for %s", msg.get("session_id"),
                               exc_info=True)

    return _on_control


def _tolerant_console(streams=None) -> None:
    """Never let an unencodable character crash a print.

    The CLI marks results with ✓/✗. A Windows console on cp1252 cannot encode
    them, so `print(f"✗ {exc}")` raised UnicodeEncodeError and buried the real
    error under it. Keep the console's encoding; only stop it raising.
    """
    for stream in streams or (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="backslashreplace")
        except (AttributeError, ValueError):
            pass  # not a TextIOWrapper (a test capture, a pipe wrapper) — leave it


#: The runner's own log rolls at this size and keeps this many old files, so the
#: whole thing is bounded at ~LOG_ROLL_BYTES * (LOG_BACKUPS + 1). Nothing else caps
#: it: launchd does not rotate its StandardOutPath, and a Windows task runs for
#: months (runner.log reached 160 MB on one box).
LOG_ROLL_BYTES = 10 * 1024 * 1024
LOG_BACKUPS = 5


class _LogStream:
    """sys.stdout/sys.stderr stand-in that writes whole lines through the rotating
    handler, so a stray print or a traceback rolls the file like a log record does
    (a second open file on the same path would keep writing to the rotated one)."""

    encoding = "utf-8"
    errors = "backslashreplace"

    def __init__(self, handler: logging.Handler, name: str, level: int) -> None:
        self._handler, self._name, self._level, self._buf = handler, name, level, ""

    def write(self, text: str) -> int:
        self._buf += text
        *lines, self._buf = self._buf.split("\n")
        for line in lines:
            self._emit(line)
        return len(text)

    def _emit(self, line: str) -> None:
        self._handler.handle(logging.LogRecord(self._name, self._level, "", 0, line, None, None))

    def flush(self) -> None:
        if self._buf:
            self._emit(self._buf)
            self._buf = ""

    def isatty(self) -> bool:
        return False

    def close(self) -> None:
        self.flush()


def _log_to_file(path: str) -> None:
    """Send logging AND stdout/stderr to `path`, rotating at LOG_ROLL_BYTES. pythonw.exe
    has no console: without this every log line and every traceback goes nowhere."""
    from logging.handlers import RotatingFileHandler

    p = Path(path).expanduser()
    p.parent.mkdir(parents=True, exist_ok=True)
    handler = RotatingFileHandler(p, maxBytes=LOG_ROLL_BYTES, backupCount=LOG_BACKUPS,
                                  encoding="utf-8", errors="backslashreplace")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    sys.stdout = _LogStream(handler, "stdout", logging.INFO)
    sys.stderr = _LogStream(handler, "stderr", logging.WARNING)
    root = logging.getLogger()
    for h in list(root.handlers):
        root.removeHandler(h)
    logging.basicConfig(level=logging.INFO, handlers=[handler], force=True)


def main() -> None:
    _tolerant_console()
    parser = _build_parser()
    args = parser.parse_args()
    if getattr(args, "log_file", ""):
        _log_to_file(args.log_file)
    else:
        logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    # A runner installed from the downloadable installer carries its own node and ACP
    # adapter; put them first on PATH for everything below (no-op for a dev install).
    from . import bundle

    bundle.activate()

    command = args.command or "run"

    if command == "setup":
        from . import setup_cmd

        raise SystemExit(setup_cmd.run_setup(
            Path(args.config), no_pair=args.no_pair, base_url=args.base_url,
            allow_software=True if args.allow_software else None))

    if command == "self-update":
        from . import self_update

        raise SystemExit(self_update.run_self_update(
            Path(args.config), if_stale=args.if_stale, platform=args.platform))

    if command == "update-check":
        raise SystemExit(update_check(Path(args.config)))

    if command == "install-sidecar":
        raise SystemExit(install_sidecar())

    if command == "pair":
        raise SystemExit(pair_cmd(args))

    if command == "runtime":
        raise SystemExit(runtime_cmd(args))

    if command == "projects":
        raise SystemExit(projects_cmd(args))

    if command == "close-sessions":
        raise SystemExit(close_sessions_cmd(args))

    if command == "app":
        if sys.platform == "win32":
            print("Local apps run on macOS only.")
            raise SystemExit(1)
        from .local_apps import commands as app_commands

        raise SystemExit(app_commands.run(args))

    if command == "verify-emdash":
        if not args.config:
            parser.error("verify-emdash requires --config")
        raise SystemExit(verify_emdash(Path(args.config)))

    # command == "run" (explicit "run" subcommand, or the bare/default invocation)
    if not args.config:
        parser.error("--config is required")
    cfg = Config.load(Path(args.config))
    _provision_sidecar_or_warn()
    # Signs in with this machine's device key; the PAT is only the fallback.
    credential = RunnerCredential.for_config(cfg)
    client = Client(cfg.base_url, credential)
    client.runner_id = cfg.runner_id
    if cfg.state_path:
        from .finish_outbox import FinishOutbox

        client.finish_box = FinishOutbox(Path(cfg.state_path).with_name("pending-finishes.json"))
    if cfg.report_errors:
        # ClientError is canopy's answer or a network fault: the server counts its own.
        error_report.install(functools.partial(client.post_errors, cfg.runner_id), release=provenance.code_sha(),
                             ignore=(ClientError,))
    if getattr(args, "drain_one", False):
        print(drain_one(cfg, client))
        return
    if args.once:
        action = run_once(cfg, client)
        chat_pump.drain_chat_bridges(cfg, client)  # one-shot: don't exit mid-reply
        print(action)
        return

    # Startup banner — the log opens with exactly what this runner is configured to
    # do, so `~/.canopy/runner.log` is self-explaining.
    try:
        from .cdp_control import host_id
        host = host_id()
    except Exception:  # noqa: BLE001
        host = "?"
    logger.info("canopy-runner starting | runner=%s host=%s cdp_port=%s",
                cfg.runner_id, host, cfg.cdp_port)
    logger.info("  poll: claim every %ss | inbox every %ss | mailboxes discovered every %ss"
                " (runner.json overrides: %s)",
                cfg.poll_seconds, cfg.inbox_poll_seconds, cfg.mailbox_probe_seconds,
                ",".join(sorted(mailbox_probe.effective_mailboxes(cfg))) or "none")
    logger.info("  COST note: idle cycles + inbox polls are ~free (HTTP only); a 'CREATE' "
                "line = one NEW claude session (tokens), 'REUSE' = none. grep the log for CREATE.")

    # emdash auto-updates, so the only reliable moment to notice it moved under us is a
    # restart — which an update causes anyway. Cheap checks only, never blocking. See
    # upgrade_check.log_startup_drift.
    from . import upgrade_check as _uc
    _uc.log_startup_drift(cfg.emdash_db, home=Path.home(),
                          claude_home=Path.home() / ".claude" / "projects", log=logger)

    # Canopy Vault: make sure this machine's device key exists and is
    # registered for this runner; logs + notifies the approve URL while it is pending.
    # Background and fail-open — it never delays or stops the loop.
    from . import device_key as _device_key
    _device_key.start(cfg, bearer=getattr(client, "token", ""))

    # The canopy CLI is a separate install from the runner and the plugin; keep it at
    # the plugin's version so sessions here never run an old one. See cli_refresh.
    from . import cli_refresh as _cli_refresh
    _cli_refresh.start()

    # The vault keeper: pass on the vault keys this machine holds to whoever is
    # waiting and trusted, so nobody has to click "Give access". See vault_keep.
    from . import vault_keep as _vault_keep

    def _keeper_version():
        box = getattr(client, "sync_box", None)
        return box.keeper() if box is not None else None

    _vault_keep.start(version=_keeper_version)

    # Pause sentinel: the menu-bar app (or `touch ~/.canopy/PAUSED`) drops this file
    # to halt ALL token-spending work instantly without killing the process or fighting
    # launchd's KeepAlive. Paused = we still heartbeat (so the control plane sees the
    # runner alive-but-idle, not dead) but claim nothing, poll no inbox, spawn nothing.
    pause_file = Path(args.config).with_name("PAUSED")
    logger.info("  pause: drop %s to halt work (menu-bar app toggles this); remove to resume",
                pause_file)

    # Liveness heartbeat file: touched EVERY cycle (even idle/paused). The menu-bar app
    # reads its mtime to tell "running" from "stale" — the log alone is a bad signal
    # because idle cycles are deliberately quiet (~15 min between lines), which would
    # otherwise show a healthy idle runner as "stale".
    hb_file = Path(args.config).with_name("heartbeat")
    # ...and canopy's answer to each heartbeat, which is what the menu bar
    # colours by: a turning loop whose token canopy refuses is not "running".
    from . import server_status

    server_status.configure(Path(args.config).with_name("server-status.json"))

    def _beat() -> None:
        try:
            hb_file.write_text(str(time.time()))
        except OSError:
            pass
        # Separate file, not a richer heartbeat: the menu-bar app parses that one
        # as a bare float, so changing its shape would break a shipped Swift binary.
        _mark_in_flight(cfg)

    # RC3: a WS wake-listener lets the loop claim the INSTANT a turn is enqueued
    # instead of waiting out poll_seconds. Additive + best-effort — polling stays the
    # fallback and still owns heartbeat/claim/execute; off if websocket-client is absent.
    from .wake import WakeListener

    waker = WakeListener(cfg.base_url, credential, cfg.runner_id)
    waker.on_control = make_control_handler(cfg, waker, client)
    # The runner's work through `/sync` (runner_sync.py): the client's drains read
    # its answer, and the socket tells it every `v` and doorbell.
    from .runner_sync import SyncBox

    client.sync_box = waker.sync_box = SyncBox()
    global _control
    wake_on = waker.start()
    if wake_on:
        _control = waker
    if wake_on:
        logger.info("  wake: WS control channel connected — claims fire on enqueue, not just poll")
    hooks.start_hook_listener(cfg, client)
    # Sessions canopy created that have not started yet. Persisted beside
    # the other runner state so a self-update restart does not lose a stall.
    from . import startup_watch

    startup_watch.configure(Path(cfg.state_path).with_name("startup-watch.json")
                            if cfg.state_path else Path.home() / ".canopy" / "startup-watch.json")

    def _wait(seconds: float) -> None:
        # With a live wake channel, block until a nudge OR the poll interval,
        # whichever comes first. Without one (websocket-client absent — the
        # poll-only laptop, the cloud REST fallback, the test env), fall back to
        # the exact prior behavior: a plain time.sleep. Routing the wait through
        # the Event unconditionally would swallow the time.sleep the loop tests
        # patch to break the loop — an infinite hang.
        #
        # While a chat reply is in flight the wait is sliced and the pump runs
        # between slices (`wait_pumping`): the reply leaves when the agent hands
        # back, not up to poll_seconds later.
        if wake_on:
            def _slice(s: float) -> bool:
                if waker.event.wait(s):  # returns early on a wake nudge
                    waker.event.clear()
                    return True
                return False
        else:
            def _slice(s: float) -> bool:
                time.sleep(s)
                return False
        wait_pumping(seconds, _slice,
                     lambda: _step("chat pump (fast)", chat_pump.pump_chat_bridges, cfg, client, fast=True))

    idle_streak = 0
    quiet_streak = 0  # consecutive ticks with nothing claimed, carried or observed
    paused = False
    # A token canopy stopped accepting is fixed from the browser, not a shell.
    from .reconnect import AuthWatch

    auth_watch = AuthWatch(Path(args.config), cfg.base_url, cfg.runner_id)
    listen_poll_at = 0.0
    while True:
        _beat()
        # The pause is NOT short-circuited here any more, and that is deliberate.
        # A `continue` here, before run_once, would mean a local sentinel could
        # never be pushed up — the local file and the server's `paused` would be
        # two states with no path between them. run_once heartbeats, pumps
        # in-flight replies, reconciles the two, and returns "paused" without
        # starting anything. One place owns the rule.
        if time.monotonic() >= listen_poll_at:
            # A phone's meeting reaches us on the control socket, but that frame is sent once
            # and pub/sub may drop it, and a meeting whose pipe died (this runner restarted)
            # gets no new frame at all. So ask for sessions to join: every 10 s while the
            # socket is down, every 15 s while it is up, and only on a Mac with Canopy Listen.
            from . import listen_pipe

            connected = getattr(waker, "connected", False)
            listen_poll_at = time.monotonic() + (15 if connected else 10)
            if listen_pipe.listen_cli():
                listen_pipe.poll_pending(client, base_url=cfg.base_url, bearer=lambda: client.token)
        try:
            result = run_once(cfg, client)
            auth_watch.ok()
        except Exception as exc:  # noqa: BLE001 — the loop must survive anything
            logger.exception("run_once crashed; continuing")
            result = "crashed"
            auth_watch.note(exc)
            auth_watch.maybe_reconnect()
        # Announce the pause TRANSITIONS loudly and exactly once each. A parked
        # runner is indistinguishable from a dead one in the log otherwise, and
        # "nobody remembered to unpause it" is the way this feature hurts you.
        if result == "paused" and not paused:
            logger.warning("PAUSED — skipping all work (no claim, no inbox, "
                           "no tokens). Resume via the menu-bar app, `canopy runner unpause`, "
                           "or by removing %s.", pause_file)
            paused = True
        elif result != "paused" and paused:
            logger.info("RESUMED — back to normal polling")
            paused = False
            idle_streak = 0
        # One scannable line per cycle. Idle is quiet (a heartbeat every ~15 min so the
        # log shows the runner is alive without flooding); everything else logs at INFO.
        # "cdp_down" is quiet like "idle" — the throttled WARNING in run_once and the
        # degraded heartbeat already carry the reason, so logging it every tick would be the
        # per-tick spam the preflight is meant to avoid. "paused" is quiet for the same
        # reason: its transition is already a WARNING just above.
        # So is "updating" (update.ClaimHold logs when it starts and ends).
        if result in ("idle", "cdp_down", "paused", "updating"):
            idle_streak += 1
            if idle_streak % max(1, (900 // max(cfg.poll_seconds, 1))) == 0:
                logger.info("cycle: %s (x%d) — runner alive, nothing claimed", result, idle_streak)
        else:
            if idle_streak:
                logger.info("cycle: %s (after %d idle)", result, idle_streak)
            else:
                logger.info("cycle: %s", result)
            idle_streak = 0
        # Idle back-off: a tick is quiet when it claimed nothing, carries no
        # in-flight turn and saw no session activity. take() runs every tick so a
        # note from a busy tick never leaks into a later one.
        observed = activity.take()
        quiet = result in ("idle", "cdp_down", "paused") and not observed \
            and not _active_turn_ids()
        quiet_streak = quiet_streak + 1 if quiet else 0
        # wake-aware: claims fire on enqueue, not just poll
        _wait(next_wait(cfg, quiet_streak=quiet_streak,
                        wake_connected=bool(wake_on and waker.connected)))


if __name__ == "__main__":
    main()

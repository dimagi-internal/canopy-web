"""Should this box install a newer runner right now?

The question has three parts, and each is answered by whoever actually knows:

- **What is installed** — `provenance.code_sha()`, locally. Deliberately NOT the
  server's record of `code_sha`: that is only as fresh as the last heartbeat, and
  a runner that is crash-looping (the case where auto-update matters MOST) has not
  sent one.
- **What should be installed** — `expected_code_sha` off the runner's own row,
  or, when canopy refuses the token, the deployed version off the public health
  check: a box whose sign-in died must still reach the code that recovers it.
  This is the sha of the runner source in the DEPLOYED image, so it has already
  been through CI, the merge queue and a deploy. Tracking `origin/main` instead
  would install code nothing has deployed AND leave the box permanently
  mismatched against the server, i.e. the staleness banner would fire forever on
  exactly the boxes that are auto-updating correctly.
- **Whether now is a safe moment** — the local in-flight marker the running
  daemon writes each tick. An update restarts the daemon, and a chat turn is
  bridged across ticks, so restarting mid-turn strands a reply. A box that is
  never idle gets its moment from `ClaimHold`: the daemon stops claiming for a
  bounded while, so the turns it carries can end.

None of this reaches a box whose macOS account is logged out: the updater is a
LaunchAgent in the same login session as the daemon, so nothing here runs at all.
See com.canopy.runner.updater.plist.template § THE BOUNDARY OF THAT INDEPENDENCE
— that case is caught by the supervisor's dark-runner banner, not by this file.

Read-only by construction: this asks the control plane via GET, and must never
heartbeat. A heartbeat from this second process would stamp the runner ONLINE and
overwrite the provenance the real daemon reports — the updater would be forging
liveness for a daemon that might be dead.

"""
from __future__ import annotations

import json
import logging
import time
from pathlib import Path

from . import platform_jobs
# Re-exported so existing callers and tests keep importing it from here.
from .platform_jobs import UPDATER_LABEL  # noqa: F401

logger = logging.getLogger("canopy_runner.update")

CURRENT = "current"
STALE = "stale"
BUSY = "busy"
UNKNOWN = "unknown"

# How old the in-flight marker may be before we stop believing it. The loop
# rewrites it every tick (poll_seconds defaults to 5), so a marker older than
# this means the daemon is not running its loop at all — stopped, wedged, or
# crash-looping. That is NOT "busy": it is the case auto-update exists to
# rescue, so it must not be allowed to block the update forever.
BUSY_MARKER_MAX_AGE = 120.0


def _busy_path(cfg) -> Path:
    base = Path(cfg.state_path).parent if getattr(cfg, "state_path", "") else Path.home() / ".canopy"
    return base / "in-flight"


def mark_busy(cfg, count: int) -> None:
    """Record how many turns this runner is carrying. Best-effort — a failure here
    must never affect the turn itself."""
    try:
        p = _busy_path(cfg)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"count": int(count), "at": time.time()}))
    except OSError:
        pass


def in_flight(cfg, *, now: float | None = None) -> int | None:
    """Turns in flight per the marker, or None when the marker can't be trusted
    (missing, unreadable, or stale — see BUSY_MARKER_MAX_AGE)."""
    now = time.time() if now is None else now
    try:
        raw = json.loads(_busy_path(cfg).read_text())
        if now - float(raw["at"]) > BUSY_MARKER_MAX_AGE:
            return None
        return int(raw["count"])
    except (OSError, ValueError, KeyError, TypeError):
        return None


# --- what the updater last did -----------------------------------------------
#
# The updater is a separate, read-only process that must never heartbeat (see
# the module docstring), so until this existed nothing it decided reached
# canopy-web: a laptop sat behind for five days (shayoni-win-cdp, 2026-10) and
# "deferring while busy", "no build for this platform", "the install failed"
# and "the updater task never runs" all looked identical — a stale code_sha.
# So the updater writes its answer here, and the DAEMON reports it as the
# `update` health check on its heartbeat.

#: The timer runs every 30 min; two missed ticks and a bit means the updater is
#: not running at all (task deleted, laptop asleep for hours, a crashing job).
UPDATER_SILENT_AFTER = 2.5 * 3600
FAILED = "failed"


def _status_path(cfg) -> Path:
    return _busy_path(cfg).with_name("update-status.json")


def _read_status(cfg) -> dict | None:
    """The updater's last answer, or None when there is none this code can read."""
    try:
        raw = json.loads(_status_path(cfg).read_text())
        return {**raw, "status": str(raw["status"]), "at": float(raw["at"]),
                "busy_since": float(raw.get("busy_since") or 0)}
    except (OSError, ValueError, KeyError, TypeError):
        return None


def record(cfg, status: str, expected: str, *, installed: str = "", detail: str = "",
           now: float | None = None) -> None:
    """Remember the updater's answer for the daemon: its heartbeat reports it, and
    `ClaimHold` reads `busy_since`, the first of an unbroken run of `busy` answers (an
    `unknown` one between them does not break it). Best-effort: a failure here must never
    change what the updater does."""
    now = time.time() if now is None else now
    try:
        busy_since = 0.0
        if status in (BUSY, UNKNOWN):
            last = _read_status(cfg)
            if last and now - last["at"] <= UPDATER_SILENT_AFTER:
                busy_since = last["busy_since"]
            if status == BUSY:
                busy_since = busy_since or now
        p = _status_path(cfg)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps({"status": status, "expected": expected or "",
                                 "installed": installed or "", "detail": detail,
                                 "at": now, "busy_since": busy_since}))
    except OSError:
        pass


def health_check(cfg, *, now: float | None = None) -> dict | None:
    """The `update` health check from the updater's last answer, or None when no
    updater has written one (a box older than this, or one installed without it)."""
    now = time.time() if now is None else now
    # Held boxes skip the check entirely on the shell updaters' path, so their
    # last answer goes old on purpose — say held, not "the updater is not running".
    hold = _status_path(cfg).with_name("hold-updates")
    if hold.exists():
        return {"name": "update", "status": "warn",
                "detail": f"updates are held ({hold}) — delete it to resume"}
    raw = _read_status(cfg)
    if raw is None:
        return None
    status, at = raw["status"], raw["at"]
    expected = str(raw.get("expected") or "")[:12] or "?"
    installed = str(raw.get("installed") or "")[:12] or "?"
    extra = str(raw.get("detail") or "")
    when = time.strftime("%Y-%m-%dT%H:%MZ", time.gmtime(at))
    if now - at > UPDATER_SILENT_AFTER:
        return {"name": "update", "status": "fail",
                "detail": f"the updater has not run since {when} (last answer: {status}) — "
                          "its scheduled job is missing, failing, or the machine slept"}
    if status == CURRENT:
        result, text = "ok", f"current ({installed})"
    elif status == BUSY:
        result, text = "warn", f"behind: {installed} → {expected}, waiting for turns in flight to finish"
        if HOLD.active:
            text += " (taking no new work until they have)"
    elif status == STALE:
        result, text = "warn", f"behind: {installed} → {expected}, installing"
    elif status == FAILED:
        result, text = "fail", f"behind: {installed} → {expected}, the install failed"
    elif status == UNKNOWN:
        result, text = "warn", f"cannot tell whether {installed} is current"
        extra = extra or "the updater gave no reason"
    else:  # held, anything newer than this code
        result, text = "warn", f"{status}: installed {installed}, expected {expected}"
    if extra:
        text = f"{text}: {extra}"
    return {"name": "update", "status": result, "detail": f"{text} · checked {when}"[:2000]}


# --- making a busy box's moment -----------------------------------------------

#: How long `busy` must have held before the daemon stops claiming.
HOLD_AFTER_BUSY_SECONDS = 30 * 60
#: The longest a hold waits for the turns in flight. A longer turn keeps running, and
#: the box goes back to claiming.
HOLD_DRAIN_SECONDS = 15 * 60
#: Once nothing is in flight, how long the updater has to say it is installing...
HOLD_ANSWER_SECONDS = 5 * 60
#: ...and to finish. The install ends by restarting this process, so a hold still here
#: after that had no install.
HOLD_INSTALL_SECONDS = 15 * 60
#: After a hold that did not end in a restart, how long the box claims normally before
#: the next one.
HOLD_RETRY_SECONDS = 60 * 60
#: How often a drained box asks the updater to run.
HOLD_KICK_SECONDS = 60


class ClaimHold:
    """Stops this runner claiming for a bounded while, so a box that always has a turn
    in flight still gets the idle moment its update needs.

    It only ever withholds the claim: turns in flight run on, the install is still the
    separate updater's, and that still defers while anything is in flight. Every hold
    ends on its own clock, and the next one waits HOLD_RETRY_SECONDS, so a long turn (or
    an updater that never installs) costs a pause in claiming, never a silent runner.
    In memory on purpose: a restart is the thing it waits for."""

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.started = self.drained = self.kicked = None
        self.retry_at = 0.0

    @property
    def active(self) -> bool:
        return self.started is not None

    @property
    def setting_up(self) -> str:
        """What the heartbeat says about a box not asking for work (`Runner.setting_up`)."""
        if not self.active:
            return ""
        return ("installing a newer runner" if self.drained is not None
                else "finishing its running turns before it installs a newer runner")

    def check(self, cfg, carrying: int, *, now: float | None = None) -> bool:
        """Once a tick, before the claim: is claiming held now?"""
        now = time.time() if now is None else now
        if not self.active:
            if now < self.retry_at or not carrying or not self._overdue(cfg, now):
                return False
            self.started = now
            logger.warning("update: busy for over %d min — taking no new turns until the %d in "
                           "flight finish (at most %d min)", HOLD_AFTER_BUSY_SECONDS // 60,
                           carrying, HOLD_DRAIN_SECONDS // 60)
            return True
        if carrying and self.drained is None:
            if now - self.started >= HOLD_DRAIN_SECONDS:
                return self._release(now, f"{carrying} turn(s) still running")
            return True
        if self.drained is None:
            self.drained = now
            logger.info("update: nothing in flight — asking the updater to install")
        answer = _read_status(cfg)
        answered = answer["status"] if answer and answer["at"] >= self.drained else ""
        if answered not in ("", BUSY, STALE):
            return self._release(now, f"the updater answered {answered}")
        installing = answered == STALE
        if now - self.drained >= (HOLD_INSTALL_SECONDS if installing else HOLD_ANSWER_SECONDS):
            return self._release(now, "the updater did not replace this runner")
        if installing:
            return True
        if self.kicked is None or now - self.kicked >= HOLD_KICK_SECONDS:
            self.kicked = now
            try:
                _kickstart_updater()
            except Exception as exc:  # noqa: BLE001 — its own timer may still run it in time
                logger.warning("update: could not start the updater: %s", exc)
        return True

    def _release(self, now: float, why: str) -> bool:
        self.reset()
        self.retry_at = now + HOLD_RETRY_SECONDS
        logger.warning("update: claiming again — %s; next try in %d min", why,
                       HOLD_RETRY_SECONDS // 60)
        return False

    @staticmethod
    def _overdue(cfg, now: float) -> bool:
        from . import provenance

        last = _read_status(cfg)
        if last is None or last["status"] != BUSY or not last["busy_since"]:
            return False
        if now - last["at"] > UPDATER_SILENT_AFTER or now - last["busy_since"] < HOLD_AFTER_BUSY_SECONDS:
            return False
        if _status_path(cfg).with_name("hold-updates").exists():
            return False
        # An answer from before this process was installed is about the code it replaced.
        return last.get("expected") != provenance.code_sha()


HOLD = ClaimHold()


# --- the update doorbell -----------------------------------------------------
#
# The server rings `update_available` down the control channel the moment a
# heartbeat reports a sha that differs from the deployed expectation — on EVERY
# stale beat, so a missed frame costs one beat, not one timer cycle. The daemon
# therefore owns the throttle: one kick per window, not sixty an hour while the
# updater is deliberately deferring (busy).
NUDGE_MIN_SECONDS = 600.0
_last_nudge_at = 0.0

def _kickstart_updater() -> None:
    platform_jobs.kickstart_updater()


def nudge(cfg, expected_sha: str, *, now: float | None = None) -> bool:
    """The `update_available` doorbell: kickstart the SEPARATE updater job now
    instead of waiting out its 30-minute timer.

    Never installs in-process — the updater re-checks staleness and the
    in-flight marker itself, so busy deferral, the read-only check and the
    crash-loop rescue are inherited, not re-implemented. Skips when the frame
    raced an install that already happened (expected == installed). Runs on the
    wake-listener thread, so it must never raise: that socket also carries
    cancel and wake."""
    global _last_nudge_at
    from . import provenance

    now = time.time() if now is None else now
    expected = (expected_sha or "").strip()
    installed = provenance.code_sha()
    # Empty on either side is UNKNOWN, never "stale" — the same rule
    # update_status applies on the timer path.
    if not expected or not installed or expected == installed:
        return False
    if now - _last_nudge_at < NUDGE_MIN_SECONDS:
        return False
    # Advance the throttle on the ATTEMPT, not the success: a broken supervisor
    # call would otherwise warn on every ~10s heartbeat, and the 30-min timer is
    # the rescue for that case regardless.
    _last_nudge_at = now
    job = platform_jobs.updater_job_name()   # launchd label, or Task Scheduler path
    try:
        _kickstart_updater()
    except Exception as exc:  # noqa: BLE001 — a supervisor hiccup must not cost the socket
        logger.warning("update nudge: could not kickstart %s: %s", job, exc)
        return False
    logger.info("update nudge: kickstarted %s (expected %s, installed %s)",
                job, expected[:12], installed[:12])
    return True


def update_status(cfg, client, *, installed_sha: str | None = None,
                  now: float | None = None) -> tuple[str, str]:
    """`check`'s (status, expected_sha), without the reason."""
    return check(cfg, client, installed_sha=installed_sha, now=now)[:2]


def check(cfg, client, *, installed_sha: str | None = None,
          now: float | None = None) -> tuple[str, str, str]:
    """(status, expected_sha, reason): the reason says why an `unknown` is unknown, and
    is "" for every other status.

    - `current` — installed matches what the deployed server expects.
    - `stale`   — they differ and nothing is in flight: install `expected_sha`.
    - `busy`    — they differ but a turn is in flight: try again next cycle.
    - `unknown` — either side can't be determined. Do nothing. Empty means
                  UNKNOWN, never "different": a dev server bakes in no
                  expectation, and auto-installing an empty sha would be a
                  reinstall loop against a target that does not exist.

    A token canopy REFUSES (401/403) is not a flaky network: it repeats every
    cycle, and the fix for it — newer runner code that recovers the sign-in — is
    exactly what this check would install. So that answer falls back to the
    deployed version the public health check names; without it, a box with a dead
    token would log `unknown` every 30 minutes indefinitely.
    """
    from . import provenance

    installed = provenance.code_sha() if installed_sha is None else installed_sha
    try:
        rows = client.list_runners()
    except Exception as exc:  # noqa: BLE001 — a flaky network is not a reason to update
        if getattr(exc, "status", None) in (401, 403):
            expected = client.deployed_runner_sha()
            logger.warning("update check: canopy refused this runner's token (%s); comparing "
                           "with the deployed version %s instead", exc.status, expected[:12] or "?")
            return _compare(cfg, installed, expected, now, no_expected=(
                f"canopy-web refused this runner's token ({exc.status}), and its health check "
                "named no deployed runner version"))
        logger.warning("update check: could not reach the control plane: %s", exc)
        return UNKNOWN, "", f"could not reach canopy-web: {str(exc)[:200]}"

    mine = next((r for r in rows if str(r.get("id")) == str(cfg.runner_id)), None)
    if mine is None:
        # Retired, or not visible to this token. Either way we have no expectation
        # to compare against — and reinstalling would not fix it.
        logger.warning("update check: runner %s is not in the fleet list", cfg.runner_id)
        return UNKNOWN, "", ("canopy-web does not list this runner for its token (retired, or "
                             "paired by another account)")

    return _compare(cfg, installed, (mine.get("expected_code_sha") or "").strip(), now,
                    no_expected="canopy-web's deployment names no runner version")


#: Why a box that cannot say what it runs is `unknown`.
NO_INSTALLED = "this install does not record which version it is"


def _compare(cfg, installed: str, expected: str, now: float | None, *,
             no_expected: str) -> tuple[str, str, str]:
    if not expected or not installed:
        return UNKNOWN, expected, no_expected if not expected else NO_INSTALLED
    if expected == installed:
        return CURRENT, expected, ""

    carrying = in_flight(cfg, now=now)
    if carrying:  # a positive count; None (unknown/dead) deliberately does NOT block
        return BUSY, expected, ""
    return STALE, expected, ""

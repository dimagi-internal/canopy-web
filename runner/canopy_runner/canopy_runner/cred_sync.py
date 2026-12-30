"""Agent Google tokens from canopy, not from a sign-in made on this laptop.

An agent's Gmail token has one copy: the agent's `gog-token` in canopy-web ("Connect
Google mailbox" mints it). A cloud box copies that token into gog at bootstrap, every
30 minutes, and when canopy-web rings `credentials_changed`. A laptop holds the same
token the same way, never only a sign-in made on it by hand, which can expire while
every other box keeps working.

This module is the laptop's half. When the mailbox probe finds a mailbox canopy
serves this box that it cannot read, or canopy-web rings `credentials_changed` for
an agent, it runs `canopy agent bootstrap --slug <agent>`: the laptop twin of the
cloud box's credentials pass (canopy's agent_bootstrap.py). That takes the token from
canopy-web, writes the OAuth client the token names, imports it into gog (the
Keychain on a Mac) and verifies it with one real call. Then the probe runs again, so
the next heartbeat reports the mailbox readable.

Never for an agent canopy says this box does not serve (`serves` False on its mailbox
row): that is refused every time, and a refusal that arrives late, because the laptop
slept, asks its owner whether their login was stolen.

In the background, one run at a time, and at most once per agent per
RETRY_SECONDS on its own (a ring may come sooner, after RING_MIN_SECONDS), so an
agent canopy holds no token for is never a loop. Never raises into the tick.
"""
from __future__ import annotations

import logging
import subprocess
import threading
import time
from collections.abc import Callable

from .platform_jobs import no_window

logger = logging.getLogger("canopy_runner")

#: How long after a sync attempt before an unreadable mailbox triggers another one.
RETRY_SECONDS = 1800
#: A `credentials_changed` ring is news (a new token was stored), so it may sync again
#: much sooner; this only stops a burst of rings from running back-to-back passes.
RING_MIN_SECONDS = 60
TIMEOUT = 300

Runner = Callable[..., subprocess.CompletedProcess]

_lock = threading.Lock()
_state: dict = {"running": False, "last": {}, "rung": set(), "last_result": {}}


def reset() -> None:
    """Forget every attempt (startup, and between tests)."""
    with _lock:
        _state.update(running=False, last={}, rung=set(), last_result={})


def ring(slug: str) -> None:
    """canopy-web stored a new Google token for this agent: sync it on the next tick.
    Only marks it due; called on the wake-listener thread."""
    slug = (slug or "").strip()
    if slug:
        with _lock:
            _state["rung"].add(slug)


def unreadable_agents(candidates: list[dict], readable: list[str] | None) -> set[str]:
    """Agents with a mailbox canopy serves this box that the last probe could not read.
    Empty before the first probe (``readable`` None): no answer is not a failure."""
    if readable is None:
        return set()
    ok = {a.strip().lower() for a in readable}
    return {str(r.get("agent_slug") or "").strip() for r in candidates or []
            if (r.get("address") or "").strip().lower() not in ok
            and str(r.get("agent_slug") or "").strip()}


def not_served(candidates: list[dict]) -> set[str]:
    """Agents canopy would refuse this box the logins of. Only an explicit False: an older
    server says nothing, and is asked as before."""
    return {str(r.get("agent_slug") or "").strip() for r in candidates or []
            if r.get("serves") is False}


def due(unreadable: set[str], *, now: float) -> list[str]:
    """The agents to sync now: each rung one past RING_MIN_SECONDS, and each unreadable
    one past RETRY_SECONDS since its last attempt."""
    with _lock:
        last, rung = _state["last"], _state["rung"]
        out = {s for s in rung if now - last.get(s, 0.0) >= RING_MIN_SECONDS}
        out |= {s for s in unreadable if now - last.get(s, 0.0) >= RETRY_SECONDS}
        return sorted(out)


def sync(cfg, slugs: list[str], *, run: Runner = subprocess.run,
         cli: str | None = None) -> dict:
    """Run `canopy agent bootstrap` for these agents, as this box's owner (whose canopy
    login `/credentials/resolve` authorizes on their own laptop). Returns
    ``{slug: "ok" | why-not}``; never raises."""
    from .device_key import _child_env, canopy_cli

    cli = cli or canopy_cli()
    if not cli:
        return {s: "the canopy CLI is not installed on this machine" for s in slugs}
    argv = [cli, "agent", "bootstrap"]
    for s in slugs:
        argv += ["--slug", s]
    try:
        r = run(argv, capture_output=True, text=True, timeout=TIMEOUT,
                env=_child_env(cfg), **no_window())
    except subprocess.TimeoutExpired:
        return {s: f"canopy agent bootstrap timed out after {TIMEOUT}s (a Keychain prompt?)"
                for s in slugs}
    except Exception as exc:  # noqa: BLE001 — a failed sync is an answer, not a crash
        return {s: f"could not run canopy agent bootstrap: {exc}"[:300] for s in slugs}
    if r.returncode == 0:
        return {s: "ok" for s in slugs}
    tail = " ".join(((r.stdout or "") + " " + (r.stderr or "")).split())[-300:]
    return {s: tail or f"canopy agent bootstrap exited {r.returncode}" for s in slugs}


def maybe_sync(cfg, candidates: list[dict], readable: list[str] | None, *,
               on_done: Callable[[], None] = lambda: None,
               now_fn: Callable[[], float] = time.time,
               run: Runner = subprocess.run, background: bool = True) -> list[str]:
    """Start a sync for every agent due one, unless one is already running. Returns the
    agents it started for. ``on_done`` runs after (the caller re-probes the mailboxes)."""
    now = now_fn()
    refused = not_served(candidates)
    with _lock:
        _state["rung"] -= refused
    slugs = due(unreadable_agents(candidates, readable) - refused, now=now)
    if not slugs:
        return []
    with _lock:
        if _state["running"]:
            return []
        _state["running"] = True
        for s in slugs:
            _state["last"][s] = now
            _state["rung"].discard(s)

    def work() -> None:
        try:
            result = sync(cfg, slugs, run=run)
            with _lock:
                _state["last_result"].update(result)
            for s, said in result.items():
                if said == "ok":
                    logger.info("agent %s: Google token synced from canopy", s)
                else:
                    logger.warning("agent %s: could not sync its Google token from canopy: %s",
                                   s, said)
            on_done()
        except Exception:  # noqa: BLE001 — the background thread must never die loudly
            logger.warning("agent token sync failed", exc_info=True)
        finally:
            with _lock:
                _state["running"] = False

    if background:
        threading.Thread(target=work, name="cred-sync", daemon=True).start()
    else:
        work()
    return slugs

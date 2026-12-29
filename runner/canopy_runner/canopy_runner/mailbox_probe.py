"""Which mailboxes this box can READ — discovered, not configured.

A hand-kept ``mailboxes`` map in ~/.canopy/runner.json would be easy to forget:
the owner may not know it exists, pairing writes ``{}``, and a box with ``{}`` would
still be rung by the push doorbell for every mail and silently ignore each ring. So
the runner asks the only authority there is — the token:

  1. candidates: every mailbox canopy-web serves this caller
     (``GET /api/inbound/runner-mailboxes`` — address + agent slug);
  2. which gog clients hold a token for each: ``gog auth tokens list --json``,
     whose keys are literally ``token:<client>:<mailbox>`` (no network);
  3. proof: one ``gog gmail search in:inbox --max 1`` per mailbox, trying those
     clients in order. The first that answers is the client to read with.

The result is the in-memory mailbox map the inbox trigger and the watch re-arm
use INSTEAD of ``cfg.mailboxes``, and the readable address list the heartbeat
reports so the doorbell rings only boxes that can actually look. A non-empty
``runner.json`` entry still wins for its agent — an explicit override — so no
existing box changes behaviour by upgrading.

Mirrors canopy's ``agent_email.token_pairs`` (the runner cannot import canopy)
and the cloud runner's ``_resolve_mailbox_clients``. Module state, like
``inbox_due``: one probe result per process, refreshed on a timer.
"""
from __future__ import annotations

import json
import logging
import subprocess
import time

from .platform_jobs import no_window

logger = logging.getLogger("canopy_runner")

#: How soon to retry after the candidate list could not be fetched at all. Much
#: shorter than the probe interval: at startup the alternative is reporting
#: "unknown" for ten minutes because canopy-web blinked once.
RETRY_SECONDS = 60

#: Tried first when several clients hold a token for one mailbox: the fleet's
#: shared OAuth app. The agent's own slug comes next (the older per-agent apps).
PREFERRED_CLIENT = "canopy"

_state: dict = {"next_at": 0.0, "discovered": {}, "readable": None, "candidates": [], "unreadable": [], "probed_at": 0.0}

#: How long a probe's word that a mailbox may not be read is repeated: a few probes. After it the box says nothing.
NAMED_SECONDS = 1800


def reset() -> None:
    """Forget the last probe (startup, and between tests)."""
    _state.update(next_at=0.0, discovered={}, readable=None, candidates=[], unreadable=[], probed_at=0.0)


def readable() -> list[str] | None:
    """The addresses the last probe proved readable, or None before the first one.

    None is what the heartbeat must send until there is an answer: the server reads
    it as "not reported" and keeps ringing this box, where [] would stop it.
    """
    r = _state["readable"]
    return None if r is None else list(r)


def unreadable(*, now: float | None = None) -> list[str]:
    """The addresses the last probe found this box may not read: Google refused its sign-in, or it holds none.
    canopy-web gives such a box no email of theirs (``mailboxes_unreadable``). Never one it failed to reach."""
    if (time.time() if now is None else now) - _state["probed_at"] > NAMED_SECONDS:
        return []
    return list(_state["unreadable"])


def candidates() -> list[dict]:
    """The mailboxes canopy-web served this box at the last probe (``address``,
    ``agent_slug``): what cred_sync compares the readable list against."""
    return list(_state["candidates"])


def probe_soon() -> None:
    """Re-probe on the next tick (after cred_sync imported a token)."""
    _state["next_at"] = 0.0


def all_mailboxes(cfg) -> dict:
    """``{agent_slug: [{"account", "client", ["query"]}, ...]}`` — every mailbox to read
    this tick. An agent may have several (each readable one is kept, in candidate order).

    The discovered map, with every NON-EMPTY ``runner.json`` entry laid over it:
    an explicit entry is an override for its agent (a custom query, a pinned
    client), so it wins — and replaces that agent's list. An empty entry overrides nothing.
    """
    return {**_state["discovered"], **{slug: [box] for slug, box in _overrides(cfg).items()}}


def effective_mailboxes(cfg) -> dict:
    """``{agent_slug: {"account", "client", ["query"]}}`` — each agent's FIRST mailbox,
    for callers keyed by agent (due timers, the startup log). Reading mail iterates
    ``all_mailboxes`` so a second mailbox is not skipped."""
    return {slug: boxes[0] for slug, boxes in all_mailboxes(cfg).items() if boxes}


def _overrides(cfg) -> dict:
    """The runner.json ``mailboxes`` entries that actually name a mailbox."""
    return {slug: box for slug, box in (getattr(cfg, "mailboxes", None) or {}).items()
            if isinstance(box, dict) and box.get("account")}


def token_pairs(*, runner=subprocess.run) -> tuple[set[tuple[str, str]] | None, str]:
    """Every stored ``(client, mailbox)`` pair, and why not when it cannot be read.

    Returns ``(None, reason)`` when the token store cannot be listed — gog missing,
    a keyring that wants a TTY, unparseable output. The caller reports every
    candidate as NOT readable then: a box that cannot open its own keyring cannot
    read mail either, and saying "unknown" would keep it being rung for nothing.
    """
    try:
        r = runner(["gog", "auth", "tokens", "list", "--json"],
                   capture_output=True, text=True, timeout=30, **no_window())
    except FileNotFoundError:
        return None, "gog not installed"
    except subprocess.TimeoutExpired:
        return None, "gog auth tokens list timed out (keyring prompt?)"
    if r.returncode != 0:
        return None, (r.stderr or "").strip()[:200] or f"gog exited {r.returncode}"
    try:
        keys = json.loads(r.stdout or "{}").get("keys", [])
    except (ValueError, TypeError, AttributeError):
        return None, "non-JSON from gog auth tokens list"
    pairs: set[tuple[str, str]] = set()
    for key in keys or []:
        # `token:<client>:<mailbox>` — split from the left, exactly twice: a mailbox
        # never contains a colon, so anything after the second one is the mailbox.
        parts = str(key).split(":", 2)
        if len(parts) == 3 and parts[0] == "token" and parts[1] and parts[2]:
            pairs.add((parts[1], parts[2].strip().lower()))
    return pairs, ""


#: Interchangeable with PREFERRED_CLIENT: canopy-web's "Connect Google mailbox"
#: button mints under it (a Web client — the only kind a browser sign-in can use).
FLEET_CLIENTS = (PREFERRED_CLIENT, "canopy-web")


def _client_order(clients: set[str], slug: str) -> list[str]:
    """Search order for the clients holding one mailbox's token: the fleet's two
    clients first, then a legacy client named after the agent, then the rest."""
    head = [c for c in (*FLEET_CLIENTS, slug) if c in clients]
    return head + sorted(c for c in clients if c not in head)


def probe(candidates: list[dict], overrides: dict, *, runner=subprocess.run,
          unreadable: set | None = None) -> tuple[dict, list[str]]:
    """Find which candidates this box can read. Returns ``(discovered, readable)``, and adds to
    ``unreadable`` the ones whose sign-in is missing or was refused.

    ``candidates`` are runner-mailboxes rows (``address``, ``agent_slug``);
    ``overrides`` are the non-empty runner.json entries, probed with their own
    pinned client so the readable list covers them too. Never raises: one line
    per mailbox says what was found.
    """
    from .inbox import search_threads, sign_in_refused

    pairs, why = token_pairs(runner=runner)
    discovered: dict = {}
    readable: set[str] = set()
    refused: set[str] = set() if unreadable is None else unreadable

    def confirm(address: str, client: str) -> str:
        """Empty when ``client`` reads ``address``, else the error."""
        try:
            search_threads(address, client, "in:inbox", 1, runner=runner)
            return ""
        except Exception as exc:  # noqa: BLE001 — a failed probe is an answer, not a crash
            return str(exc)[:200] or type(exc).__name__

    for slug, box in overrides.items():
        address = (box.get("account") or "").strip().lower()
        client = (box.get("client") or "").strip() or PREFERRED_CLIENT
        err = confirm(address, client)
        if err:
            if sign_in_refused([err]):
                refused.add(address)
            logger.info("mailbox %s: runner.json override, but search failed: %s", address, err)
        else:
            readable.add(address)
            logger.info("mailbox %s: readable via client %s (runner.json override)",
                        address, client)

    for row in candidates:
        address = (row.get("address") or "").strip().lower()
        slug = (row.get("agent_slug") or "").strip()
        if not address or not slug or slug in overrides:
            continue
        if pairs is None:
            # A keyring that does not open reads no mail; one that was slow to answer may.
            if "timed out" not in why and "non-JSON" not in why:
                refused.add(address)
            logger.info("mailbox %s: not readable — token store unreadable: %s", address, why)
            continue
        clients = {c for c, m in pairs if m == address}
        if not clients:
            refused.add(address)
            logger.info("mailbox %s: no token", address)
            continue
        errors = []
        for client in _client_order(clients, slug):
            err = confirm(address, client)
            if not err:
                boxes = discovered.setdefault(slug, [])
                if all(b["account"] != address for b in boxes):
                    boxes.append({"account": address, "client": client})
                readable.add(address)
                logger.info("mailbox %s: readable via client %s", address, client)
                break
            errors.append(f"{client}: {err}")
        else:
            if sign_in_refused(errors):
                refused.add(address)
            logger.info("mailbox %s: token but search failed: %s", address, "; ".join(errors))
    return discovered, sorted(readable)


def maybe_probe(cfg, client, *, now_fn=time.time, runner=subprocess.run) -> bool:
    """Re-probe when due (at startup, then every ``mailbox_probe_seconds``).

    Returns whether a probe ran. A candidate list that cannot be fetched keeps
    the last result and retries soon; it never blanks a map that was working.
    """
    now = now_fn()
    if now < _state["next_at"]:
        return False
    try:
        candidates = client.runner_mailboxes()
    except Exception as exc:  # noqa: BLE001 — a config read never breaks the tick
        logger.warning("mailbox probe: could not list candidate mailboxes (%s); "
                       "retrying in %ss", exc, RETRY_SECONDS)
        _state["next_at"] = now + RETRY_SECONDS
        return False
    unread: set[str] = set()
    discovered, found = probe(candidates, _overrides(cfg), runner=runner, unreadable=unread)
    _state.update(discovered=discovered, readable=found, candidates=list(candidates or []),
                  unreadable=sorted(unread - set(found)), probed_at=now,
                  next_at=now + float(getattr(cfg, "mailbox_probe_seconds", 600) or 600))
    return True

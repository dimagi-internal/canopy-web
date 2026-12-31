"""Why is this turn still queued? — said on the turn, in words, not inferred from silence.

A heartbeat is not a claim: the daemon that heartbeats and the app that takes turns can
be different things, and one can be asleep while the other reports in, so a status
surface reading only the heartbeat says a live runner is about to take a turn nobody
is claiming. Two facts are therefore recorded and written onto the turn's own
timeline, as `waiting` events (a kind of their own, so nothing that reacts to
`status` rows — Slack, the chat panel — reacts to these):

- `claim_next_turn` notes WHY a box passed a candidate over (`claim._note_skips`);
- `note_waiting_turns` (a periodic sweep) writes one plain sentence per turn that has
  been queued past `FIRST_NOTE_AFTER`, naming what it is waiting on: a fleet or agent
  hold, the turn ahead, a runner that is up but has not asked for work, runners that
  are offline, paused or signed out, or routing that can never take it.

Throttled: a turn's explanation is re-said only when it changes or `REPEAT_EVERY` has
passed, so a long wait reads as a few lines, not a flood.
"""
from __future__ import annotations

import logging
from datetime import datetime, timedelta

from django.db.models import Q
from django.utils import timezone

from . import capacity, claim
from .ledger import append_events
from .models import FleetHold, Turn, TurnEvent
from .routing_orders import STARVED_HOLD_SECONDS

logger = logging.getLogger(__name__)

#: A turn is explained once it has been queued this long (a healthy one is claimed in seconds).
FIRST_NOTE_AFTER = timedelta(seconds=120)
#: An unchanged explanation is repeated this often.
REPEAT_EVERY = timedelta(minutes=10)
#: A runner that has not asked for work for this long is not "about to take" anything.
STALE_POLL = timedelta(minutes=3)
#: Turns explained per sweep tick.
PER_TICK = 40


def _ago(delta: timedelta) -> str:
    seconds = max(int(delta.total_seconds()), 0)
    if seconds < 90:
        return f"{seconds}s"
    minutes = seconds // 60
    if minutes < 120:
        return f"{minutes}m"
    return f"{minutes // 60}h{minutes % 60:02d}m"


def _claim_held(runner) -> str:
    """The runner's own reason for not claiming, from its last health report: the
    `claim` check, when it is warn or fail ("not claiming for 1h22m: / has 0.6 GiB
    free < 2.0 GiB floor"). Empty when the box reports none. A box that stops itself
    keeps heartbeating, so without this the turn reads as a box that is asleep."""
    checks = (getattr(runner, "health", None) or {}).get("checks") or []
    for check in checks:
        if isinstance(check, dict) and check.get("name") == "claim" \
                and check.get("status") in ("warn", "fail") and check.get("detail"):
            return str(check["detail"])
    return ""


def _held_until_after(turn: Turn, polled: datetime) -> bool:
    """Was `turn` still behind another turn of its conversation when a runner last asked for work?"""
    return bool(turn.chat_session_id) and Turn.objects.filter(
        Q(chat_session_id=turn.chat_session_id) | Q(canopy_session_id=turn.chat_session_id),
        claimed_at__isnull=False, finished_at__gte=polled).exclude(pk=turn.pk).exists()


def _runner_phrase(runner, turn: Turn, now: datetime) -> str:
    polled = runner.last_claim_poll_at
    beat = runner.last_heartbeat_at
    seen = f"heartbeat {_ago(now - beat)} ago" if beat else "no heartbeat recorded"
    if runner.setting_up:
        # Before the poll's age: a box mid-restart has not asked for work lately, and
        # that says nothing about whether it is stuck.
        if not runner.ready and runner.ready_note:
            # A box that cannot finish setting up on its own (no Claude login, say)
            # is not "about to take" anything. On 19 Dec 2026 a fleet box sat
            # "setting up for the first time" for 15h with no Claude login, and every
            # queued turn's notice promised it would take the work "as soon as that
            # finishes" while the real blocker (every working box paused) went unsaid.
            return (f"{runner.name} is {runner.setting_up} ({seen}) but cannot finish on its own: "
                    f"{runner.ready_note}.")
        return f"{runner.name} is {runner.setting_up} ({seen}) and takes new turns as soon as that finishes."
    if runner.fleet_id is not None and runner.power != runner.POWER_ON:
        # A switched-off spare (`Runner.wakeable`): its last heartbeat is from before
        # it was stopped, so "has not asked for work for 12h" reads as a broken box.
        return (f"{runner.name} is a switched-off spare; the fleet starts it for work, "
                f"and it has not started yet.")
    if polled is None:
        return (f"{runner.name} is online ({seen}) but canopy has no record of it ever asking for work — "
                f"a heartbeat alone does not take turns, so the app that does may be asleep, stuck or closed.")
    if why := capacity.full(runner, now):
        # Before the poll's age: a full box stops asking, and is neither asleep nor stuck.
        what = (f"is running {why.cap} of {why.cap} turns" if why.cap
                else f"is short of {'disk space' if why.by == capacity.DISK else why.by}")
        return f"{runner.name} is online ({seen}) but full: it {what}. It takes this turn when there is room."
    if (turn.pinned_runner_id is None and now - turn.created_at < timedelta(seconds=STARVED_HOLD_SECONDS)
            and capacity.room_of(runner).low_disk):
        return (f"{runner.name} is online ({seen}) but has a nearly full disk: it leaves new work to a machine that "
                f"can take it for up to {STARVED_HOLD_SECONDS // 60} minutes, then takes it itself.")
    if (runner.fleet_id is not None and turn.pinned_runner_id is None
            and now - turn.created_at < timedelta(seconds=STARVED_HOLD_SECONDS)
            and capacity.room_of(runner).starved):
        return (f"{runner.name} is online ({seen}) but very short of processors: it may leave a new turn to a "
                f"machine with room for up to {STARVED_HOLD_SECONDS // 60} minutes, then takes it itself.")
    quiet = now - polled
    held = _claim_held(runner) if quiet > STALE_POLL else ""
    if held:
        return (f"{runner.name} is online ({seen}) but has stopped taking work by itself: {held}. "
                f"It takes this turn once that clears.")
    if quiet > STALE_POLL:
        return (f"{runner.name} is online ({seen}) but has not asked for work for {_ago(quiet)} "
                f"(last at {polled:%H:%M} UTC). A heartbeat alone does not take turns, so the app that does "
                f"may be asleep, stuck or closed.")
    skipped = TurnEvent.objects.filter(turn=turn, kind="waiting").order_by("-seq")[:10]
    mine = [(e.payload or {}).get("skipped") for e in skipped if (e.payload or {}).get("runner") == runner.name]
    mine = [m for m in mine if m]
    if mine:
        return f"{runner.name} is asking for work and is passing this turn over: {mine[0]}."
    if _held_until_after(turn, polled):
        return (f"The turn ahead of it in the same conversation has just ended, and {runner.name} has not asked "
                f"for work since. It takes this turn when it next does.")
    return (f"{runner.name} asked for work {_ago(quiet)} ago and did not take this turn, and no rule recorded "
            f"why — that would be a bug in the claim, not a setting.")


def _pause_reason(runner) -> str:
    """A paused box's own reason, without the `[box] ` marker a self-pause carries."""
    note = str(getattr(runner, "paused_note", "") or "").strip()
    return note.removeprefix("[box] ").strip()


def _parked_phrase(reach, names: str) -> str:
    """Every runner that could take it is paused: say WHY (the pause's own note, e.g.
    every Claude login at its usage cap) and WHEN it resumes on its own, so the person
    knows whether to wait an hour or until Monday."""
    reasons = []
    for r in reach.runners:
        why = _pause_reason(r)
        if why and why not in reasons:
            reasons.append(why)
    said = f"Every runner that could take it is paused (candidates: {names})"
    said += f": {'; '.join(reasons)}." if reasons else "."
    if reach.held_until is not None:
        said += f" The first resumes on its own at {reach.held_until:%a %d %b %H:%M} UTC."
    else:
        said += " None resumes on its own; a person has to unpause one."
    return said


def _and(*said: str) -> str:
    return " ".join(s if s.endswith(".") else f"{s}." for s in said if s)


def explain(turn: Turn, now: datetime | None = None) -> str:
    """One plain sentence (or two) on what a QUEUED turn is waiting for."""
    now = now or timezone.now()
    if FleetHold.is_held():
        return "The whole fleet is on hold, so no runner claims anything until the hold is released."
    agent = turn.acting_agent
    if agent is not None and getattr(agent, "held", False):
        return f"{agent.slug} is on hold, so none of its turns are claimed until the hold is released."
    reach = claim.turn_reach(turn)
    if reach.behind is not None:
        b = reach.behind
        return (f"Waiting behind turn {str(b.pk)[:8]} ({b.status}) in the same conversation; "
                f"it takes this one when that one ends.")
    names = ", ".join(r.name for r in reach.runners) or "none"
    if reach.kind == claim.LIVE:
        targets = [turn.pinned_runner] if turn.pinned_runner_id else list(reach.runners)
        return " ".join(_runner_phrase(r, turn, now) for r in targets)
    if reach.kind == claim.OFFLINE:
        return _and(f"No runner that could take it is online (candidates: {names}).", reach.reason)
    if reach.kind == claim.PARKED:
        return _and(_parked_phrase(reach, names), reach.reason)
    if reach.kind == claim.SIGNED_OUT:
        return f"Runners are online but {reach.cli or 'the agent CLI'} is signed out on all of them ({names})."
    return _and(reach.reason) or "No runner is set up that could ever take it; the agent's routing needs fixing."


def note_waiting_turns(now: datetime | None = None) -> int:
    """Write an explanation onto every turn queued past FIRST_NOTE_AFTER whose last
    explanation is stale. Returns how many were written. Never raises."""
    now = now or timezone.now()
    written = 0
    try:
        queued = (Turn.objects.filter(status=Turn.QUEUED, created_at__lte=now - FIRST_NOTE_AFTER)
                  .order_by("created_at")[:PER_TICK])
        for turn in queued:
            try:
                why = explain(turn, now)
                last = (TurnEvent.objects.filter(turn=turn, kind="waiting", payload__has_key="why")
                        .order_by("-seq").first())
                if last is not None and (last.payload or {}).get("why") == why \
                        and now - last.ts < REPEAT_EVERY:
                    continue
                append_events(turn, [{"kind": "waiting", "payload": {"why": why}}])
                written += 1
            except Exception:  # noqa: BLE001 — one turn's explanation must not stop the rest
                logger.exception("could not explain queued turn %s", turn.pk)
    except Exception:  # noqa: BLE001
        logger.exception("note_waiting_turns failed")
    return written

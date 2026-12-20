"""Whose move is it — the ONE status a session has for a person, and the supervisor feed.

Decided here, once, and read by everything that shows or acts on it: every session
list row (`SessionOut.attention`, stamped by `session_row.session_out` when the list is
read with `?reply=true`: /ide, the session panel, the supervisor feed and the close
review all read that way), and every push about a session (`apps.push.services`). So
/ide, /supervisor and the phone cannot disagree about a session.

`attention(facts)` → `{move, why, qualifier, blocking, unseen}`:

  move       working | yours | stuck | done — exclusive.
               working  a turn is in flight, or queued for a box that can take it, or
                        the engine says it is running and it wrote something in the
                        last `STALLED_AFTER`.
               yours    the agent ended its turn and handed back (it spoke last, nothing
                        runs or is queued), or a dialog blocks it (`blocking`).
               stuck    work is owed and nothing moves: its runner is paused/offline with
                        a dialog or a turn held up there; the newest turn failed; the
                        engine says running but has been silent past `STALLED_AFTER`; or
                        the person spoke last and no turn picked it up. Needs the person
                        as OPERATOR; `why` says which, in a few words.
               done     explicitly closed: archived, settled/reaped by housekeeping, or a
                        managed child that reported back final after its newest turn
                        started.
  qualifier  on `yours` only: `asks` | `finished` | "" (unknown). From the agent's own
             explicit signal (`Session.handback`, set in the turn it hands back in),
             never from parsing its prose. Unknown stays plain `yours`: a guessed
             "finished" that hid a question is the worst failure this can have.
  blocking   `yours` because a dialog (permission prompt, question) holds the engine.
  unseen     per viewer: the agent has said something since this person last opened the
             session (`SessionSeen`, stamped by the detail read).

PRECEDENCE, first match wins (`attention` is written in this order):

  1. stuck   runner paused/offline AND a dialog or an open turn is held up there
  2. stuck   the newest turn failed because the prompt held unsent text (`prompt_blocked`)
  3. yours   a dialog is up (blocking, qualifier `asks`)
  4. working a turn in flight
  5. working engine running, quiet < STALLED_AFTER
     stuck   engine running, quiet STALLED_AFTER..IDLE_AFTER ("no output for 30+ min")
             (past IDLE_AFTER the engine's flag is not believed: it is not running)
  6. working a turn queued (its box is up, or it has none yet)
  7. done    closed: archived, settled/reaped, or reported back final after its newest turn
  8. stuck   the newest turn failed or was lost
  9. stuck   the person spoke last and nothing picked it up
 10. yours   the agent spoke last
 11. done    nothing has been said in it yet

That is stuck > yours(blocking) > working > yours > done, with two deliberate
refinements: an explicit close (7) outranks the INFERRED stuck/yours below it (a close is
somebody's word; "the agent spoke last" before it is not news), and never the live
evidence above it (a dialog, a parked turn, work in flight).

Auto vs manual is NOT a status. The first turn's mode is provenance (a facet on the row,
and a learning signal in Brain); an auto session a person has since written in is theirs
like any other. What keeps an unattended scheduled run off the feed and the phone is
housekeeping, not the mode: `housekeeping.settle_after_turn` runs on the finishing turn's
own commit and archives one that is clearly done (→ `done`, step 7) or hands one that asks
to its person (→ `yours`); the "is done" push fires minutes later
(`push.services.send_due_session_pushes`) and re-reads this verdict, so it never buzzes
for a run settle closed.

`held(viewer, session)` is the separate question of WHO may act — kept exactly as before
minus the auto hold:
  NOT_YOURS  you may not act in it (`access.can_write`), or it runs on somebody else's
             runner and they did not start it (a cloud box's agent session is its agent
             owner's). It never reaches your feed or your phone, whatever its move.
  PARKED     its runner is paused or offline; with evidence (a dialog or open turn) that is
             `stuck` above, and the feed groups those by runner (one thing to fix).
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from django.utils import timezone

from apps.harness.models import Runner

from . import access, serializers, session_state, staleness, transcript_read
from .models import Session

# The feed verdicts `held` / `feed_status` return.
WAITING = "waiting"
NOT_YOURS = "not_yours"
PARKED = "parked"

# Whose move (`attention`).
WORKING, YOURS, STUCK, DONE = "working", "yours", "stuck", "done"
MOVES = (WORKING, YOURS, STUCK, DONE)
# What the agent said when it handed back (`Session.handback`).
ASKS, FINISHED = "asks", "finished"
HANDBACKS = (ASKS, FINISHED)

#: An engine that says it is running, with no turn in flight, quiet this long is stuck…
STALLED_AFTER = dt.timedelta(minutes=30)
#: …and quiet this long it is not believed at all: it is not running.
IDLE_AFTER = dt.timedelta(hours=24)

#: A person who never opened a session has seen nothing in it — but `SessionSeen` did not
#: exist before this date, so activity before it counts as seen: otherwise every old
#: session would read unseen the day this shipped.
SEEN_TRACKING_SINCE = dt.datetime(2026, 12, 20, tzinfo=dt.UTC)

_TURN_FAILED = ("failed", "lost")  # Turn.FAILED, Turn.LOST


@dataclass(frozen=True)
class Facts:
    """What `attention` reads about one session — each read once by its caller
    (`session_row.session_out` for a list row, `facts_for` for one session)."""

    waiting_on_you: bool = False
    agent_spoke_last: bool = False
    person_spoke_last: bool = False
    in_flight: bool = False
    engine_running: bool = False
    turn_open: bool = False
    #: The bound runner's `live_status`; None when unbound.
    runner_status: str | None = None
    last_activity_at: dt.datetime | None = None
    newest_turn_status: str = ""
    newest_turn_at: dt.datetime | None = None
    prompt_blocked: bool = False
    archived: bool = False
    reap_state: str = ""
    reported_back_at: dt.datetime | None = None
    handback: str = ""
    handback_at: dt.datetime | None = None
    seen_at: dt.datetime | None = None


def _verdict(move: str, why: str = "", *, qualifier: str = "", blocking: bool = False) -> dict:
    return {"move": move, "why": why, "qualifier": qualifier, "blocking": blocking}


def qualifier_of(f: Facts) -> str:
    """The agent's handback signal, when it was given in the newest turn (or there is none)."""
    if f.handback not in HANDBACKS or f.handback_at is None:
        return ""
    if f.newest_turn_at is not None and f.newest_turn_at > f.handback_at:
        return ""  # a turn started since: what it said then is not what it says now
    return f.handback


def move_of(f: Facts, now: dt.datetime | None = None) -> dict:
    """`{move, why, qualifier, blocking}` in the module's precedence (the docstring's table)."""
    now = now or timezone.now()
    parked = f.runner_status is not None and f.runner_status != Runner.ONLINE
    # 1. A box that cannot move holds up a dialog or a turn: fix the box.
    if parked and (f.waiting_on_you or f.turn_open):
        return _verdict(STUCK, "runner paused" if f.runner_status == Runner.PAUSED else "runner offline")
    # 2.
    if f.prompt_blocked:
        return _verdict(STUCK, "your message is held: the prompt had unsent text")
    # 3.
    if f.waiting_on_you:
        return _verdict(YOURS, "waiting on your answer", qualifier=ASKS, blocking=True)
    # 4.
    if f.in_flight:
        return _verdict(WORKING)
    # 5.
    if f.engine_running:
        quiet = now - f.last_activity_at if f.last_activity_at else dt.timedelta(0)
        if quiet < STALLED_AFTER:
            return _verdict(WORKING)
        if quiet < IDLE_AFTER:
            return _verdict(STUCK, "no output for 30+ min")
    # 6.
    if f.turn_open:
        return _verdict(WORKING, "queued")
    # 7.
    if f.archived:
        return _verdict(DONE, "closed")
    if f.reap_state in ("settled", "reaped"):  # ownership.SETTLED / REAPED
        return _verdict(DONE, f.reap_state)
    if f.reported_back_at is not None and (f.newest_turn_at is None or f.reported_back_at >= f.newest_turn_at):
        return _verdict(DONE, "reported back")
    # 8.
    if f.newest_turn_status in _TURN_FAILED:
        return _verdict(STUCK, "last turn failed")
    # 9.
    if f.person_spoke_last:
        return _verdict(STUCK, "your message was never picked up")
    # 10.
    if f.agent_spoke_last:
        return _verdict(YOURS, qualifier=qualifier_of(f))
    # 11.
    return _verdict(DONE, "nothing said yet")


def unseen(f: Facts) -> bool:
    """The agent has said something since this person last opened it."""
    if not (f.agent_spoke_last or f.waiting_on_you) or f.last_activity_at is None:
        return False
    return f.last_activity_at > (f.seen_at or SEEN_TRACKING_SINCE)


def attention(f: Facts, now: dt.datetime | None = None) -> dict:
    """`{move, why, qualifier, blocking, unseen}` for one session and one viewer."""
    return {**move_of(f, now), "unseen": unseen(f)}


def on_feed(viewer, session, verdict: dict) -> str:
    """`SessionOut.feed_status`: WAITING when `verdict` puts the session on `viewer`'s
    feed (`yours` or `stuck`, and theirs to act in); PARKED when it is stuck behind its
    runner (the feed groups those by runner: one box to fix); NOT_YOURS when it would be
    but they may not act in it; "" otherwise."""
    if verdict["move"] not in (YOURS, STUCK):
        return ""
    reason = held(viewer, session)
    if reason == NOT_YOURS:
        return NOT_YOURS
    if verdict["move"] == STUCK and verdict["why"].startswith("runner "):
        return PARKED
    return WAITING


def needs_next_prompt(*, waiting_on_you: bool, agent_spoke_last: bool, running: bool,
                      turn_open: bool = False) -> bool:
    """Blocked on a dialog, or finished with the agent having the last word — the push
    path's cheap pre-check before it reads the whole verdict (`facts_for`)."""
    return waiting_on_you or (agent_spoke_last and not running and not turn_open)


def ran_on_its_own(session) -> bool:
    """`staleness.ran_on_its_own` for a session, from the first claimed turn that
    drove it — provenance (the row's mode facet; housekeeping's settle), never a status."""
    if hasattr(session, "_turn_mode"):
        mode, origin, by_agent = session._turn_mode, session._turn_origin, session._turn_by_agent
    else:
        mode, origin, by_agent = driving_turn(session)
    return staleness.ran_on_its_own(
        mode=mode or "", origin=origin or "", slack_thread=_in_slack_thread(session),
        started_by_agent=bool(by_agent))


def turn_ran_on_its_own(session, turn) -> bool:
    """`staleness.ran_on_its_own` judged by `turn`, the one that drove the session."""
    return staleness.ran_on_its_own(
        mode=turn.turn_mode, origin=turn.origin, slack_thread=_in_slack_thread(session),
        started_by_agent=staleness.turn_started_by_agent(turn))


def _in_slack_thread(session) -> bool:
    return "slack_thread" in (session.metadata or {})


def held(viewer, session, **_legacy) -> str:
    """Why `session` stays off `viewer`'s feed and phone whatever its move: NOT_YOURS when
    they may not act in it, PARKED when its runner is paused or offline, "" otherwise.
    (`auto=` is accepted and ignored: auto is provenance, not a hold.)"""
    # Every card on the feed is one you can answer and close: never one the
    # session's own rule would refuse you. A list marks this once for its page
    # (`session_row.mark_writable`); a push asks for its one session.
    if not may_act(viewer, session):
        return NOT_YOURS
    binding = getattr(session, "runner_binding", None)
    runner = binding.runner if (binding is not None and binding.runner_id) else None
    if runner is not None and not _is_yours(viewer, session, runner):
        return NOT_YOURS
    # Unbound counts as live: a web chat gets its runner on its first send.
    if runner is not None and runner.live_status != Runner.ONLINE:
        return PARKED
    return ""


def facts_for(session, viewer=None) -> Facts:
    """`Facts` for one session in hand, read the way a list row reads them (the push
    path: one session, not a page)."""
    row = transcript_read.prime_page([Session.objects.select_related(
        "runner_binding", "runner_binding__runner").get(pk=session.pk)], reply=True, viewer=viewer)[0]
    binding = getattr(row, "runner_binding", None)
    _reply, agent_last = transcript_read.last_reply_of(row, binding)
    in_flight = session_state.turn_in_flight(row, binding)
    return facts_of(
        row, binding, waiting_on_you=serializers.pending_menu(row) is not None,
        agent_spoke_last=agent_last, in_flight=in_flight,
        engine_running=session_state.engine_running(binding))


def facts_of(session, binding, *, waiting_on_you: bool, agent_spoke_last: bool, in_flight: bool,
             engine_running: bool) -> Facts:
    """`Facts` from a row `transcript_read.prime_page(reply=True)` annotated."""
    runner = binding.runner if (binding is not None and binding.runner_id) else None
    person_last = (not agent_spoke_last) and transcript_read.person_spoke_last(session, binding)
    return Facts(
        waiting_on_you=waiting_on_you,
        agent_spoke_last=agent_spoke_last,
        person_spoke_last=person_last,
        in_flight=in_flight,
        engine_running=engine_running,
        turn_open=session_state.turn_open(session),
        runner_status=runner.live_status if runner is not None else None,
        last_activity_at=transcript_read.last_activity_at(session, binding),
        newest_turn_status=getattr(session, "_newest_turn_status", None) or "",
        newest_turn_at=getattr(session, "_newest_turn_at", None),
        prompt_blocked=bool(getattr(session, "_prompt_blocked", False)),
        archived=session.status == session.ARCHIVED,
        reap_state=session.reap_state or "",
        reported_back_at=session.reported_back_at,
        handback=session.handback or "",
        handback_at=session.handback_at,
        seen_at=getattr(session, "_seen_at", None),
    )


def driving_turn(session) -> tuple[str, str, bool]:
    """(mode, origin, started by an agent) of the first claimed turn that drove
    `session` — the one-row form of `transcript_read.with_driving_turn`."""
    row = (
        transcript_read.with_driving_turn(Session.objects.filter(pk=session.pk))
        .values_list("_turn_mode", "_turn_origin", "_turn_by_agent")
        .first()
    )
    return (row[0] or "", row[1] or "", bool(row[2])) if row else ("", "", False)


def may_act(viewer, session) -> bool:
    """`access.can_write`, from the page's mark when the list made one."""
    marked = getattr(session, "_writable", None)
    if marked is not None:
        return marked
    return getattr(viewer, "is_authenticated", False) and access.can_write(viewer, session)


def _is_yours(viewer, session, runner) -> bool:
    # You started it, or it is on your box. Ownership, not administration: a
    # runner admin may fix a colleague's box, but the conversations on it are
    # still the colleague's. A runner with no owner belongs to nobody's feed
    # (a NULL never means allow — see can_administer_runner).
    #
    # Except on a cloud runner: nobody sits at that box, so a session an agent
    # opened there (a dispatch, a scheduled turn — no creator) is its owner's to
    # drive. Without this a manual cloud session waiting for approval reached no
    # one's feed.
    viewer_id = getattr(viewer, "pk", None)
    if viewer_id is None:
        return False
    if session.created_by_id == viewer_id or runner.owner_id == viewer_id:
        return True
    return (
        runner.kind == Runner.CLOUD
        and session.created_by_id is None
        and session.agent_id is not None
        and session.agent.owner_id == viewer_id
    )

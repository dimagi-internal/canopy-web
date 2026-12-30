"""Whose move is it — the ONE status a session has for a person, and the supervisor feed.

Decided here, once, and read by everything that shows or acts on it: every session
list row (`SessionOut.attention`, stamped by `session_row.session_out` when the list is
read with `?reply=true`: /ide, the session panel, the supervisor feed and the close
review all read that way), and every push about a session (`apps.push.services`). So
/ide, /supervisor and the phone cannot disagree about a session.

`attention(facts)` → `{move, why, qualifier, blocking, running, delayed, unseen}`:

  move       working | yours | done — exclusive. Whose move it is, and nothing else.
               working  canopy or the fleet has it: a turn is in flight, or queued; the
                        engine says it is running; its runner is paused/offline with work
                        held up there ("waiting for <runner>" — the box's owner is told
                        once, per runner: `on_feed` → PARKED); canopy is about to pick up
                        a turn that failed (RESUMING_WHY); or a fault the fleet owns
                        (`delayed`).
               yours    the agent ended its turn and handed back (it spoke last, nothing
                        runs or is queued); something only the person can clear blocks
                        it (`blocking`): a dialog, or their own unsent text in the prompt;
                        or the work they asked for stopped partway and nothing will pick
                        it up (STOPPED_PARTWAY): only a message moves it.
               done     explicitly closed: archived, settled/reaped by housekeeping, or a
                        managed child that reported back final after its newest turn
                        started.
  qualifier  on `yours` only: `asks` | `finished` | "" (unknown). From the agent's own
             explicit signal (`Session.handback`, set in the turn it hands back in),
             never from parsing its prose. Unknown stays plain `yours`: a guessed
             "finished" that hid a question is the worst failure this can have.
  blocking   `yours` because the person must act before anything moves.
  running    something is running right now: a turn in flight, a live engine, or managed
             children. The one fact a spinner or a green dot may show. `working` without
             it means canopy has it but nothing runs yet (queued, waiting for a runner,
             about to be picked up, delayed).
  delayed    on `working` only: a fault the fleet owns, or None — `{kind, why,
             handled_by, investigation_id}`. `kind` is `failed` (the newest turn failed or
             was lost, and no person asked for it: a schedule's run, an agent's), `stalled`
             (the engine says running, silent past `STALLED_AFTER`)
             or `unpicked` (the person spoke last and no turn picked it up). Each opens a
             failure investigation (`auto_debug`: a failed turn on its finish, the other
             two from `faults.sweep`, which also retries what is safe to retry);
             `handled_by` names who holds it, "canopy" when nobody does. A delayed session
             is NEVER on the feed and NEVER pushes the person: /ide shows a small muted
             marker, nothing more.
  unseen     per viewer: the agent has said something since this person last opened the
             session (`SessionSeen`, stamped by the detail read).

PRECEDENCE, first match wins (`move_of` is written in this order):

  0. done    the newest turn is a readiness check (READINESS_CHECK): canopy checking a box,
             whose result is on the runner's page. Running, finished or failed, it is
             nobody's move; `running` still says a turn is in flight. A person who writes
             in it afterwards makes a newer turn, and it is theirs like any other
  1. working runner paused/offline AND a dialog or an open turn is held up there
             ("waiting for <runner>": nothing anyone does in the session lands until
             the box is back, so it is the box's, not the session's)
  2. yours   the newest turn failed because the prompt held unsent text (`prompt_blocked`,
             blocking: send or clear it)
  3. yours   a dialog is up (blocking, qualifier `asks`)
  4. working a turn in flight
  5. working engine running, quiet < STALLED_AFTER
     working engine running, quiet STALLED_AFTER..IDLE_AFTER, delayed `stalled` —
             or "waiting for <runner>" when its box is paused/offline (`_held_or`)
             (past IDLE_AFTER the engine's flag is not believed: it is not running)
  6. working a turn queued (its box is up, or it has none yet)
  7. done    closed: archived, settled/reaped, or reported back final after its newest turn
  8. yours   a person stopped the newest turn (`stopped`): what they typed was withdrawn
             with it, so it is not a message nobody picked up
  9. the newest turn failed or was lost:
     working canopy is about to pick it up by itself (RESUMING_WHY, `faults.retry_plan`)
     yours   a person asked for it (STOPPED_PARTWAY). Its cause is still investigated;
             that repairs canopy, and does not finish their work
     working nobody did: delayed `failed`
 10. the person spoke last:
     working its newest turn just ended, or was open when the words were read: the reply
             may still be landing (LANDING_WHY, `_reply_may_be_landing`)
     working nothing picked it up, delayed `unpicked` — or "waiting for <runner>" when its
             box is paused/offline (`_held_or`)
 11. working managed children it dispatched are still running ("N managed sessions
             running"): the agent ended its turn to wait for them, and they report
             back here — unless the agent handed back explicitly asking (`asks`)
 12. working it is a managed child, and its agent told the conversation managing it that it
             is blocked, during its newest turn (ASKED_PARENT): the question reaches the
             person there, once, if it is theirs at all. Only while that conversation is
             open and still at work (`session_state.prime_asked_parent`)
 13. done    the agent's newest turn answered mail to its team's address, acting on its own
             (ANSWERED_BY_EMAIL): what it had to say went out by email, and there is nothing
             to do here. Not when it handed back asking (`asks`), and not in manual mode,
             where the reply is a draft waiting for a yes. /ide still lists it
 14. yours   the agent spoke last
 15. done    nothing has been said in it yet

That is yours(blocking) > working > yours > done, with two deliberate refinements: a
box that cannot move (1) outranks even a blocking `yours`, and an explicit close (7)
outranks the INFERRED faults and `yours` below it (a close is somebody's word; "the
agent spoke last" before it is not news), never the live evidence above it.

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
  PARKED     its runner is paused or offline. `on_feed` says PARKED only to the box's OWNER,
             and only for a session held up there (precedence 1): /ide and the
             supervisor group those into one notice per runner ("<runner> is offline — N
             sessions wait on it"). Anyone else's box, a cloud box included, tells them
             nothing.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from django.utils import timezone

from apps.harness.models import Runner, Turn

from . import access, serializers, session_state, staleness, transcript_read
from .models import Session

# The feed verdicts `held` / `feed_status` return.
WAITING = "waiting"
NOT_YOURS = "not_yours"
PARKED = "parked"

# Whose move (`attention`).
WORKING, YOURS, DONE = "working", "yours", "done"
MOVES = (WORKING, YOURS, DONE)
# The faults the fleet owns (`attention.delayed.kind`) — never a move.
FAILED, STALLED, UNPICKED = "failed", "stalled", "unpicked"
FAULTS = (FAILED, STALLED, UNPICKED)
FAULT_WHY = {
    FAILED: "last turn failed",
    STALLED: "no output for 30+ min",
    UNPICKED: "your message was never picked up",
}
#: Who holds a fault nobody opened an investigation for.
CANOPY = "canopy"
#: `why` of a session held up behind its paused/offline runner starts with this.
WAITING_FOR = "waiting for "
#: `why` of a session whose newest turn a person stopped.
STOPPED_WHY = "stopped"
#: `why` of a session whose failed turn canopy is about to pick up by itself.
RESUMING_WHY = "picking up where it stopped"
#: `why` of a session whose newest turn just ended and whose reply is not stored yet.
LANDING_WHY = "finishing up"
#: `why` of a session whose person's turn failed or was lost, with nothing coming.
STOPPED_PARTWAY = "stopped partway: send a message to continue"
#: `why` of a session nobody has said anything in yet. /ide keeps such a session of
#: yours in its tree whatever the filters (`NOTHING_SAID`, frontend/src/pages/ide/ideTree.ts).
NOTHING_SAID = "nothing said yet"
#: `why` of a session whose agent just answered mail to its team's address. /ide keeps it in
#: its tree though Done is hidden there (`ANSWERED_BY_EMAIL`, frontend/src/pages/ide/ideTree.ts).
ANSWERED_BY_EMAIL = "answered by email"
#: `why` of a session that is canopy checking whether a box can run an agent (`harness.drills`).
READINESS_CHECK = "readiness check"
#: `why` of a managed child whose agent put its question to the conversation managing it.
ASKED_PARENT = "blocked: asked the session managing it"
#: `why` of the person's own unsent text blocking their message.
PROMPT_HELD = "your message is held: send or clear the text in this session's prompt box"
# What the agent said when it handed back (`Session.handback`).
ASKS, FINISHED = "asks", "finished"
HANDBACKS = (ASKS, FINISHED)

#: An engine that says it is running, with no turn in flight, quiet this long has stalled…
STALLED_AFTER = dt.timedelta(minutes=30)
#: …and quiet this long it is not believed at all: it is not running.
IDLE_AFTER = dt.timedelta(hours=24)

#: A person who never opened a session has seen nothing in it — but `SessionSeen` did not
#: exist before this date, so activity before it counts as seen: otherwise every old
#: session would read unseen the day this shipped.
SEEN_TRACKING_SINCE = dt.datetime(2026, 12, 20, tzinfo=dt.UTC)

_TURN_FAILED = ("failed", "lost")  # Turn.FAILED, Turn.LOST
_CANCELLED = "cancelled"  # Turn.CANCELLED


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
    newest_turn_finished_at: dt.datetime | None = None
    prompt_blocked: bool = False
    #: The newest turn failed and canopy will pick it up by itself; a person asked for it
    #: (`faults.mark_failed`, once per page).
    resuming: bool = False
    asked_by_person: bool = False
    #: The newest turn ended CANCELLED because somebody pressed stop on it.
    stopped: bool = False
    archived: bool = False
    reap_state: str = ""
    reported_back_at: dt.datetime | None = None
    handback: str = ""
    handback_at: dt.datetime | None = None
    seen_at: dt.datetime | None = None
    #: The bound runner's name ("" when unbound), for "waiting for <runner>".
    runner_name: str = ""
    #: The failure investigation holding the newest turn: `(id, handled_by)`, or None
    #: (`faults.mark_investigations`, once per page).
    investigation: tuple[int, str] | None = None
    #: Its open managed children with a turn queued or in flight
    #: (`session_state.prime_children_working`, once per page).
    children_working: int = 0
    #: A managed child that reported itself blocked to its open parent in its newest turn
    #: (`session_state.prime_asked_parent`, once per page).
    asked_parent: bool = False
    #: A team email's session (`transcript_read.with_team_mail`) whose newest turn answered mail in auto mode.
    answered_team_mail: bool = False
    #: The newest turn is a readiness check (`harness.drills.drill_turns`).
    readiness_check: bool = False


def _verdict(move: str, why: str = "", *, qualifier: str = "", blocking: bool = False,
             running: bool = False, delayed: dict | None = None) -> dict:
    return {"move": move, "why": why, "qualifier": qualifier, "blocking": blocking, "running": running,
            "delayed": delayed}


def _delayed(f: Facts, kind: str) -> dict:
    """`working`, with the fault the fleet owns and who holds it."""
    inv_id, by = f.investigation if f.investigation else (None, CANOPY)
    return _verdict(WORKING, delayed={"kind": kind, "why": FAULT_WHY[kind], "handled_by": by or CANOPY,
                                      "investigation_id": inv_id})


def _held_or(f: Facts, kind: str, parked: bool) -> dict:
    """A stall or an unpicked message on a box that is paused or offline is the box's,
    not a fault: the session is held up behind it ("waiting for jj-laptop", the per-runner
    notice precedence 1 gives its owner), not "delayed — canopy is on it" with nothing
    for anyone to do. A laptop that parks itself at a usage cap
    (`hooks.pause_for_usage_limit`) lands here."""
    if parked:
        return _verdict(WORKING, WAITING_FOR + (f.runner_name or "its runner"))
    return _delayed(f, kind)


def _reply_may_be_landing(f: Facts, now: dt.datetime) -> bool:
    """Who spoke last cannot yet say that nobody picked the message up: the newest turn
    ended DONE less than `staleness.DONE_LANDING_GRACE` ago (its rows can trail it), or was
    still open when the words were read. The turn's status here comes from the same query as
    the last speaker; `turn_open` is a later read, so a turn that finishes between the two
    is open in one and closed in the other."""
    if f.newest_turn_status in Turn.NON_TERMINAL:
        return True
    return (f.newest_turn_status == Turn.DONE and f.newest_turn_finished_at is not None
            and now - f.newest_turn_finished_at < staleness.DONE_LANDING_GRACE)


def qualifier_of(f: Facts) -> str:
    """The agent's handback signal, when it was given in the newest turn (or there is none)."""
    if f.handback not in HANDBACKS or f.handback_at is None:
        return ""
    if f.newest_turn_at is not None and f.newest_turn_at > f.handback_at:
        return ""  # a turn started since: what it said then is not what it says now
    return f.handback


def move_of(f: Facts, now: dt.datetime | None = None) -> dict:
    """`{move, why, qualifier, blocking, running, delayed}` in the module's precedence (the docstring's table)."""
    now = now or timezone.now()
    # 0. canopy checking a box: never anyone's to answer, whatever became of it.
    if f.readiness_check:
        return _verdict(DONE, READINESS_CHECK, running=f.in_flight)
    parked = f.runner_status is not None and f.runner_status != Runner.ONLINE
    # 1. A box that cannot move holds up a dialog or a turn: its owner fixes the box.
    if parked and (f.waiting_on_you or f.turn_open):
        return _verdict(WORKING, WAITING_FOR + (f.runner_name or "its runner"))
    # 2. Only the person can clear their own unsent text.
    if f.prompt_blocked:
        return _verdict(YOURS, PROMPT_HELD, blocking=True)
    # 3.
    if f.waiting_on_you:
        return _verdict(YOURS, "waiting on your answer", qualifier=ASKS, blocking=True)
    # 4.
    if f.in_flight:
        return _verdict(WORKING, running=True)
    # 5.
    if f.engine_running:
        quiet = now - f.last_activity_at if f.last_activity_at else dt.timedelta(0)
        if quiet < STALLED_AFTER:
            return _verdict(WORKING, running=True)
        if quiet < IDLE_AFTER:
            return _held_or(f, STALLED, parked)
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
    # 8. Stop cancels every live turn on the session, the queued message behind the
    # running one too (`control.cancel_session_turns`): the person withdrew it.
    if f.stopped:
        return _verdict(YOURS, STOPPED_WHY)
    # 9.
    if f.newest_turn_status in _TURN_FAILED:
        if f.resuming:
            return _verdict(WORKING, RESUMING_WHY)
        return _verdict(YOURS, STOPPED_PARTWAY) if f.asked_by_person else _delayed(f, FAILED)
    # 10.
    if f.person_spoke_last:
        if _reply_may_be_landing(f, now):
            return _verdict(WORKING, LANDING_WHY)
        return _held_or(f, UNPICKED, parked)
    # 11. The agent dispatched managed work and ended its turn to wait for it: the
    # children report back here, so nothing is the person's yet — unless it asked.
    if f.children_working and qualifier_of(f) != ASKS:
        return _verdict(WORKING, children_why(f.children_working), running=True)
    # 12. The parent's agent has the question (even one handed back as `asks`): it answers,
    # or puts it to the person in its own conversation.
    if f.asked_parent:
        return _verdict(WORKING, ASKED_PARENT)
    # 13. One email to a team wakes every agent of it: each answers by email, not here.
    if f.agent_spoke_last and f.answered_team_mail and qualifier_of(f) != ASKS:
        return _verdict(DONE, ANSWERED_BY_EMAIL)
    # 14.
    if f.agent_spoke_last:
        return _verdict(YOURS, qualifier=qualifier_of(f))
    # 15.
    return _verdict(DONE, NOTHING_SAID)


def children_why(n: int) -> str:
    """`why` of a session waiting on its running managed children."""
    return f"{n} managed session{'' if n == 1 else 's'} running"


def unseen(f: Facts) -> bool:
    """The agent has said something since this person last opened it."""
    if not (f.agent_spoke_last or f.waiting_on_you) or f.last_activity_at is None:
        return False
    return f.last_activity_at > (f.seen_at or SEEN_TRACKING_SINCE)


def attention(f: Facts, now: dt.datetime | None = None) -> dict:
    """`{move, why, qualifier, blocking, running, delayed, unseen}` for one session and one viewer."""
    return {**move_of(f, now), "unseen": unseen(f)}


def on_feed(viewer, session, verdict: dict) -> str:
    """`SessionOut.feed_status`: WAITING when `verdict` puts the session on `viewer`'s
    feed (`yours`, and theirs to act in); NOT_YOURS when it is `yours` but they may not
    act in it; PARKED when it waits on `viewer`'s OWN paused/offline runner (precedence
    1: the one per-runner notice, never a card); "" otherwise — every `working`
    session, a delayed one included, and anyone else's box."""
    if verdict["move"] == WORKING:
        return PARKED if verdict["why"].startswith(WAITING_FOR) and _own_runner(viewer, session) else ""
    if verdict["move"] != YOURS:
        return ""
    return NOT_YOURS if held(viewer, session) == NOT_YOURS else WAITING


def _own_runner(viewer, session) -> bool:
    """The session's bound runner is `viewer`'s own box (its owner — not its admin, and
    a cloud box nobody owns is nobody's)."""
    binding = getattr(session, "runner_binding", None)
    runner = binding.runner if (binding is not None and binding.runner_id) else None
    viewer_id = getattr(viewer, "pk", None)
    return runner is not None and viewer_id is not None and runner.owner_id == viewer_id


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


def held(viewer, session, *, drives: bool = False, **_legacy) -> str:
    """Why `session` stays off `viewer`'s feed and phone whatever its move: NOT_YOURS when
    they may not act in it, PARKED when its runner is paused or offline, "" otherwise.
    `drives`: they are who drives it (`reopened.writer`), so it is theirs on anybody's box.
    (`auto=` is accepted and ignored: auto is provenance, not a hold.)"""
    # Every card on the feed is one you can answer and close: never one the
    # session's own rule would refuse you. A list marks this once for its page
    # (`session_row.mark_writable`); a push asks for its one session.
    if not may_act(viewer, session):
        return NOT_YOURS
    binding = getattr(session, "runner_binding", None)
    runner = binding.runner if (binding is not None and binding.runner_id) else None
    if runner is not None and not drives and not _is_yours(viewer, session, runner):
        return NOT_YOURS
    # Unbound counts as live: a web chat gets its runner on its first send.
    if runner is not None and runner.live_status != Runner.ONLINE:
        return PARKED
    return ""


def facts_for(session, viewer=None) -> Facts:
    """`Facts` for one session in hand, read the way a list row reads them (the push
    path: one session, not a page)."""
    return facts_for_page([Session.objects.select_related(
        "runner_binding", "runner_binding__runner").get(pk=session.pk)], viewer=viewer)[0]


def facts_for_page(sessions, viewer=None) -> list[Facts]:
    """`Facts` for each of `sessions` (loaded with `runner_binding__runner`), primed in
    one pass over the page — `faults.sweep` reads many sessions this way."""
    out = []
    for row in transcript_read.prime_page(list(sessions), reply=True, viewer=viewer):
        binding = getattr(row, "runner_binding", None)
        _reply, agent_last = transcript_read.last_reply_of(row, binding)
        in_flight = session_state.turn_in_flight(row, binding)
        out.append(facts_of(
            row, binding, waiting_on_you=serializers.pending_menu(row) is not None,
            agent_spoke_last=agent_last, in_flight=in_flight,
            engine_running=session_state.engine_running(binding)))
    return out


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
        newest_turn_finished_at=getattr(session, "_newest_turn_finished_at", None),
        prompt_blocked=bool(getattr(session, "_prompt_blocked", False)),
        resuming=bool(getattr(session, "_resuming", False)),
        asked_by_person=bool(getattr(session, "_asked_by_person", False)),
        stopped=(getattr(session, "_newest_turn_status", None) == _CANCELLED
                 and bool(getattr(session, "_newest_turn_stopped", False))),
        archived=session.status == session.ARCHIVED,
        reap_state=session.reap_state or "",
        reported_back_at=session.reported_back_at,
        handback=session.handback or "",
        handback_at=session.handback_at,
        seen_at=getattr(session, "_seen_at", None),
        runner_name=runner.name if runner is not None else "",
        investigation=getattr(session, "_investigation", None),
        children_working=int(getattr(session, "_children_working", 0) or 0),
        asked_parent=bool(getattr(session, "_asked_parent", False)),
        answered_team_mail=bool(getattr(session, "_team_mail_via", None)
                                and getattr(session, "_newest_turn_auto_mail", False)),
        readiness_check=bool(getattr(session, "_newest_turn_drill", False)),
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

"""Faults on a session — what canopy picks up by itself, who has each, and the sweep.

A session whose engine went silent mid-run, whose person's message no turn ever picked up,
or whose unattended run failed is not the person's move: they cannot fix any of it. So
`feed.move_of` calls such a session `working` with a `delayed` marker
(`{kind, why, handled_by, investigation_id}`), never puts it on the feed and never pushes
about it, and this module sees that someone does have it:

* **failed** — a failed (or lost) turn already opens a failure investigation on its own
  finish (`harness.auto_debug.on_turn_failed`). That finds the cause; it does not finish the
  work. Canopy picks the work up by itself once (`RETRIED`), where that is safe:
    - its message never reached the transcript (the runner says `landed: no`): queued again,
      as itself. Nothing ran, so nothing is repeated;
    - a person's chat whose run was cut off with nobody asking (`turn_status.cut_off`): a new
      turn carries on (`carry_on.after_cut_off`), told to check what its last step did first;
    - the same when its runner ran out of Claude usage part way (`turn_status.capped`): the new
      turn waits with its session for that runner, which starts again by itself once a login works.
  Until then the session reads `feed.RESUMING_WHY`. When neither applies, or the second try
  failed too, a person's session is theirs (`feed.STOPPED_PARTWAY`): only a message moves it.
  A lost turn is never picked up here: its computer went silent, and may still be running it.
* **stalled** — the engine says it is running, no turn is in flight, and it has written
  nothing for `feed.STALLED_AFTER`. Nothing finishes, so nothing reports it: `sweep` opens
  the investigation (`auto_debug.on_turn_troubled`, against its newest turn).
* **unpicked** — the person spoke last and no turn picked it up (never judged while the
  newest turn's reply may still be landing, `feed.LANDING_WHY`). `sweep` opens the
  investigation; a newest turn of the person's that was dropped unclaimed (`missed`: it
  waited too long for a computer) is offered again, once.

Each investigation is deduplicated per session and incident: its fingerprint names the
session and the turn, and a turn already in an investigation is not reported again. The
debugger agent's brakes (fleet-wide caps, a failed debug turn never starting another)
apply as for any failure.

`handled_by` is who holds that investigation: the debugger agent while it is with the
fleet, the person it was handed to once escalated, and "canopy" when there is none (auto
debug is off, the conversation is sensitive or on a personal project, or it has no turn).
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import logging

from django.db import transaction
from django.db.models import F, Q
from django.utils import timezone

from apps.harness import initiator as who
from apps.harness import sensitivity
from apps.harness.models import AgentSchedule, FailureInvestigation, RunnerDrill, Turn

from . import feed, staleness
from .models import Session

logger = logging.getLogger(__name__)

#: How far back the sweep looks for sessions with a fault.
LOOK_BACK = feed.IDLE_AFTER
#: Sessions the sweep reads per pass, newest activity first.
PER_PASS = 200
#: Investigations one pass may open. The rest wait for the next pass.
MAX_OPEN_PER_PASS = 3
#: A turn is retried only this soon after it ended: an old failure is history, not a retry.
RETRY_WITHIN = dt.timedelta(minutes=30)
#: `origin_ref` key a retried turn carries — what makes the retry once only.
RETRIED = "fault_retry"
#: Its value on a cut-off turn whose work could not be started again (the send was refused).
REFUSED = "refused"


# --- who has it ---------------------------------------------------------------------

def handled_by(inv: FailureInvestigation, debugger_name: str) -> str:
    """Who holds `inv`: the person it was handed to, else the debugger agent."""
    if inv.status == FailureInvestigation.ESCALATED and inv.handler is not None:
        h = inv.handler
        return (h.get_full_name() or h.first_name or h.username or feed.CANOPY).strip()
    return debugger_name or feed.CANOPY


def _debugger_name(workspace_slug: str) -> str:
    from apps.harness import auto_debug  # noqa: PLC0415 — auto_debug reaches harness services, which import this app

    agent = auto_debug.debugger_for(workspace_slug)
    return (agent.name or agent.slug) if agent is not None else ""


def investigations_for(turns) -> dict[str, tuple[int, str]]:
    """`{turn id: (investigation id, handled_by)}` for every turn of `turns` — `(id,
    created_at)` pairs — an investigation names; the newest investigation when several do.

    One query, bounded by time rather than by a JSON lookup (`turn_ids` is a list, and
    no array-membership lookup is portable): an investigation naming a turn was last seen
    no earlier than that turn was created."""
    turns = [(str(pk), at) for pk, at in turns if pk]
    if not turns:
        return {}
    wanted = {pk for pk, _ in turns}
    known = [at for _, at in turns if at is not None]
    invs = FailureInvestigation.objects.select_related("handler").order_by("last_seen")
    if known and len(known) == len(turns):
        invs = invs.filter(last_seen__gte=min(known))
    hits = [inv for inv in invs.only("pk", "status", "handler", "turn_ids", "last_seen", "workspace")
            if wanted.intersection(str(t) for t in inv.turn_ids or [])]
    if not hits:
        return {}
    names = {slug: _debugger_name(slug) for slug in {inv.workspace_id for inv in hits}}
    out: dict[str, tuple[int, str]] = {}
    for inv in hits:   # oldest first, so the newest one wins
        for tid in inv.turn_ids or []:
            if str(tid) in wanted:
                out[str(tid)] = (inv.pk, handled_by(inv, names[inv.workspace_id]))
    return out


def mark_investigations(rows) -> list:
    """`rows` (primed with `_newest_turn` / `_newest_turn_at`), each given
    `_investigation`: the investigation holding its newest turn as `(id, handled_by)`, or
    None — once per page, for `feed.Facts.investigation`."""
    rows = list(rows)
    found = investigations_for((getattr(s, "_newest_turn", None), getattr(s, "_newest_turn_at", None))
                               for s in rows)
    for s in rows:
        newest = getattr(s, "_newest_turn", None)
        s._investigation = found.get(str(newest)) if newest else None
    return rows


def mark_failed(rows) -> list:
    """`rows` (primed as for `mark_investigations`, with `_prompt_blocked`), each given
    `_asked_by_person` (its newest turn failed or was lost, and it was a person's
    `persons_run`) and `_resuming` (canopy is about to pick it up by itself) — for
    `feed.Facts`. Nothing is read when no row failed."""
    rows = list(rows)
    pk = Turn._meta.pk.to_python   # the annotation is a raw subquery value: text on SQLite
    failed: dict = {}
    for s in rows:
        s._asked_by_person = s._resuming = False
        if getattr(s, "_newest_turn_status", None) in (Turn.FAILED, Turn.LOST):
            failed.setdefault(pk(s._newest_turn), []).append(s)
    if not failed:
        return rows
    now = timezone.now()
    turns = list(Turn.objects.filter(pk__in=list(failed)).select_related("rides_turn__initiator_user", "initiator_user"))
    runs = {t.pk: _run_of(t, feed.FAILED) for t in turns}
    persons = set(Turn.objects.filter(pk__in=[r.pk for r in runs.values()]).filter(staleness.person_turn_q())
                  .values_list("pk", flat=True))
    for turn in turns:
        run = runs[turn.pk]
        for s in failed[turn.pk]:
            s._asked_by_person = run.pk in persons or _canopys_message_in_a_persons_chat(s, run)
            s._resuming = bool(retry_plan(s, turn, feed.FAILED, now))
    return rows


def count_for(session) -> int:
    """How many of `session`'s turns were faults: they failed or were lost, or a failure
    investigation names them (a stall, a message never picked up, a stop mid-work)."""
    turns = list(staleness.driving_turns_of(session).values_list("pk", "status", "created_at"))
    if not turns:
        return 0
    failed = {str(pk) for pk, status, _ in turns if status in (Turn.FAILED, Turn.LOST)}
    named = set(investigations_for((pk, at) for pk, _, at in turns))
    return len(failed | named)


# --- the sweep ----------------------------------------------------------------------

def sweep(now: dt.datetime | None = None) -> dict:
    """One pass: every recent session with a fault the fleet owns is retried where that is
    safe, else handed to an investigation. Returns `{"retried": n, "opened": n}`. Never
    raises on one session's account."""
    now = now or timezone.now()
    since = now - LOOK_BACK
    candidates = (
        Session.objects.filter(status=Session.ACTIVE, content_deleted_at__isnull=True)
        .filter(Q(runner_binding__last_interacted_at__gte=since) | Q(turns__created_at__gte=since))
        .select_related("runner_binding", "runner_binding__runner")
        .distinct().order_by("-updated_at")[:PER_PASS]
    )
    rows = list(candidates)
    retried = opened = 0
    for session, facts in zip(rows, feed.facts_for_page(rows), strict=True):
        try:
            verdict = feed.move_of(facts, now)
            delayed = verdict["delayed"]
            if not delayed and verdict["why"] != feed.RESUMING_WHY:
                continue
            turn = staleness.driving_turns_of(session).order_by("-created_at").first()
            if retry(session, turn, delayed["kind"] if delayed else feed.FAILED, now):
                retried += 1
                continue
            if (delayed and delayed["investigation_id"] is None and delayed["kind"] in (feed.STALLED, feed.UNPICKED)
                    and opened < MAX_OPEN_PER_PASS and investigate(session, turn, delayed["kind"])):
                opened += 1
        except Exception:  # noqa: BLE001 — one session must not stop the rest
            logger.exception("faults: could not look at session %s", session.pk)
    return {"retried": retried, "opened": opened}


def retry_plan(session, turn: Turn | None, kind: str, now: dt.datetime) -> str:
    """How `retry` would pick `turn` up — "retried" (a failed turn whose message never
    reached the transcript), "resumed" (a person's chat turn cut off mid-work) or "reoffered"
    (a person's turn dropped before any box claimed it) — or "" when it would not. Reads only:
    the session's verdict (`mark_failed`) and the `stuck_message` alert source ask it, so a
    person is not told about a fault canopy is about to pick up."""
    from apps.harness import auto_debug  # noqa: PLC0415 — auto_debug reaches harness services, which import this app
    from apps.harness.services import stop_asked  # noqa: PLC0415 — harness services import this app

    asked, turn = turn, _run_of(turn, kind)
    if turn is None or turn.job or turn.rides_turn_id or turn.finished_at is None:
        return ""
    ref = turn.origin_ref if isinstance(turn.origin_ref, dict) else {}
    if ref.get("trigger_kind") == AgentSchedule.MAILBOX:
        return ""   # its mail goes to that trigger's next turn (`mailbox_trigger.take_back`): run again too, it is done twice
    if ref.get(RETRIED) or now - turn.finished_at > RETRY_WITHIN:
        return ""
    if kind == feed.FAILED and turn.status == Turn.FAILED:
        if getattr(session, "_prompt_blocked", False):
            return ""
        if turn is asked and auto_debug.landed(turn) == "no":
            how = "retried"
        elif _resumable(session, turn):
            how = "resumed"
        else:
            return ""
    elif kind == feed.UNPICKED and turn.status == Turn.MISSED and turn.claimed_at is None:
        if not Turn.objects.filter(pk=turn.pk).filter(staleness.person_turn_q()).exists():
            return ""   # a schedule's missed tick is not re-run: the next one comes
        how = "reoffered"
    else:
        return ""
    if (auto_debug.is_debug_turn(turn) or stop_asked(turn)
            or RunnerDrill.objects.filter(turn=turn).exists()):
        return ""
    return how


def _run_of(turn: Turn | None, kind: str) -> Turn | None:
    """The run a failure is about: a message typed into a running turn failed with that turn."""
    return turn.rides_turn if turn is not None and kind == feed.FAILED and turn.rides_turn_id else turn


def persons_run(session, turn: Turn) -> bool:
    """Is a person waiting on what `turn` was doing? They asked for it, or it was canopy's own
    message (a child finished, a child asks) in a chat they talk in."""
    return (Turn.objects.filter(pk=turn.pk).filter(staleness.person_turn_q()).exists()
            or _canopys_message_in_a_persons_chat(session, turn))


def _canopys_message_in_a_persons_chat(session, turn: Turn) -> bool:
    return (turn.initiator_kind == who.SYSTEM and turn.origin == Turn.ORIGIN_CANOPY_WEB_CHAT
            and turn.initiator_user_id is not None
            and staleness.driving_turns_of(session).filter(staleness.person_turn_q()).exists())


def _resumable(session, turn: Turn) -> bool:
    """`turn` was cut off with nobody asking, or by its runner's Claude usage limit, in a chat a person is waiting on, and they may
    still write there. Mail and Slack answer through their own channel, and a managed child's
    parent is told and starts it again (`child_failed`; not one somebody else took up, `reopened`): neither is
    resumed here."""
    from apps.harness import turn_status  # noqa: PLC0415 — turn_status reaches harness services, which import this app

    from . import carry_on, person_wrote  # noqa: PLC0415 — both reach harness services, which import this app

    return ((turn_status.cut_off(turn) or turn_status.capped(turn)) and not carry_on.went_on_before(turn)
            and not (turn.finished_at and person_wrote.typed_since(session, turn.finished_at)) and may_carry_on_here(session, turn))


def may_carry_on_here(session, turn: Turn) -> bool:
    """May canopy have `session` carry on from `turn` by itself, where it is? (See `_resumable`.) Never in a private
    conversation, never a second time in a row, and only while whoever asked still has an account and may write there."""
    from . import access, ownership, reopened  # noqa: PLC0415 — both reach feed's importers
    from .send import default_origin  # noqa: PLC0415 — send reaches placement, which imports this package

    ref = turn.origin_ref if isinstance(turn.origin_ref, dict) else {}
    if ref.get(RETRIED) or sensitivity.is_sensitive(session):
        return False
    if turn.initiator_user is None or not turn.initiator_user.is_active:
        return False
    return (turn.chat_session_id == session.pk
            and turn.origin == default_origin(session) and (session.ownership != ownership.MANAGED or reopened.by_others(session))
            and persons_run(session, turn)
            and access.can_write(turn.initiator_user, session))


def retried_how(turn: Turn) -> str:
    """"retried" / "reoffered" / "resumed" when `turn` is canopy's own second try, else ""."""
    ref = turn.origin_ref if isinstance(turn.origin_ref, dict) else {}
    how = str(ref.get(RETRIED) or "")
    return "" if how == REFUSED else how


def retry(session, turn: Turn | None, kind: str, now: dt.datetime) -> bool:
    """Pick `turn` up as `retry_plan` says: queue it again, as itself, when nothing of it ran,
    or have a new turn carry on from it when it was cut off. Once only (`RETRIED`), soon after
    it ended, never a job, a debug turn, a drill or a turn somebody asked to stop."""
    from apps.harness.ledger import append_events  # noqa: PLC0415 — ledger imports the services stack
    from apps.harness.requeue import back_in_queue  # noqa: PLC0415 — as above

    how = retry_plan(session, turn, kind, now)
    if not how:
        return False
    if how == "resumed":
        return _resume(session, _run_of(turn, kind))
    ref = turn.origin_ref if isinstance(turn.origin_ref, dict) else {}
    with transaction.atomic():
        moved = Turn.objects.filter(pk=turn.pk, status=turn.status, finished_at=turn.finished_at).update(
            **back_in_queue(attempts=F("attempts") + 1, finished_at=None, result_note="",
                            origin_ref={**ref, RETRIED: how}))
        if not moved:
            return False
        turn.refresh_from_db()
        append_events(turn, [{"kind": "status", "payload": {
            "status": Turn.QUEUED, "requeued_after": f"fault_{kind}", "how": how}}])
    return True


def _resume(session, turn: Turn) -> bool:
    """Send the turn that carries on from `turn`. One the send refuses is marked, so the
    session becomes its person's at once rather than promising a pickup that never comes."""
    from apps.harness import turn_status  # noqa: PLC0415 — as below

    from . import carry_on  # noqa: PLC0415 — carry_on reaches harness services, which import this app

    try:
        with transaction.atomic():
            carry_on.after_cut_off(session, turn, ref={RETRIED: "resumed"}, capped=turn_status.capped(turn))
    except Exception:  # noqa: BLE001 — a refusal (`ValueError`, `HttpError`) or a fault: either way nothing was sent
        logger.exception("faults: could not carry on from turn %s", turn.pk)
        ref = turn.origin_ref if isinstance(turn.origin_ref, dict) else {}
        Turn.objects.filter(pk=turn.pk).update(origin_ref={**ref, RETRIED: REFUSED})
        return False
    return True


def investigate(session, turn: Turn | None, kind: str):
    """Open the failure investigation of this incident (`session`, its newest turn),
    once. None when there is no turn to hang it on, or auto debug keeps none for it."""
    from apps.harness import auto_debug  # noqa: PLC0415 — auto_debug reaches harness services, which import this app

    if turn is None or sensitivity.is_sensitive(session):
        return None
    with transaction.atomic():
        Session.objects.select_for_update(of=("self",)).get(pk=session.pk)   # two passes, one investigation
        if investigations_for([(turn.pk, turn.created_at)]):
            return None
        return auto_debug.on_turn_troubled(turn, kind=f"session-{kind}:{session.pk}:{turn.pk}",
                                           note=_note(session, turn, kind))


def unanswered(inv: FailureInvestigation):
    """The session `inv` was opened on (`investigate`) while the person's message it is about still has no answer: the
    session has not moved since. None otherwise. Closing the session answers nobody, so it counts for nothing here."""
    kind, _, about = (inv.normalized_note or "").partition(":")
    session_id, _, turn_id = about.partition(":")
    if kind not in (f"session-{feed.STALLED}", f"session-{feed.UNPICKED}"):
        return None
    session = Session.objects.select_related("runner_binding", "runner_binding__runner").filter(pk=session_id).first()
    turn = staleness.driving_turns_of(session).order_by("-created_at").first() if session is not None else None
    if turn is None or str(turn.pk) != turn_id or not persons_run(session, turn):
        return None
    verdict = feed.move_of(dataclasses.replace(feed.facts_for(session), archived=False))
    return session if (verdict["delayed"] or {}).get("kind") in (feed.STALLED, feed.UNPICKED) else None


def _note(session, turn: Turn, kind: str) -> str:
    """What the debugger and the alert's readers are told: facts canopy holds, never a
    word the session said."""
    runner = turn.claimed_by.name if turn.claimed_by_id else "no runner"
    if kind == feed.STALLED:
        what = (f"its engine reports the agent running, no turn is in flight, and it has written nothing "
                f"for {int(feed.STALLED_AFTER.total_seconds() // 60)}+ minutes")
        ask = "find out whether the agent process is hung or dead, and get the work moving again"
    else:
        what = "the person's message is the last thing in it and no turn picked it up"
        ask = "find out why the message never reached the agent, and get it delivered"
    return (f"Session {session.pk} is delayed: {what}. Its newest turn is {turn.pk} "
            f"({turn.origin}, {turn.status}, on {runner}). Nobody is told to act on it: the fleet owns this. "
            f"{ask[0].upper()}{ask[1:]}.")


def investigation_path(workspace_slug: str, investigation_id: int) -> str:
    """The page a person opens for an investigation (`/w/<ws>/investigations/<id>`), in the
    workspace of the session it is about: the page's read rule is the session's
    (`harness.api_investigations.investigation_view`), not the debugger's workspace."""
    return f"/w/{workspace_slug}/investigations/{investigation_id}"

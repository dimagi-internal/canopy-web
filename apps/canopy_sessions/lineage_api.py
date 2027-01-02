"""A child session reports back to the conversation it came from (lineage.py); its
ownership changes hands (ownership.py); and the fleet's lineage stats.

Mounted at `/api/canopy-sessions/...` (`apps/api/api.py`), before the `/{session_id}`
routes, so the one-segment `lineage-stats` is not read as a session id.
"""
from __future__ import annotations

import dataclasses
import datetime as dt
import logging
import uuid

from django.db import transaction
from django.http import HttpRequest
from django.utils import timezone
from ninja import Router
from ninja.errors import HttpError

from apps.agents import refusals
from apps.api.auth import session_auth
from apps.api.errors import refusals as declared_refusals
from apps.api.route_gates import gate
from apps.attention import alerts, alerts_api
from apps.harness import initiator as who
from apps.harness import acting_person, provenance, repeat, sensitivity, turn_asker
from apps.harness.models import Turn
from apps.workspaces import links

from apps.workspaces import permissions as perms
from apps.workspaces import services as wsvc

from apps.events import audit

from . import (
    access,
    blocked,
    caller_conversation,
    child_signals,
    close_policy,
    closed_parent,
    held_reports,
    housekeeping,
    lineage,
    out_of_reach,
    ownership,
    ownership_stats,
    reaper,
    reopened,
    send_paths,
)
from . import api as session_api
from .models import Session
from .schemas import (
    CloseWhenFinishedIn,
    DryRunIn,
    HandbackIn,
    HandbackOut,
    LineageStatsOut,
    OwnershipIn,
    ReportBackIn,
    ReportBackOut,
    SessionOut,
    SettleRunIn,
    SweepRowOut,
    SweepRunIn,
    SweepRunOut,
    SweepStateIn,
    SweepStateOut,
)
from .session_row import session_out

router = Router(auth=session_auth, tags=["chat"])
logger = logging.getLogger(__name__)

#: What `set_handback` answers an agent's own turn in a session that takes no handback.
NO_HANDBACK_HERE = (
    "Nothing was marked, and nothing is wrong: this session was not started from a chat or an email, and is not set to "
    "close when finished, so it has no handback to give. Do not call this again in this turn. If another agent manages "
    "this session, report_back_to_parent is how it hears the result or your question.")
REPORT_VIA = "report_back"
#: A managed child's close-out relayed to its parent because it did not report back itself.
RELAY_VIA = "report_back_relay"
#: Why an agent's report about a child somebody else took up is refused (`reopened.py`).
TAKEN_UP = ("the conversation this came from closed this session, and somebody else has written in it since, so what is done "
            "here now is theirs and that conversation is not told. Nothing was sent. Answer whoever wrote in your reply "
            "here, and put any question to them. If that conversation should know, they can write it there themselves")
#: Said only to the agent running the turn (`access.own_turn_awaits_session`).
NOT_LINKED_YET = ("this turn's session is not linked to it in canopy yet: its runner links it shortly after "
                  "the turn starts. Nothing was sent; try again shortly with the same turn_id")


@router.post("/lineage/report-back", response={200: ReportBackOut, **declared_refusals(422)},
             summary="Report a session's outcome back to the conversation it came from")
@gate("session-acl", "agent-login", kind="conversation")  # write; or the agent's own live turn
def report_back_to_parent(request: HttpRequest, payload: ReportBackIn):
    """Send this session's outcome to the conversation it was started from — work
    taken offline from a Slack thread (`take_session_offline`), a branch, a
    dispatch. The report becomes a turn in that conversation, run for the person
    whose work this is and shown as your agent's automatic message, never as theirs, and its agent posts it there (in its Slack thread, its web
    chat), so that conversation knows the outcome from then on.

    Use it when the person you are working with says to report back, and ALWAYS when
    you finish a `managed` child session (one an agent dispatched with
    `ownership: managed`): it owns the work to done and reports back to its parent;
    a managed child that goes quiet without reporting back is flagged for a
    decision. Name your session with your `turn_id`; the report is made for that turn's
    person, who must be able to write in the parent conversation. In a
    managed child, your agent's own login reports for it (the turn's agent, or the
    agent that dispatched it, by `turn_id` or `session_id`), accountable to the
    person behind the turn that dispatched it. A person names the session with
    `session_id` and reports themselves.

    `kind` says what the report is, so the parent can tell a finished piece of work from
    one waiting on it: `progress` (an update; the work carries on), `blocked` (it cannot
    go on until someone decides: say what, and the options; send it the moment you are
    stuck, rather than asking a person on this session's own page), `decided` (a call was
    made: say what and by whom) or `final` (the work is finished). Unsaid, `final: false`
    is `progress` and anything else `final`.

    Say `nothing_new_for_person: true` on a `progress` update that only says the work goes on, with nothing the
    person must know, do or answer. Never mark one with a new request or with news the person needs. It then starts no turn there and nobody is written to: the answer's `status` is
    `held`, and that conversation's agent reads it with its next turn. Do not repeat a request you already sent: an
    update that says word for word what your last one said is held too. Any other kind is sent at once whatever this says.

    A `blocked` report keeps the session open until somebody writes in it, and puts it on the list of
    the person behind the work. A closing summary or a `final` sent before that does not end the wait;
    when the question settled itself, report `decided`, then `final`.

    A managed child dispatched by a turn no person stands behind has nobody to post its report for:
    the answer's `status` is then `recorded` instead of `sent`. The child counts as having reported,
    and its outcome is read on its own page, so say it in full in your closing message. `blocked` is
    a 409 there, since nobody would hear it.

    When the conversation a managed child came from is closed, it stays closed, and your report still reaches somebody. It
    goes to the nearest open conversation above that one, if the same person may write there and nobody can read it who
    could not read the closed one: `sent`, and `message` says so. Otherwise it is kept on your session: `recorded`. The
    person behind the work then finds a `final` in their list of what waits for them until they open or close the session,
    and a `blocked` until somebody answers; of any other kind nobody is told. Say it in full in your closing message:
    that is what they open.

    409 for a session that was not started from another conversation, for one whose parent is closed when a person
    reports it themselves, when no agent manages it, or when its person cannot open it, for a session that was closed and that somebody else than its parent then
    wrote in (answer them there; its parent is told again once it writes in it), or for your
    own turn while canopy does not know its session yet (try again shortly); 403 for someone who may not write in the parent.
    Naming no session (`turn_id` or `session_id`) is a 422.
    """
    user = request.user
    managed = _managed_child_of(user, turn_id=payload.turn_id, session_id=payload.session_id)
    own = (access.own_turn_session(user, payload.turn_id)
           if payload.turn_id and managed is None else None)
    agent = None
    writer = None       # who wrote the report, when no person did (`initiator.WRITTEN_BY`)
    if managed is not None:
        child, agent = managed
        asker = report_person(child)
        if asker is None:
            return _record_unposted(child, agent, payload)
        initiator, writer = who.system(via=REPORT_VIA, accountable=asker), who.by_agent(agent)
    elif own is not None:
        turn = Turn.objects.select_related("initiator_user").get(pk=payload.turn_id)
        asker = turn.initiator_user
        if asker is None:
            raise HttpError(409, "reporting back is a person's call, and this turn has no person behind it")
        child = own
        initiator = repeat.limited(who.for_user(asker, via=REPORT_VIA,
                                                assurance=turn.initiator_assurance or who.INTERNAL), turn)
        writer = who.by_agent(turn.acting_agent)
    else:
        child = _session_by(request, turn_id=payload.turn_id, session_id=payload.session_id)
        asker, initiator = user, who.for_request(request, via=REPORT_VIA)
        writer = _written_by_an_agent(request, child, turn_id=payload.turn_id)
    initiator = dataclasses.replace(initiator, written_by=writer)
    try:
        report = report_back(child, asker=asker, summary=payload.summary, final=payload.final, kind=payload.kind,
                             initiator=initiator, agent=agent, nothing_new=payload.nothing_new_for_person)
    except ReportRefusedError as e:
        raise HttpError(e.status, str(e)) from None
    out = {"session_id": child.pk, "parent_session_id": child.parent_session_id, "turn_id": None}
    if report is None:
        reader = _ABOVE if closed_parent.is_closed(child) else "the conversation this came from"
        return {**out, "status": "held",
                "message": f"Kept, and nobody was written to: {reader} reads it with its next "
                           "turn. Report again when something is new, when you are blocked, and when you finish."}
    waits = blocked.is_unanswered(child) and report_kind(payload.kind, final=payload.final) == FINAL
    still = ("this session still counts as blocked: nobody has answered your blocked report, so it stays "
             "open. If the question is settled, report kind `decided` (what was decided, and by whom), then `final`.")
    if report is KEPT:
        return {**out, "status": "recorded", "message": f"{_KEPT_HERE} " + (
            f"But {still}" if waits else _KEPT_SAYS[report_kind(payload.kind, final=payload.final)])}
    went = "" if report.chat_session_id == child.parent_session_id else f" It went to {_ABOVE}."
    return {**out, "status": "sent", "turn_id": report.pk, "message": (
        f"Sent, but {still}{went}" if waits else
        f"Reported back.{went}" if went else "Reported back: the conversation this came from has the outcome.")}


_ABOVE = "the nearest open conversation above the closed one this came from"
_KEPT_HERE = ("Recorded on this session, not posted: the conversation this came from is closed, and no open one above it "
              "may be told.")
_AS_CLOSING = "Say {} in full in your closing message here: that is what they open."
#: What the reporter of a report kept on its own session is told, by its kind.
_KEPT_SAYS = {
    "final": ("The person behind this work finds it, as finished, in their list of what waits for them, until they open or "
              f"close it. {_AS_CLOSING.format('the outcome')}"),
    "blocked": ("The person behind this work finds it, as blocked, in their list of what waits for them, and it stays open "
                f"until somebody answers here. {_AS_CLOSING.format('the question and the options')}"),
    "progress": "It is an update, so nobody is told: report `blocked` if you need a decision, and `final` when it is finished.",
    "decided": "The work goes on, so nobody is told: say the decision again in your `final` report and closing message.",
}


def _record_unposted(child: Session, agent, payload: ReportBackIn) -> dict:
    """Keep on `child` that it reported, with no turn in its parent: nobody stands behind the dispatch to ask for one."""
    kind = report_kind(payload.kind, final=payload.final)
    if not (payload.summary or "").strip():
        raise HttpError(422, "a summary is required: it is what the parent conversation gets")
    if not child.parent_session_id:
        raise HttpError(409, "this session was not started from another conversation, so there is nothing to report "
                        "back to")
    if reopened.by_others(child):
        raise HttpError(409, TAKEN_UP)
    if kind == BLOCKED:
        raise HttpError(409, "no person stands behind the turn that dispatched this session, so nobody would hear that "
                        "it is blocked. Decide it yourself if it is within what you were asked to do; otherwise put "
                        "the question on your board (create_agent_task) and finish the rest")
    lineage.record_report(child, kind=kind, final=kind == FINAL, agent_slug=agent.slug)
    return {"status": "recorded", "session_id": child.pk, "parent_session_id": child.parent_session_id, "turn_id": None,
            "message": "Recorded, not posted: no person stands behind the turn that dispatched this session, so there is "
                       "nobody to post it for. It counts as your report. Say the outcome in full in your closing "
                       "message here: that is where whoever dispatched you reads it."}


@router.post("/lineage/handback", response={200: HandbackOut, **declared_refusals(422)},
             summary="Say what you are handing back: a question, or finished work")
@gate("session-acl", "agent-login", kind="conversation")  # write; or the agent's own live turn
def set_handback(request: HttpRequest, payload: HandbackIn):
    """Call this as you END a turn that hands the conversation back to its person, to say
    which kind of handback it is: `asks` — you need an answer or a decision before you can
    go on; `finished` — the work is done and you need nothing (they glance and close).

    It is how canopy tells "your move: it asks" from "your move: finished" on /ide, the
    supervisor feed and the phone, without guessing from your prose — so say `asks`
    whenever your last message holds a question, even alongside a report. Unsaid, the
    session reads plain "your move", which is safe. It counts only for this turn: the next
    turn in the session makes it unknown again until you say it again.

    Name your session with your `turn_id` (the caller envelope's) — your agent's own login
    may do that for a turn it is running in a chat, on an email, or in a session started to close when finished — or with `session_id` if you may write in it.
    When your question is about an alert, name it in `alert` and put the question, in one line, in `question`:
    every other conversation that reads the alert then knows a person has it. 409 `already-asked` means another one
    asked first: nothing is marked, so don't ask; tell your person it is already with them, and hand back without `alert`.

    `kind: ""` clears it. 409 while canopy does not know your turn's session yet: try again
    shortly. In any other session your own turn runs in (a schedule's, work another agent sent) nothing is marked:
    `recorded: false`, which needs nothing from you. A question about an `alert` is recorded on the alert all the same.
    """
    if payload.alert is not None and (payload.kind != "asks" or not payload.question.strip()):
        raise HttpError(422, "`alert` goes with `kind: asks` and the question itself in `question`")
    session = None
    if payload.turn_id:
        if not payload.session_id and access.own_turn_awaits_session(request.user, payload.turn_id):
            raise HttpError(409, NOT_LINKED_YET)
        session = access.own_handback_session(request.user, payload.turn_id)
    if session is None:
        try:
            session = _session_by(request, turn_id=payload.turn_id, session_id=payload.session_id)
        except HttpError as exc:
            # Every turn's close-out makes this call, and a turn cannot tell which sessions take it.
            own = access.own_unmarked_session(request.user, payload.turn_id) if exc.status_code in (403, 404) else None
            if (own is None or payload.session_id not in ("", str(own.pk))
                    or not _may_see_turn(request, payload.turn_id)):
                raise
            _about_alert(request, payload, own)
            return {"session_id": own.pk, "handback": "", "handback_at": None, "recorded": False,
                    "detail": f"Your question is on the alert. {NO_HANDBACK_HERE}" if payload.alert is not None
                    else NO_HANDBACK_HERE}
    now = timezone.now() if payload.kind else None
    with transaction.atomic():
        Session.objects.filter(pk=session.pk).update(handback=payload.kind, handback_at=now)
        # The turn keeps it too: the session holds only the newest, brain_read counts the history.
        turns = Turn.objects.filter(sensitivity.turns_of_q(session.pk))
        turn = (turns.filter(pk=payload.turn_id) if payload.turn_id
                else turns.filter(pk__in=turns.order_by("-created_at").values("pk")[:1]))
        turn.update(handback=payload.kind)
        _about_alert(request, payload, session)  # refused: the whole handback rolls back, since it is not theirs to ask twice
    return {"session_id": session.pk, "handback": payload.kind, "handback_at": now}


def _about_alert(request: HttpRequest, payload: HandbackIn, session: Session) -> None:
    """Record the question `payload` puts about an alert, or drop `session`'s when it needs no answer any more."""
    if payload.alert is not None:
        alerts_api.ask_about(request, payload.alert, session=session, words=payload.question)
    elif payload.kind != "asks":
        alerts.withdraw_questions(session)


@router.post("/{session_id}/ownership", response={200: SessionOut, **declared_refusals(422)},
             summary="Take over, hand off or hand back a child session")
# write; a hand back is the handoff person's (`ownership.transition`)
@gate("session-acl", kind="conversation")
def set_session_ownership(request: HttpRequest, session_id: uuid.UUID, payload: OwnershipIn):
    """Change who owns a child session. `handoff` with no `handoff_to` is a take over:
    yours to drive from here (anyone who may write in it). `handoff` naming
    `handoff_to` (an email or user id; an agent's login may leave it out for the person
    its turn works for) with a one-line `reason` hands it off. `managed` hands it back to
    the agent whose turn spawned it — only the person it was handed to. Every change is
    in the session's ownership log (`GET /{id}/info`). A closed session, a hand back by
    anyone else, or a hand off with no reason is 422 `ownership_required`."""
    session = session_api._session_or_404(request, session_id)
    handing_back = payload.ownership == ownership.MANAGED and session.handoff_to_id == request.user.pk
    if not handing_back and not access.can_write(request.user, session):
        raise HttpError(403, refusals.cannot_write_message(session, request.user))
    ownership.transition(session, user=request.user, to=payload.ownership,
                         handoff_to=payload.handoff_to, reason=payload.reason)
    return session_out(session, viewer=request.user)


@router.post("/{session_id}/close-when-finished", response={200: SessionOut},
             summary="Say whether a session closes itself when its work is finished")
@gate("session-acl", kind="conversation")  # write
def set_close_when_finished(request: HttpRequest, session_id: uuid.UUID, payload: CloseWhenFinishedIn):
    """`enabled: true` — the session closes itself at the end of a turn in which its work succeeded: its agent said
    `finished` (`set_handback`), the work it was started for is done where canopy knows of it, no session it started is
    still open, and no person wrote in it since this was set. If its agent says `asks`, it goes to its person instead.
    `false` — it stays open until a person closes it. `null` — canopy decides from its last words. Whoever starts a
    session or a turn can set it there (`close_when_finished`). Closing keeps the history; writing in it reopens it."""
    session = session_api._session_or_404(request, session_id)
    if not access.can_write(request.user, session):
        raise HttpError(403, refusals.cannot_write_message(session, request.user))
    close_policy.set_for(session, close_policy.Setting(payload.enabled))
    return session_out(session, viewer=request.user)


@router.get("/lineage-stats", response={200: LineageStatsOut, **declared_refusals(422)}, summary="Child-session ownership, counted by agent")
@gate("logs.read")  # counts over the workspaces where you read the logs; none elsewhere
def lineage_stats(request: HttpRequest, since: dt.datetime | None = None):
    """For the fleet's improvement loop: per owning agent, its child sessions dispatched
    `managed` and `handoff`, closed by its own login, reaped, take-overs and refusals
    (`ownership_required`, `spawn_cap`) since `since` (default 7 days), and, as of now,
    its orphans (managed children gone quiet without reporting back), those waiting on a
    judgment (`reap_state=needs_judgment`) and
    handoffs open longer than `SESSION_HANDOFF_STALE`. Counts only, over the workspaces
    in scope where you hold `logs.read`."""
    since = session_api._aware(since) or (timezone.now() - dt.timedelta(days=7))
    slugs = perms.slugs_with(request.user, perms.LOGS_READ, within=wsvc.request_workspace_slugs(request))
    return {"since": since, "agents": ownership_stats.stats(slugs, since=since)}


# ---- housekeeping by hand (apps/canopy_sessions/housekeeping.py) ----------------
# Each runs the very function its clock runs. The gate: `sessions.operate` (workspace
# admins), or whoever may start a runner's readiness drill (`runner-admin`) for the
# workspaces that box serves (`housekeeping.operator_slugs`); anyone else 403 `not_operator`.

def _run_out(rows, *, dry_run: bool, viewer, keys=()) -> dict:
    return {"dry_run": dry_run, "counts": reaper.counts(rows, keys=keys),
            "rows": [SweepRowOut(**r) for r in housekeeping.rows_out(rows, viewer)]}


@router.post("/reaper/run", response={200: SweepRunOut, **declared_refusals(403, 409, 422)},
             summary="Run the orphan reaper now, or see what it would do")
@gate("sessions.operate", "runner-admin", kind="action")  # housekeeping.operator_slugs
def run_session_reaper(request: HttpRequest, payload: SweepRunIn):
    """The managed-child reaper's own sweep, by hand. It judges progress, not the end of
    the parent turn: a child with a turn in flight is left alone; one that reported back
    and is clearly inert is archived (`reaped`); one quiet for `SESSION_ORPHAN_TTL` without
    reporting back (or reported but not clearly done by then) is marked `needs_judgment`.
    A top-level session a cloud runner holds that has been quiet for
    `SESSION_QUIET_CLOSE_AFTER` with nothing queued, running or waiting on a person is
    archived (`closed_quiet`, its history kept). `dry_run: true` says, per session, what it would do and changes nothing. `session_ids`
    narrows it; `ignore_ttl` drops the quiet window. Over the workspaces where you may run
    the housekeeping. A run that would act
    while the reaper is paused is 409 `reaper_paused`."""
    slugs = housekeeping.require_operator(request)
    rows = housekeeping.run_reaper(dry_run=payload.dry_run, workspace_slugs=slugs,
                                   session_ids=payload.session_ids, ignore_ttl=payload.ignore_ttl,
                                   actor=request.user)
    return _run_out(rows, dry_run=payload.dry_run, viewer=request.user,
                    keys=(ownership.REAPED, ownership.NEEDS_JUDGMENT, housekeeping.QUIET_CLOSED))


def _get_state(request: HttpRequest, sweep: str) -> dict:
    housekeeping.require_operator(request)
    return housekeeping.state(sweep)


def _set_state(request: HttpRequest, sweep: str, payload: SweepStateIn) -> dict:
    housekeeping.require_operator(request)
    before = housekeeping.state(sweep)
    after = housekeeping.set_state(sweep, enabled=payload.enabled, reason=payload.reason, user=request.user)
    audit.note_change(scope=f"session-sweep:{sweep}", before={"enabled": before["enabled"]},
                      after={"enabled": after["enabled"], "reason": after["reason"]})
    return after


@router.get("/reaper/state", response={200: SweepStateOut, **declared_refusals(403, 422)},
            summary="Is the orphan reaper on")
@gate("sessions.operate", "runner-admin")
def get_session_reaper_state(request: HttpRequest):
    """The orphan reaper's kill switch: who turned it off or on, when and why."""
    return _get_state(request, housekeeping.REAPER)


@router.post("/reaper/state", response={200: SweepStateOut, **declared_refusals(403, 422)},
             summary="Pause or resume the orphan reaper")
@gate("sessions.operate", "runner-admin", setting=True)
def set_session_reaper_state(request: HttpRequest, payload: SweepStateIn):
    """Turn the orphan reaper off (`enabled: false`, with a `reason`) or back on. Off, its
    clock does nothing and a run that would act is refused; a dry run still answers. One
    switch for every workspace: it only ever stops housekeeping."""
    return _set_state(request, housekeeping.REAPER, payload)


@router.get("/settle/state", response={200: SweepStateOut, **declared_refusals(403, 422)},
            summary="Is the turn-end settle on")
@gate("sessions.operate", "runner-admin")
def get_session_settle_state(request: HttpRequest):
    """The turn-end settle's kill switch, and whether this deployment runs it at all
    (`configured`, `SESSION_SETTLE_ENABLED`)."""
    return _get_state(request, housekeeping.SETTLE)


@router.post("/settle/state", response={200: SweepStateOut, **declared_refusals(403, 422)},
             summary="Pause or resume the turn-end settle")
@gate("sessions.operate", "runner-admin", setting=True)
def set_session_settle_state(request: HttpRequest, payload: SweepStateIn):
    """Turn the turn-end settle off (`enabled: false`, with a `reason`) or back on. Off,
    neither a turn's end nor its clock settles anything and a run that would act is refused;
    a dry run still answers."""
    return _set_state(request, housekeeping.SETTLE, payload)


@router.post("/settle/run", response={200: SweepRunOut, **declared_refusals(403, 409, 422)},
             summary="Settle finished unattended sessions now, or see what it would do")
@gate("sessions.operate", "runner-admin", kind="action")  # housekeeping.operator_slugs
def run_session_settle(request: HttpRequest, payload: SettleRunIn):
    """The turn-end settle over every top-level session that ran unattended (an agent's
    own scheduled, triggered or inbound work in auto mode, not a person's conversation)
    and was active since `since` (default 24h ago), optionally one `agent`'s: clearly done
    → archived (`settled`); its last reply asks a person something → its agent is asked once
    to put that on the board (`to_board`), and the session closes after that; its agent's process
    exited mid-work, 15 quiet minutes ago or more → a failure investigation, once per
    session (`investigated`); anything else `left_open`. Never a session bound to a Slack
    thread. `dry_run: true` changes nothing. 409 `settle_paused` while it is off."""
    slugs = housekeeping.require_operator(request)
    rows = housekeeping.settle(dry_run=payload.dry_run, since=session_api._aware(payload.since),
                               agent=payload.agent, workspace_slugs=slugs, actor=request.user)
    return _run_out(rows, dry_run=payload.dry_run, viewer=request.user)


@router.post("/handoff-nudges/run", response={200: SweepRunOut, **declared_refusals(403, 422)},
             summary="Nudge stale handoffs now, or see which would be")
@gate("sessions.operate", "runner-admin", kind="action")  # housekeeping.operator_slugs
def run_handoff_nudges(request: HttpRequest, payload: DryRunIn):
    """Every handoff open longer than `SESSION_HANDOFF_STALE` with no turn on it since it
    was handed gets ONE push to its person and rises on their attention list; never a
    second for the same handoff. `dry_run: true` lists them and sends nothing."""
    slugs = housekeeping.require_operator(request)
    rows = housekeeping.nudge_stale_handoffs(dry_run=payload.dry_run, workspace_slugs=slugs,
                                             actor=request.user)
    return _run_out(rows, dry_run=payload.dry_run, viewer=request.user)


@router.post("/{session_id}/settle", response={200: SweepRunOut, **declared_refusals(403, 404, 409, 422)},
             summary="Settle one finished unattended session now, or see what it would do")
@gate("sessions.operate", "runner-admin", kind="action")  # housekeeping.operator_slugs
def settle_session(request: HttpRequest, session_id: uuid.UUID, payload: DryRunIn):
    """The turn-end settle for one session (as `POST /settle/run`). One that is not a
    candidate comes back `skipped`, saying why. 404 for a session outside the workspaces
    where you may run the housekeeping."""
    slugs = housekeeping.require_operator(request)
    if not Session.objects.filter(pk=session_id, workspace_id__in=slugs).exists():
        raise HttpError(404, "no session here that you may run the housekeeping on")
    rows = housekeeping.settle(dry_run=payload.dry_run, session_ids=[session_id], workspace_slugs=slugs,
                               actor=request.user)
    return _run_out(rows, dry_run=payload.dry_run, viewer=request.user)


def _may_see_turn(request: HttpRequest, turn_id: str) -> bool:
    """Whether this request reads that turn by `get_turn`'s own rule: the workspace it is pinned to, and what the
    site it comes from may show."""
    from apps.harness.api import turn_or_404  # noqa: PLC0415 — that module imports this app

    try:
        return turn_or_404(request, uuid.UUID(str(turn_id)), own_chat_ok=True) is not None
    except HttpError:
        return False


def _session_by(request: HttpRequest, *, turn_id: str, session_id: str):
    """A session the caller can open and write in, named by one of its turns or its id."""
    if session_id:
        target = session_id
    elif turn_id:
        try:
            turn = Turn.objects.filter(pk=uuid.UUID(str(turn_id))).first()
        except ValueError:
            turn = None
        target = turn.home_session_id if turn is not None else None
        if target is None and access.own_turn_awaits_session(request.user, turn_id):
            raise HttpError(409, NOT_LINKED_YET)
    else:
        raise HttpError(422, "name the session: turn_id or session_id")
    try:
        session = session_api.readable_sessions(request).filter(pk=target).first() if target else None
    except Exception:  # noqa: BLE001 — a malformed id is just "no such session"
        session = None
    if session is None:
        raise HttpError(404, "no session you can open matches that")
    if not access.can_write(request.user, session):
        raise HttpError(403, refusals.cannot_write_message(session, request.user))
    return session


def _written_by_an_agent(request: HttpRequest, child: Session, *, turn_id: str) -> dict | None:
    """Who wrote a report this request posts for `child` (`initiator.WRITTEN_BY`), or None when a person did,
    from their own browser or script. An agent's session often reaches canopy with a credential that signs in
    as the person (a caller or act-as token, their own token on a laptop), so the report is the agent's when
    the request is not the person's own, is a tool call, or names the turn or session it runs in."""
    grant = acting_person.act_as_grant(request)
    if (acting_person.is_person(request) and not getattr(request, "via_mcp", False)
            and not turn_id and not provenance.requested_parent()):
        return None
    named = turn_asker.serving_turn(request.user)
    agent = (grant.agent if grant is not None else named.acting_agent if named is not None
             else ownership.agent_of_login(request.user)) or child.agent
    return who.by_agent(agent)


def _managed_child_of(user, *, turn_id: str, session_id: str):
    """`(child, agent)` when the caller is an agent's own login working a `managed` child:
    named by `turn_id`, a live turn on it that runs as that agent (or the agent that
    dispatched it); or by `session_id`, as the agent that dispatched it
    (`access.is_managing_agent`). None otherwise — the plain route takes over."""
    agent = ownership.agent_of_login(user)
    if agent is None:
        return None
    if turn_id:
        try:
            pk = uuid.UUID(str(turn_id))
        except ValueError:
            return None
        turn = (Turn.objects.select_related("chat_session", "canopy_session", "agent", "chat_session__agent")
                .filter(pk=pk, status__in=list(Turn.NON_TERMINAL - {Turn.QUEUED})).first())
        child = turn.home_session if turn is not None else None
        if child is None or child.ownership != ownership.MANAGED:
            return None
        runs_as = turn.acting_agent
        works_it = runs_as is not None and runs_as.pk == agent.pk and child.agent_id in (None, agent.pk)
        if not (works_it or child.owner_agent_id == agent.pk):
            return None
    elif session_id:
        try:
            child = Session.objects.filter(pk=uuid.UUID(str(session_id))).first()
        except ValueError:
            return None
        if child is None or not access.is_managing_agent(user, child):
            return None
    else:
        return None
    if not wsvc.is_member(user, child.workspace_id):
        return None
    return child, agent


def report_person(child: Session):
    """Whom a managed child's report is accountable to: the person the turn that dispatched
    it works for, else that turn's own asker when a person. None when nobody stands behind it."""
    return person_behind(child.parent_turn) if child.parent_turn_id else None


def work_person(session: Session):
    """Whose work it is: the person behind the turn that dispatched it, else whoever started it, else
    the owner of its agent."""
    if (behind := report_person(session)) is not None:
        return behind
    by = session.created_by
    if by is not None and by.is_active and ownership.agent_of_login(by) is None:
        return by
    return session.agent.owner if session.agent_id else None


def person_behind(turn):
    """The person `turn` works for, else its own asker when a person; None when nobody active stands behind it, or
    it is scoped to one person: whoever moved it is not who its children report to."""
    if turn_asker.reads_for_of(turn) is not None:
        return None
    person = turn_asker.accountable_person(turn)
    if (person is None and turn.initiator_user_id
            and ownership.agent_of_login(turn.initiator_user) is None):
        person = turn.initiator_user
    return person if person is not None and person.is_active else None


# ---- the report --------------------------------------------------------------

#: `report_back` kept the report on the child: its parent is closed and none above may be told (`closed_parent.py`).
KEPT = object()


class ReportRefusedError(Exception):
    """A report that cannot go: `status` is the HTTP status that says why."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


_CONFINED = ("the conversation this came from is confined to what its caller may ask, so this report is not posted "
             "into it")

#: What a report is (`ReportBackIn.kind`). `final` ends the work (it stamps
#: `Session.reported_back_at`); the others leave it running.
PROGRESS, BLOCKED, DECIDED, FINAL = "progress", "blocked", "decided", "final"
KINDS = (PROGRESS, BLOCKED, DECIDED, FINAL)

#: What the parent's agent is told each kind of report means, and what to do with it.
_STATE = {
    FINAL: "The work there is finished.",
    PROGRESS: "This is an interim update; the work carries on separately.",
    BLOCKED: ("The work there is BLOCKED: it cannot go on until the decision in the report is made. Make "
              "it yourself if it is within what you were asked to do, and send the answer to that session; "
              "otherwise put the question to the person here, plainly, as a decision that is waiting on them, "
              "and pass their answer on."),
    DECIDED: ("A decision was made there, recorded in the report. Say it here as a decision: what was "
              "decided, by whom, and what it changes. The work carries on."),
}

#: What the parent's agent does with what a report asks for, whatever its kind. An agent told only to keep every
#: open question forwards them all as decisions, its own work among them.
_ASKS = ("Before you pass on anything the report asks for, check whether it needs the person. What is within your "
         "own work and authority you answer or do yourself, tell that session, and say here that you did. Put to "
         "the person only what is theirs to decide, in plain words: what it changes for them, and what you recommend.")


#: What the parent's agent says of a report. Every kind but an interim one is passed on whole.
_WHOLE = ("Reply in this conversation with the report below, as its outcome: you may tighten the wording, but keep "
          "every result, decision and link.")
#: An interim one is news, not the outcome: passed on whole, several bury what the person has to do.
_CHANGED = ("Reply in this conversation with two or three lines, not the report: only what changed since the last "
            "update, anything newly needed from the person, and a link to that session for the detail. "
            f"{lineage.NOT_AGAIN} ")
_INTERIM = _CHANGED + "Leave out everything else: the final report carries every result."


#: The same, while the question of an earlier blocked report has no answer (`blocked.py`). That report always reached the
#: parent, and the person finds the wait in their attention list: what an update adds is the check for an answer.
_INTERIM_WAITING = _CHANGED + (
    "The question that session asked in its earlier BLOCKED report here is still waiting for an answer: if it has been "
    "answered here, send the answer to that session and say you did; if it is the person's to answer and they were "
    "never asked, ask them now. The final report carries every result.")


def report_kind(kind: str = "", *, final: bool = True) -> str:
    """The kind a report is: `kind` when given, else `final` or `progress` from `final`."""
    return kind if kind in KINDS else (FINAL if final else PROGRESS)


#: The same, for what was said after a blocked report that nobody has answered (`blocked.py`).
_STILL_BLOCKED = ("The work there is NOT finished: the session told you earlier that it is blocked, nobody has answered, "
                  "and it stays open until somebody does. What follows is only how its agent closed its turn. If the "
                  "decision has been made here, send it to that session; if not, and the person was not told yet, say "
                  "plainly that it is still waiting, and for whom.")


def report_prompt(child: Session, asker, summary: str, *, kind: str = FINAL, agent=None,
                  relayed: bool = False, still_blocked: bool = False, unanswered: bool = False,
                  replaces: int = 0, written_by: dict | None = None, sender: Session | None = None) -> str:
    name = (getattr(asker, "get_full_name", lambda: "")() or getattr(asker, "email", "") or "Someone").strip()
    url = links.scoped_url_or_none(child.workspace_id, f"/sessions/{child.pk}") or ""
    where = f" ({url})" if url else ""
    whose, instead = "from this conversation", ""
    if sender is not None:
        whose = "from another conversation"
        closed = links.scoped_url_or_none(sender.workspace_id, f"/sessions/{sender.pk}") or str(sender.pk)
        instead = (f" That conversation ({closed}) is closed, and it was itself work sent from here, so its report comes "
                   "to you. If you cannot open or answer that session yourself, what it needs is the person's to give "
                   "there: say so here, with its link.")
    state = _STILL_BLOCKED if still_blocked else _STATE[report_kind(kind)]
    if relayed:
        who_said = (f"A session {agent.name if agent is not None else 'an agent'} was managing for "
                    f"{'this' if sender is None else 'another'} conversation{where} closed out its turn "
                    "without reporting back, so canopy relays its close-out here.")
    elif agent is not None:
        who_said = (f"{agent.name} is managing a session dispatched {whose}{where} "
                    "and is reporting its outcome here.")
    elif written_by is not None:
        by = f"its agent, {written_by['name']}," if written_by.get("agent") else "it"
        who_said = (f"{name} took part of {'this' if sender is None else 'another'} conversation into a separate session{where}, and {by} "
                    f"is reporting the outcome here automatically: {name} did not write this.")
    else:
        who_said = (f"{name} took part of this conversation into a separate session{where} "
                    "and is reporting its outcome here.")
    who_said += instead
    head = "REPORT BACK" if kind in (FINAL, PROGRESS) else f"REPORT BACK ({kind.upper()})"
    if replaces:
        state += (f" It replaces {replaces} earlier interim update(s) from that session which had not been read here: "
                  "what they said is in that session. If one asked the person for something, pass that on too.")
    how = _WHOLE if kind != PROGRESS or still_blocked else _INTERIM_WAITING if unanswered else _INTERIM
    if relayed and how is _WHOLE:
        how = f"{how} {lineage.NOT_AGAIN}"
    return (
        f"{head}. {who_said} {state} {how} "
        "The work stays with that session: do not redo it or take it over here unless someone asks you to. "
        f"{_ASKS}{f' {far}' if (far := out_of_reach.note(child)) else ''}\n\n"
        f"<report from_session=\"{child.pk}\">\n{summary.strip()}\n</report>"
    )


@transaction.atomic
def report_back(child: Session, *, asker, summary: str, final: bool = True, kind: str = "", initiator=None,
                agent=None, relayed: bool = False, client_id: str = "", nothing_new: bool = False):
    """Send `child`'s outcome to its parent as a turn there, asked by `asker` — the
    person whose work it is, who must be able to write in the parent. Returns the
    parent's new turn. `kind` is what the report is (`KINDS`; unsaid, `final` decides
    between `final` and `progress`). `initiator` is the asker as this request knows them
    (default: a user report, `REPORT_VIA`), and says who wrote the report when no person did
    (`written_by`); `agent` the agent reporting for a managed
    child; `relayed` a close-out canopy relays for it. A final report stamps
    `Session.reported_back_at`, which tells the reaper the work is done. One sent while the
    child waits for an answer to a blocked report (`blocked.py`) does not: it goes to the parent as
    still blocked, and the child stays open.

    `nothing_new`: it says it has nothing new for the person. An interim update may then, or when it says just what the
    last one the parent was given said, wait for the parent's next
    turn (`held_reports.holds`): it starts none, and None is returned.

    A managed child's report that an agent wrote or canopy relays still arrives when the parent is closed
    (`closed_parent.py`): in the open conversation above it, or on the child itself, and then `KEPT` is returned.

    One report of a child at a time: the row is held from reading what this one overtakes until it is
    recorded, so of two sent at the same moment the later sees the earlier."""
    now = Session.objects.select_for_update(of=("self",)).get(pk=child.pk)
    child.metadata, child.reported_back_at, child.blocked_at = now.metadata, now.reported_back_at, now.blocked_at
    child.content_deleted_at = now.content_deleted_at
    kind = report_kind(kind, final=final)
    unanswered = kind in (FINAL, PROGRESS) and blocked.is_unanswered(child)
    still_blocked = kind == FINAL and unanswered
    if still_blocked:
        kind = BLOCKED
    final = kind == FINAL
    if not (summary or "").strip():
        raise ReportRefusedError(422, "a summary is required: it is what the parent conversation gets")
    parent = child.parent_session if child.parent_session_id else None
    if parent is None:
        raise ReportRefusedError(409, "this session was not started from another conversation, so there "
                                 "is nothing to report back to")
    initiator = initiator or who.for_user(asker, via=REPORT_VIA, assurance=who.INTERNAL)
    automatic = agent is not None or relayed or initiator.written_by is not None
    closed = parent.status == Session.ARCHIVED
    if closed and not (automatic and asker is not None and child.ownership == ownership.MANAGED
                       and asker == report_person(child)):
        raise ReportRefusedError(409, "the conversation this came from is closed")
    if not closed and (asker is None or not access.can_write(asker, parent)):
        raise ReportRefusedError(403, "only someone who can write in the conversation this came from can "
                                 "report back to it")
    # A person who reports it themselves may: that is their own message to the parent.
    if automatic and reopened.by_others(child):
        raise ReportRefusedError(409, TAKEN_UP)
    words = lineage.said(summary) if not sensitivity.is_sensitive(child) else None
    if closed:
        def keep_here():
            return _keep_on_child(child, asker=asker, agent=agent, kind=kind, relayed=relayed,
                                  still_blocked=still_blocked, words=words)

        if (above := closed_parent.above(child, asker)) is None:
            return keep_here()
        try:
            with transaction.atomic():      # refused there after all (its agent's CLI, say): nothing of it stays
                return _post(child, above, closed=parent, asker=asker, summary=summary, kind=kind, final=final,
                             initiator=initiator, agent=agent, relayed=relayed, client_id=client_id, nothing_new=nothing_new,
                             unanswered=unanswered, still_blocked=still_blocked, words=words)
        except (ReportRefusedError, HttpError):
            return keep_here()
    return _post(child, parent, asker=asker, summary=summary, kind=kind, final=final, initiator=initiator, agent=agent,
                 relayed=relayed, client_id=client_id, nothing_new=nothing_new, unanswered=unanswered,
                 still_blocked=still_blocked, words=words)


def _post(child: Session, parent: Session, *, asker, summary: str, kind: str, final: bool, initiator, agent, relayed: bool,
          client_id: str, nothing_new: bool, unanswered: bool, still_blocked: bool, words: list[str] | None,
          closed: Session | None = None):
    """`report_back`, once it may go: `child`'s report as a turn in `parent`, or held for its next one (None).
    `closed`: the conversation it came from, when `parent` is told instead of it."""
    where = parent if closed is not None else None
    if ((nothing_new or child_signals.repeats_last_report(child, words, where))
            and held_reports.holds(child, parent, kind=kind, asker=asker, initiator=initiator)):
        try:
            held_reports.keep(child, parent, asker=asker, initiator=initiator, summary=summary)
        except send_paths.NotInIt as e:
            raise ReportRefusedError(403, str(e)) from None
        except caller_conversation.CallerConversation:
            raise ReportRefusedError(409, _CONFINED) from None
        return None
    # What the child says now overtakes its unread updates; a decision or a new block is about one thing only.
    overtaken = list(child_signals.unread_updates(child, where)) if kind in (FINAL, PROGRESS) or still_blocked else []
    replaces = child_signals.updates_in(child, overtaken)
    try:
        _message, turn = send_paths.send_from(
            "rest", session=parent,
            text=report_prompt(child, asker, summary, kind=kind, agent=agent, relayed=relayed,
                               still_blocked=still_blocked, unanswered=unanswered, replaces=replaces,
                               written_by=initiator.written_by, sender=closed),
            user=asker, client_id=client_id or f"{REPORT_VIA}-{uuid.uuid4().hex}",
            runner_requirements=(), chat_surface=False, initiator=initiator)
    except send_paths.NotInIt as e:
        raise ReportRefusedError(403, str(e)) from None
    except caller_conversation.CallerConversation:
        raise ReportRefusedError(409, _CONFINED) from None
    if any(r.get("turn") == str(turn.pk) for r in (child.metadata or {}).get(lineage.REPORTS_KEY) or []):
        return turn  # the same report sent again (`client_id`): it overtakes nothing, itself least of all
    lineage.record_report(child, kind=kind, final=final, by=asker, turn=turn, relayed=relayed,
                          still_blocked=still_blocked, agent_slug=agent.slug if agent is not None else "",
                          replaces=replaces, words=words)
    child_signals.withdraw_updates(overtaken)
    if final or kind == BLOCKED:
        closed_parent.forget(child)
    return turn


def _keep_on_child(child: Session, *, asker, agent, kind: str, relayed: bool, still_blocked: bool,
                   words: list[str] | None):
    """Nobody can be told of `child`'s report where it came from: record it, for its person's list (`closed_parent.py`)."""
    if not access.can_read(asker, child) or access.is_content_deleted(child):
        raise ReportRefusedError(409, "the conversation this came from is closed, and the person this work is for cannot read "
                                 "it in this session, so nobody would hear it. Put it on your board (create_agent_task)")
    lineage.record_report(child, kind=kind, final=kind == FINAL, by=asker, relayed=relayed, still_blocked=still_blocked,
                          agent_slug=agent.slug if agent is not None else "", words=words)
    if kind == FINAL:
        closed_parent.note(child, words)
    elif kind == BLOCKED:
        closed_parent.forget(child)
    return KEPT


def relay_closeout(turn) -> Turn | None:
    """A managed child's turn is over and closed out (`POST /api/agents/{slug}/turns/`) without its
    agent reporting back since that turn started: relay the close-out (its title and summary, the
    agent's own words about its turn; none for a sensitive one) to the parent, once per
    turn, as a final report, unless the turn reported the work blocked. One that says just what the last one relayed
    said is only recorded (`_relayed_already`). Returns the parent's new turn, or None when there is nothing to
    relay or nobody to relay it to. Never raises: the close-out has already been recorded."""
    try:
        with transaction.atomic():
            return _relay_closeout(turn)
    except Exception:  # noqa: BLE001 — relaying is never worth a failed close-out
        logger.exception("could not relay the close-out of turn %s", getattr(turn, "pk", None))
        return None


def _relayed_already(child: Session, words: str, where: Session | None = None) -> dict | None:
    """The close-out relayed last, when the parent read just these `words` there and nothing came after it: no other
    report, nobody writing in the child, no held update saying more. Else None. Compared as a stop's reply is."""
    last = ((child.metadata or {}).get(lineage.REPORTS_KEY) or [{}])[-1]
    said = lineage.said(words)
    if (not last.get("relayed") or last.get("kind") != (BLOCKED if blocked.is_unanswered(child) else FINAL)
            or not lineage.same_words(last.get("said"), said)):
        return None
    after = held_reports.since(child, dt.datetime.fromtimestamp(last.get("at") or 0, tz=dt.UTC))
    if not all(lineage.same_words(said, lineage.said(row.text)) for row in after):
        return None
    return last if child_signals.heard(child, last.get("turn"), where) is not None else None


def _relay_closeout(turn) -> Turn | None:
    child = turn.home_session
    if child is None or child.ownership != ownership.MANAGED or not child.parent_session_id:
        return None
    if child.reported_back_at is not None and child.reported_back_at >= turn.created_at:
        return None  # it reported back itself during this turn
    parent = child.parent_session
    person = report_person(child)
    if person is None:
        return None
    closed = parent.status == Session.ARCHIVED      # then `report_back` finds who hears it
    if not closed and not access.can_write(person, parent):
        return None
    where = closed_parent.above(child, person) if closed else None
    words = "" if sensitivity.is_sensitive(child) else "\n\n".join(
        part.strip() for part in (turn.report_title or "", turn.report_summary or "") if part.strip())
    # Blocked during this turn and answered since: the answer's own turn is still to come. Blocked and
    # not answered: `report_back` keeps it open.
    answered = (child.blocked_at is not None and child.blocked_at >= turn.created_at
                and not blocked.is_unanswered(child))
    if words and not answered and not reopened.by_others(child) and (last := _relayed_already(child, words, where)):
        # It counts as reported, so the child is closed or left waiting as after any close-out; the parent is not told again.
        if (last.get("at") or 0) < turn.created_at.timestamp():
            agent = turn.acting_agent
            lineage.record_report(child, kind=last["kind"], final=last["kind"] == FINAL, by=person,
                                  turn=Turn.objects.filter(pk=last["turn"]).first(), relayed=True,
                                  still_blocked=last["kind"] == BLOCKED, words=lineage.said(words),
                                  agent_slug=agent.slug if agent is not None else "")
        return None
    summary = words or "(Its close-out carries no words to relay: read the outcome in the session.)"
    try:
        sent = report_back(child, asker=person, summary=summary, final=not answered, relayed=True,
                           agent=turn.acting_agent, client_id=f"{RELAY_VIA}-{turn.pk}",
                           initiator=dataclasses.replace(who.system(via=RELAY_VIA, accountable=person),
                                                         written_by=who.by_agent(turn.acting_agent)))
        return None if sent is KEPT else sent
    except ReportRefusedError:
        return None

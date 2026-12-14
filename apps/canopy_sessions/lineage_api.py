"""A child session reports back to the conversation it came from (lineage.py); its
ownership changes hands (ownership.py); and the fleet's lineage stats.

Mounted at `/api/canopy-sessions/...` (`apps/api/api.py`), before the `/{session_id}`
routes, so the one-segment `lineage-stats` is not read as a session id.
"""
from __future__ import annotations

import datetime as dt
import time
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
from apps.harness import initiator as who
from apps.harness.models import Turn
from apps.workspaces import links

from apps.workspaces import permissions as perms
from apps.workspaces import services as wsvc

from apps.events import audit

from . import access, caller_conversation, housekeeping, lineage, ownership, send_paths
from . import api as session_api
from .models import Session
from .schemas import (
    DryRunIn,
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

REPORT_VIA = "report_back"
_REPORTS_KEPT = 20


@router.post("/lineage/report-back", response={200: ReportBackOut, **declared_refusals(422)},
             summary="Report a session's outcome back to the conversation it came from")
@gate("session-acl", "agent-login", kind="conversation")  # write; or the agent's own live turn
def report_back_to_parent(request: HttpRequest, payload: ReportBackIn):
    """Send this session's outcome to the conversation it was started from — work
    taken offline from a Slack thread (`take_session_offline`), a branch, a
    dispatch. The report becomes a turn in that conversation, asked by the person
    whose work this is, and its agent posts it there (in its Slack thread, its web
    chat), so that conversation knows the outcome from then on.

    Use it when the person you are working with says to report back. Name your
    session with your `turn_id`; the report goes in that turn's person's name, and
    they must be able to write in the parent conversation. A person names the
    session with `session_id` and reports themselves. `final: false` sends an
    interim update; the work carries on.

    409 for a session that was not started from another conversation, or whose
    parent is closed; 403 for someone who may not write in the parent.
    Naming no session (`turn_id` or `session_id`) is a 422.
    """
    user = request.user
    own = access.own_turn_session(user, payload.turn_id) if payload.turn_id else None
    if own is not None:
        turn = Turn.objects.select_related("initiator_user").get(pk=payload.turn_id)
        asker = turn.initiator_user
        if asker is None:
            raise HttpError(409, "reporting back is a person's call, and this turn has no person behind it")
        child = own
        initiator = who.for_user(asker, via=REPORT_VIA,
                                 assurance=turn.initiator_assurance or who.INTERNAL)
    else:
        child = _session_by(request, turn_id=payload.turn_id, session_id=payload.session_id)
        asker, initiator = user, who.for_request(request, via=REPORT_VIA)
    try:
        report = report_back(child, asker=asker, summary=payload.summary, final=payload.final,
                                     initiator=initiator)
    except ReportRefusedError as e:
        raise HttpError(e.status, str(e)) from None
    return {"status": "sent", "message": "Reported back: the conversation this came from has the outcome.",
            "session_id": child.pk, "parent_session_id": child.parent_session_id,
            "turn_id": report.pk if report is not None else None}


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
        raise HttpError(403, refusals.cannot_write_message(session))
    ownership.transition(session, user=request.user, to=payload.ownership,
                         handoff_to=payload.handoff_to, reason=payload.reason)
    return session_out(session, viewer=request.user)


@router.get("/lineage-stats", response={200: LineageStatsOut, **declared_refusals(422)}, summary="Child-session ownership, counted by agent")
@gate("logs.read")  # counts over the workspaces where you read the logs; none elsewhere
def lineage_stats(request: HttpRequest, since: dt.datetime | None = None):
    """For the fleet's improvement loop: per owning agent, its child sessions dispatched
    `managed` and `handoff`, closed by its own login, reaped, take-overs and refusals
    (`ownership_required`, `spawn_cap`) since `since` (default 7 days), and, as of now,
    its orphans still open, those waiting on a judgment (`reap_state=needs_judgment`) and
    handoffs open longer than `SESSION_HANDOFF_STALE`. Counts only, over the workspaces
    in scope where you hold `logs.read`."""
    since = session_api._aware(since) or (timezone.now() - dt.timedelta(days=7))
    slugs = perms.slugs_with(request.user, perms.LOGS_READ, within=wsvc.request_workspace_slugs(request))
    return {"since": since, "agents": ownership.stats(slugs, since=since)}


# ---- housekeeping by hand (apps/canopy_sessions/housekeeping.py) ----------------
# Each runs the very function its clock runs. The gate: `sessions.operate` (workspace
# admins), or whoever may start a runner's readiness drill (`runner-admin`) for the
# workspaces that box serves (`housekeeping.operator_slugs`); anyone else 403 `not_operator`.

def _run_out(rows, *, dry_run: bool, viewer, keys=()) -> dict:
    return {"dry_run": dry_run, "counts": ownership.counts(rows, keys=keys),
            "rows": [SweepRowOut(**r) for r in housekeeping.rows_out(rows, viewer)]}


@router.post("/reaper/run", response={200: SweepRunOut, **declared_refusals(403, 409, 422)},
             summary="Run the orphan reaper now, or see what it would do")
@gate("sessions.operate", "runner-admin", kind="action")  # housekeeping.operator_slugs
def run_session_reaper(request: HttpRequest, payload: SweepRunIn):
    """The orphan reaper's own sweep, by hand: a managed child whose parent turn is over
    and that has idled out `SESSION_ORPHAN_TTL` is archived (`reaped`) when clearly inert,
    else marked `needs_judgment`. `dry_run: true` says, per session, what it would do and
    changes nothing. `session_ids` narrows it; `ignore_ttl` takes an orphan however briefly
    idle. Over the workspaces where you may run the housekeeping. A run that would act
    while the reaper is paused is 409 `reaper_paused`."""
    slugs = housekeeping.require_operator(request)
    rows = housekeeping.run_reaper(dry_run=payload.dry_run, workspace_slugs=slugs,
                                   session_ids=payload.session_ids, ignore_ttl=payload.ignore_ttl,
                                   actor=request.user)
    return _run_out(rows, dry_run=payload.dry_run, viewer=request.user,
                    keys=(ownership.REAPED, ownership.NEEDS_JUDGMENT))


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
    → archived (`settled`); its last reply asks a person something → handed to the person
    who set up its trigger, else its agent's owner (`handed_off`); its agent's process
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


def _session_by(request: HttpRequest, *, turn_id: str, session_id: str):
    """A session the caller can open and write in, named by one of its turns or its id."""
    if session_id:
        target = session_id
    elif turn_id:
        try:
            target = Turn.objects.filter(pk=uuid.UUID(str(turn_id))).values_list(
                "chat_session_id", flat=True).first()
        except ValueError:
            target = None
    else:
        raise HttpError(422, "name the session: turn_id or session_id")
    try:
        session = session_api.readable_sessions(request).filter(pk=target).first() if target else None
    except Exception:  # noqa: BLE001 — a malformed id is just "no such session"
        session = None
    if session is None:
        raise HttpError(404, "no session you can open matches that")
    if not access.can_write(request.user, session):
        raise HttpError(403, refusals.cannot_write_message(session))
    return session


# ---- the report --------------------------------------------------------------

class ReportRefusedError(Exception):
    """A report that cannot go: `status` is the HTTP status that says why."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def report_prompt(child: Session, asker, summary: str, *, final: bool) -> str:
    name = (getattr(asker, "get_full_name", lambda: "")() or getattr(asker, "email", "") or "Someone").strip()
    url = links.scoped_url_or_none(child.workspace_id, f"/sessions/{child.pk}") or ""
    where = f" ({url})" if url else ""
    state = ("The work there is finished." if final
             else "This is an interim update; the work carries on separately.")
    return (
        f"REPORT BACK. {name} took part of this conversation into a separate session{where} "
        f"and is reporting its outcome here. {state} Reply in this conversation with the report "
        "below, as its outcome: you may tighten the wording, but keep every result, decision, link "
        "and open question, and do not pick the work up here unless someone asks you to.\n\n"
        f"<report from_session=\"{child.pk}\">\n{summary.strip()}\n</report>"
    )


def report_back(child: Session, *, asker, summary: str, final: bool = True, initiator=None):
    """Send `child`'s outcome to its parent as a turn there, asked by `asker` — the
    person whose work it is, who must be able to write in the parent. Returns the
    parent's new turn. `initiator` is the asker as this request knows them
    (default: a user report, `REPORT_VIA`)."""
    if not (summary or "").strip():
        raise ReportRefusedError(422, "a summary is required: it is what the parent conversation gets")
    parent = child.parent_session if child.parent_session_id else None
    if parent is None:
        raise ReportRefusedError(409, "this session was not started from another conversation, so there "
                                 "is nothing to report back to")
    if parent.status == Session.ARCHIVED:
        raise ReportRefusedError(409, "the conversation this came from is closed")
    if asker is None or not access.can_write(asker, parent):
        raise ReportRefusedError(403, "only someone who can write in the conversation this came from can "
                                 "report back to it")
    initiator = initiator or who.for_user(asker, via=REPORT_VIA, assurance=who.INTERNAL)
    try:
        _message, turn = send_paths.send_from(
            "rest", session=parent, text=report_prompt(child, asker, summary, final=final),
            user=asker, client_id=f"{REPORT_VIA}-{uuid.uuid4().hex}",
            runner_requirements=(), chat_surface=False, initiator=initiator)
    except send_paths.NotInIt as e:
        raise ReportRefusedError(403, str(e)) from None
    except caller_conversation.CallerConversation:
        raise ReportRefusedError(409, "the conversation this came from is confined to what its caller may ask, so "
                                 "this report is not posted into it") from None
    with transaction.atomic():
        locked = Session.objects.select_for_update().get(pk=child.pk)
        meta = dict(locked.metadata or {})
        meta[lineage.REPORTS_KEY] = (list(meta.get(lineage.REPORTS_KEY) or []) + [{
            "at": time.time(), "by": asker.pk, "final": bool(final),
            "turn": str(turn.pk) if turn is not None else "",
        }])[-_REPORTS_KEPT:]
        locked.metadata = meta
        locked.save(update_fields=["metadata", "updated_at"])
    child.metadata = meta
    return turn

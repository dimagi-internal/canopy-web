"""Django Ninja router for /api/harness/failure-investigations — what the fleet's
debugger agent reads and closes.

`apps/harness/auto_debug.py` opens these when a turn fails and starts a debug
turn whose prompt names one. The debugger (ada) needs to see them and end each
one with exactly one verb: resolve (fixed — closes its alert, silently, or
leaves it quietly pending deploy) or hand off (needs a person — reassigns its
alert to them, the one notification). Every route is an MCP tool by generation
(operationId = the function name), so `list_failure_investigations`,
`get_failure_investigation`, `resolve_failure_investigation` and
`hand_off_failure_investigation` exist with no further step.

Who: the workspace's log readers (admins and up — it is turn content), the
debugger agent's admins, and the debugger's own canopy login
(`auto_debug.can_handle`). An agent one of them dispatched to fix one investigation reads and resolves that one, inside
that turn (`investigation_fixer`). Anyone else gets the uniform 404.
"""
from __future__ import annotations

import uuid

from django.contrib.auth import get_user_model
from django.db import transaction
from django.http import HttpRequest
from ninja import Router
from ninja.errors import HttpError

from apps.agents.models import Agent
from apps.api.auth import session_auth
from apps.api.pagination import Page, clamp_limit, clamp_offset, paginate
from apps.api.route_gates import gate
from apps.attention import alerts_api
from apps.attention.models import Alert
from apps.canopy_sessions import faults
from apps.canopy_sessions.models import Session
from apps.workspaces import services as wsvc

from . import auto_debug, investigation_fixer, investigation_subjects, own_release
from .alerts import left_over, turn_failure
from . import investigation_view as investigation_view_mod
from .models import FailureInvestigation, Turn
from .schemas import (
    FailureInvestigationDetailOut,
    FailureInvestigationOut,
    HandOffInvestigationIn,
    InvestigationStatus,
    InvestigationViewOut,
    ResolveInvestigationIn,
)

router = Router(auth=session_auth, tags=["harness"])


def _visible_slugs(request: HttpRequest, *, listing: bool = False) -> set[str]:
    """Where the caller may handle investigations. A LIST takes the read rule
    (`wsvc.request_workspace_slugs`: a caller in two tenant trees must pin
    one); a by-id gate takes every membership."""
    scope = wsvc.request_workspace_slugs(request) if listing else wsvc.request_member_slugs(request)
    return {s for s in scope if auto_debug.can_handle(request.user, s)}


def _investigation_or_404(request: HttpRequest, investigation_id: int) -> FailureInvestigation:
    inv = FailureInvestigation.objects.filter(pk=investigation_id).first()
    if inv is None or not (inv.workspace_id in _visible_slugs(request)
                           or (inv.is_product and auto_debug.is_investigator(inv, request.user))):
        raise HttpError(404, f"investigation {investigation_id} not found")
    return inv


def _readable_or_404(request: HttpRequest, investigation_id: int) -> tuple[FailureInvestigation, bool]:
    """The investigation, and whether the caller has it only as the agent sent to fix it."""
    try:
        return _investigation_or_404(request, investigation_id), False
    except HttpError:
        inv = FailureInvestigation.objects.filter(pk=investigation_id).first()
        if not investigation_fixer.was_sent(request, inv):
            raise
        return inv, True


@router.get("/", response=Page[FailureInvestigationOut],
            summary="List failure investigations")
@gate("logs.read", "agent-admin")  # log readers, the debugger agent's admins, or the debugger's own login (Agent.user)
def list_failure_investigations(request: HttpRequest, status: InvestigationStatus | None = None,
                                limit: int = 50, offset: int = 0):
    """Turn failures canopy grouped by fingerprint and handed to the debugger
    agent, and the problems products report, handed to each product's agent (`normalized_note`
    `product-problem:<id>`), newest first. `status`: open (a debug turn has it), held (the rate cap
    stopped its turn; it rides along in the next one), debugger_failed (its debug
    turn failed), pending_deploy (fixed by a commit some runner it hit does not
    run yet), resolved, escalated (with a person)."""
    qs = FailureInvestigation.objects.filter(workspace_id__in=_visible_slugs(request, listing=True))
    if status:
        qs = qs.filter(status=status)
    return paginate(qs.order_by("-last_seen", "-id"), offset=clamp_offset(offset), limit=clamp_limit(limit))


@router.get("/{investigation_id}", response=FailureInvestigationDetailOut,
            summary="Get one failure investigation")
@gate("logs.read", "agent-admin")  # or the agent sent to fix it, in that turn (investigation_fixer)
def get_failure_investigation(request: HttpRequest, investigation_id: int):
    """One investigation: the normalized failure, its latest raw note, the recent
    failed turns, the agents and runners it hit, and its debug turn.

    `failed_turns` says, per recent failed turn, which agent, channel, kind of
    caller, profile, mode and runner it was: metadata, never content. Those turns'
    own routes stay behind the chat ACL (a private chat is its people's), so this
    is how the people who debug a failure can still tell one kind of turn from
    another.

    `question` is set when a person has already been asked about its alert and has not answered (as on `get_alert`):
    don't ask them the same again.

    An agent dispatched to fix this one (`enqueue_turn`'s `fixes`) reads it inside that turn; the notes, which
    can quote a conversation, are withheld from it unless it may read the turn they came from, and so is what a person
    was asked."""
    inv, sent = _readable_or_404(request, investigation_id)
    inv.failed_turns = _failed_turns(inv)
    if sent:
        return investigation_fixer.shown(request.user, inv)
    inv.question = alerts_api.question_for(request, Alert.objects.filter(
        kind=turn_failure.KIND, subject_key=turn_failure.subject_key(inv)).first())
    return inv


@router.get("/{investigation_id}/view", response=InvestigationViewOut,
            summary="Read a failure investigation as a person")
@gate("session-acl", "logs.read", "agent-admin")  # a reader of one of its sessions, or whoever handles it
def investigation_view(request: HttpRequest, investigation_id: int):
    """One investigation in words, for its page (`/w/<workspace>/investigations/<id>`): what
    went wrong, when it started, how often it happened, who holds it, its status, the
    investigator's notes once resolved, and the sessions it is about that you may read
    (each with when its message was sent, how it ended and whether canopy retried it).

    Whoever can read one of its sessions sees it, as do the people who handle
    investigations in its workspace and the person it was handed to. Sessions you cannot
    read are only counted (`other_sessions`). Anyone else gets the uniform 404."""
    inv = FailureInvestigation.objects.select_related("handler", "resolved_by").filter(pk=investigation_id).first()
    out = investigation_view_mod.view(request.user, inv) if inv is not None else None
    if out is None:
        raise HttpError(404, "investigation not found")
    return out


def _failed_turns(inv: FailureInvestigation) -> list[dict]:
    ids = []
    for raw in inv.turn_ids or []:
        try:
            ids.append(uuid.UUID(str(raw)))
        except ValueError:
            continue
    turns = {str(t.pk): t for t in Turn.objects.filter(pk__in=ids).select_related(
        "agent", "chat_session", "chat_session__agent", "claimed_by")}
    out = []
    for raw in inv.turn_ids or []:
        t = turns.get(str(raw))
        if t is None:
            out.append({"id": str(raw)})
            continue
        sess = t.chat_session
        agent = t.agent or (sess.agent if sess is not None else None)
        own_thread = (sess is not None and sess.origin == Session.ORIGIN_RUNNER
                      and sess.created_by_id is None)
        out.append({
            "id": str(t.pk), "agent": agent.slug if agent else "", "origin": t.origin,
            "chat": sess is not None, "private_chat": sess is not None and not own_thread,
            "initiator_kind": t.initiator_kind, "initiator_via": t.initiator_via,
            "initiator_assurance": t.initiator_assurance, "profile": t.capability,
            "turn_mode": t.turn_mode, "runner": t.claimed_by.name if t.claimed_by else "",
            "cli": t.cli, "status": t.status, "created_at": t.created_at,
            "finished_at": t.finished_at,
        })
    return out


def _person(email: str):
    """The active person at `email`, None for ""."""
    if not email.strip():
        return None
    person = get_user_model().objects.filter(email__iexact=email.strip(), is_active=True).first()
    if person is None:
        raise ValueError(f"nobody here has the address {email.strip()}")
    return person


def _refuse_unfinished(same_cause: list[FailureInvestigation], payload: ResolveInvestigationIn, left: str) -> None:
    """ValueError when an agent calls a failure fixed that is not over for somebody, or does not say."""
    if payload.pr.strip() and payload.merged is not True:
        raise ValueError("an unmerged fix fixes nothing: merge it, put it live, then resolve with merged=true; "
                         "or hand the investigation to the person who has to")
    if payload.still_broken is None:
        raise ValueError("say in `still_broken` what is still broken for someone after this fix (work that was lost, a "
                         "message nobody answered, a step only a person can do), or \"\" when nothing is")
    _refuse_what_repeats(same_cause, payload)
    waiting = [s for s in map(faults.unanswered, same_cause) if s is not None]
    if waiting and not left:
        raise ValueError(f"somebody still waits for an answer in session {waiting[0].pk}: get it answered first (stop what "
                         "is stuck, then send the message again), or say so in `still_broken`")


def _refuse_what_repeats(same_cause: list[FailureInvestigation], payload: ResolveInvestigationIn) -> None:
    """ValueError when an agent closes something that will only come back, or changed nothing and does not say whether
    it can."""
    quieting = next(filter(None, map(investigation_subjects.quieting, same_cause)), "")
    if not quieting:
        return
    if (payload.could_repeat or "").strip():
        raise ValueError("it can still happen again, so it would come back as a new turn. Change the product so it is not "
                         "an error there, and resolve with that `pr`; or, when it is expected and harmless, "
                         f"{quieting}. If you may not, hand it to a person who can")
    if payload.could_repeat is None and not payload.pr.strip() and not payload.fix_commit:
        raise ValueError("you name no `pr` or `fix_commit`: say in `could_repeat` what could make it happen again (your own "
                         "check run once more, the same input), or \"\" when nothing can")


def _refuse_not_live(resolved: list[FailureInvestigation], number: str) -> None:
    """ValueError when canopy-web's own fix is merged but not running, unless each of `resolved` waits for it anyway."""
    if number and any(inv.status == FailureInvestigation.RESOLVED for inv in resolved):
        raise ValueError(
            f"canopy-web#{number} is not in the canopy-web that is running, so nothing is fixed yet. Deploy it: "
            f"`gh workflow run \"Deploy to Labs (AWS)\" --repo {own_release.REPO} --ref main -f reason=\"<what ships>\" "
            "-f session=\"<who is deploying>\"`, and resolve once that run has finished. If another agent will deploy it, "
            "name that agent in your report and leave this open: it stays in your alerts until it is resolved")


@router.post("/{investigation_id}/resolve", response=FailureInvestigationOut,
             summary="Resolve a failure investigation")
@gate("logs.read", "agent-admin", kind="content")  # or the agent sent to fix it, in that turn (investigation_fixer)
def resolve_failure_investigation(request: HttpRequest, investigation_id: int,
                                  payload: ResolveInvestigationIn):
    """Mark the failure fixed, saying what was wrong and what changed. That closes
    its alert and notifies nobody. Give `fix_commit` (and `fix_committed_at`) when
    the fix is to the runner code that failed: while a runner it hit does not run
    that commit yet, the alert stays open quietly as pending deploy and closes on
    its own once the fix is live everywhere it failed. One handed to a person
    may be resolved by the debugger too, once it has checked their fix: say what
    you checked in `note`. For a product's problem, name the `pr` or `fix_commit` that fixes
    it: until the product runs a new release the error is only counted, not reopened.
    When several have one cause, name the others in `also`; the answer is this one.

    An agent also says what the fix leaves broken for someone in `still_broken` ("" for nothing): that person gets it
    as an alert of their own, and the failure is still resolved. It may not resolve with a `pr` that is not merged
    (409): merge it and put it live first, or hand it off. For canopy-web's own `pr`, live is checked: 409 while what is
    running does not have it (a runner fix with its `fix_commit` is kept as pending deploy instead).
    For a product's error with no `pr` or `fix_commit` it says in `could_repeat` what could make it happen again: 409
    unless that is "", because it would only come back.

    An agent dispatched to fix this one (`enqueue_turn`'s `fixes`) resolves it inside that turn by the same rules, while
    it is not resolved yet (409), and never another in `also` (404)."""
    found = [_readable_or_404(request, pk) for pk in dict.fromkeys([investigation_id, *payload.also])]
    same_cause, sent = [inv for inv, _ in found], found[0][1]
    if sent and same_cause[0].status in (FailureInvestigation.RESOLVED, FailureInvestigation.PENDING_DEPLOY):
        raise HttpError(409, f"investigation {investigation_id} is already resolved")
    left = (payload.still_broken or "").strip()
    try:
        not_live = ""
        if Agent.objects.filter(user=request.user).exists():
            _refuse_unfinished(same_cause, payload, left)
            not_live = own_release.not_live(payload.pr)   # asks GitHub: before the transaction
        with transaction.atomic():
            note = payload.note
            if left:
                left_over.tell(same_cause[0], left, to=_person(payload.still_broken_with))
                note = f"{note.rstrip()}\n\nStill broken, and a person was told: {left}"
            resolved = [auto_debug.resolve(inv, note=note, by=request.user,
                                           fix_commit=payload.fix_commit,
                                           fix_committed_at=payload.fix_committed_at,
                                           pr=payload.pr, merged=payload.merged) for inv in same_cause]
            _refuse_not_live(resolved, not_live)
            return investigation_fixer.shown(request.user, resolved[0]) if sent else resolved[0]
    except ValueError as exc:
        raise HttpError(409, str(exc)) from exc


@router.post("/{investigation_id}/hand-off", response=FailureInvestigationOut,
             summary="Hand a failure investigation to a person")
@gate("logs.read", "agent-admin", kind="content")
def hand_off_failure_investigation(request: HttpRequest, investigation_id: int,
                                   payload: HandOffInvestigationIn):
    """It needs a person: reassign its alert to them with a one-line `ask` (what
    to do) and `found` (what happened), keeping it open. They are notified once; further repeats only count. `to` is
    their email (default: the debugger agent's owner): someone who may handle
    investigations in its workspace, or the owner of the runner the latest failure
    was on. 409 when it is already resolved. Another conversation's open question (`question` on
    `get_failure_investigation`) does not stop it, so nobody is left without it: in `ask`, say only what is new to them."""
    inv = _investigation_or_404(request, investigation_id)
    from apps.canopy_sessions.alert_questions import asking_session  # noqa: PLC0415 — canopy_sessions imports harness

    person = None
    if payload.to:
        person = (get_user_model().objects
                  .filter(email__iexact=payload.to.strip(), is_active=True).first())
        if person is None or auto_debug.handling_workspace(person, inv) is None:
            raise HttpError(400, f"{payload.to} cannot be handed this: they neither handle investigations in "
                                 f"{inv.workspace_id} nor own the runner that failed")
    try:
        return auto_debug.hand_off(inv, ask=payload.ask, found=payload.found, to=person, by=request.user,
                                   session=asking_session(request))
    except ValueError as exc:
        raise HttpError(409, str(exc)) from exc

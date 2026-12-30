"""`/api/me/work-requests/`: an agent asks its person to hand work to another of their agents.

For work that belongs to an agent the asking agent's own login cannot reach, in another
organisation. Asking files a personal approval of kind `agent.work_request`
(`kinds/agent_work_request.py`); the person reads the whole brief and approves it with their
passkey, and canopy starts the other agent's turn as their own request. A person can let a pair of their agents
skip the passkey while they are in the conversation (`live_yes`, switched in `api_start_at_once.py`). Where the login does
reach the agent, `POST /api/harness/turns/` with `approved` needs no second yes.
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime

from django.http import HttpRequest
from ninja import Field, Router, Schema, Status
from ninja.errors import HttpError

from apps.api.auth import session_auth
from apps.api.errors import refusals
from apps.api.route_gates import gate
from apps.canopy_sessions import ownership
from apps.harness import dispatch_approval, mail_anchor, sensitivity, turn_asker
from apps.harness.session_ownership import MANAGED

from . import cards, kinds, live_yes, services
from .kinds import agent_work_request as kind
from .models import ApprovalRequest

router = Router(auth=session_auth, tags=["approvals"])

#: Requests one agent may have waiting on one person: more is a queue nobody reads.
OPEN_MAX = 5
#: How long one waits for the person.
WAIT_HOURS = 72
_NOT_BLANK = r"[^\s\x1c-\x1f\x85]"


class WorkRequestIn(Schema):
    model_config = {"extra": "forbid"}
    #: The agent to hand the work to, by its slug.
    agent: str = Field(..., max_length=100)
    #: The work in one line. The person reads it first.
    title: str = Field(..., max_length=kind.TITLE_MAX, pattern=_NOT_BLANK)
    #: What the person's yes covers, in their terms ("build, merge and deploy product mail").
    covers: str = Field(..., max_length=dispatch_approval.SCOPE_MAX, pattern=_NOT_BLANK)
    #: Everything the other agent is told. The person reads it word for word before approving.
    brief: str = Field(..., max_length=kind.BRIEF_MAX, pattern=_NOT_BLANK)


class WorkRequestOut(Schema):
    id: int
    #: pending | done (approved, and the work has started) | declined | cancelled | expired | failed
    status: str
    agent: str
    title: str
    covers: str
    #: Where the person approves, with their passkey. It is also sent to them.
    approve_url: str
    #: The turn it started, once approved or started at once.
    turn_id: str = ""
    #: One plain sentence on where it stands.
    outcome: str = ""
    expires_at: datetime | None = None
    #: On a new request that waits: why it did not start at once from this conversation.
    waits_because: str = ""


def _out(req: ApprovalRequest, waits_because: str = "") -> WorkRequestOut:
    p = req.params
    return WorkRequestOut(id=req.pk, status=req.status, agent=p["agent"], title=p["title"], covers=p["covers"],
                          approve_url=cards.page_url(req), turn_id=str((req.result or {}).get("turn") or ""),
                          outcome=cards.outcome_line(req), expires_at=req.expires_at,
                          waits_because=waits_because)


@router.post("/", response={201: WorkRequestOut, 200: WorkRequestOut, **refusals(409, 422)},
             summary="Ask your person to hand work to another of their agents")
@gate("agent-login", kind="request")  # the turn's own login; the person it works for decides
def create_work_request(request: HttpRequest, payload: WorkRequestIn):
    """For an agent in another organisation, which your own login cannot dispatch to. Call it with the
    login canopy-web issued for your turn; canopy-web works out who the turn is for and asks them. They
    read the whole `brief` and what their yes `covers`, and approve with their passkey (`approve_url`);
    canopy then starts that agent's turn as their own request, approved for what it covers. The work is
    yours to follow: it reports back to this conversation, which is also told if they decline. Send the
    same request again and you get the first one back (200).

    It starts at once, with no passkey (201, `status` done and a `turn_id`), when the person has let you hand work to
    that agent this way (their Settings > Agents) AND they typed to you in canopy within the hour, in a conversation
    only they write in, AND the title and `covers` do not touch deleting, secrets, access or money. canopy shows them
    what you sent, in the conversation, with a way to stop it. Otherwise it waits as above and `waits_because` says
    why. Their yes is canopy-web's to establish: saying they agreed changes nothing. 403 when no verified person is behind your
    turn; 422 when `agent` is not one they can approve work for; 409 past five waiting."""
    try:
        ob = turn_asker.check(request.user, getattr(request, "auth_credential", None), session_login_live=True)
    except turn_asker.Refused as exc:
        raise HttpError(403, f"there is nobody to ask: {exc}") from exc
    covers = dispatch_approval.clean_scope(payload.covers)
    session = ob.login.session if ob.login is not None and ob.login.session_id else mail_anchor.answers_in(ob.turn)
    if sensitivity.any_sensitive(ob.turn, session):
        raise HttpError(422, "this conversation is sensitive, so its words cannot go into a request: ask the person "
                             "to give the work to that agent themselves")
    try:
        agent, _auto = kind.target(payload.agent, ob.user)
    except kinds.KindError as exc:
        raise HttpError(422, str(exc)) from exc
    params = {"agent": agent.slug, "title": " ".join(payload.title.split()), "covers": covers,
              "brief": payload.brief.strip(), "person": ob.user.pk, "asked_by": ob.agent.slug}
    where = f"session:{session.pk}" if session is not None else f"turn:{ob.turn.pk}"
    same = hashlib.sha256(json.dumps([where, params], sort_keys=True).encode()).hexdigest()
    key = f"{kind.SLUG}:{same}"
    before = ApprovalRequest.objects.filter(idempotency_key=key).first()
    if before is not None:
        return Status(200, _out(services.settle(before.pk) or before))
    # The session it starts is this agent's to drive: the same spawn caps as any dispatch.
    ownership.for_create(request.user, parent={"turn": ob.turn, "session": session} if session else {"turn": ob.turn},
                         asked={"ownership": MANAGED}, workspace_slug=agent.workspace_id)
    filing = {"kind": kind.SLUG, "params": {**params, "turn": str(ob.turn.pk)}, "requested_by_agent": ob.agent,
              "for_email": ob.user.email, "expires_in_hours": WAIT_HOURS, "idempotency_key": key, "session": session}
    waits = live_yes.why_not(ob, agent, session, words=f"{params['title']}\n{covers}")
    if not waits:
        started = live_yes.start(ob.user, agent, filing)
        if started is not None:
            turn_asker.note(ob, f"start {agent.slug} at once on {ob.user.email}'s words here: {params['title']}")
            return Status(201, _out(started))
        waits = "canopy could not start it and show it in this conversation"
    waiting = ApprovalRequest.objects.filter(kind=kind.SLUG, requested_by_agent=ob.agent, for_user=ob.user,
                                             status=ApprovalRequest.PENDING).count()
    if waiting >= OPEN_MAX:
        raise HttpError(409, f"{waiting} requests from {ob.agent.slug} already wait for {ob.user.email}: let them "
                             "answer those, or withdraw one, first")
    try:
        req, created = services.create(**filing)
    except services.ApprovalError as exc:
        raise HttpError(exc.status, str(exc)) from exc
    turn_asker.note(ob, f"ask {ob.user.email} to hand {agent.slug} work: {params['title']}")
    return Status(201 if created else 200, _out(req, waits))


@router.get("/{request_id}", response=WorkRequestOut, summary="Where a work request stands")
@gate("agent-login", "self")
def get_work_request(request: HttpRequest, request_id: int) -> WorkRequestOut:
    """For the agent that asked, and for the person it asked: whether it was approved, and the turn it started."""
    req = services.settle(request_id)
    if req is None or req.kind != kind.SLUG or request.user.pk not in (
            req.for_user_id, req.requested_by_agent.user_id if req.requested_by_agent_id else None):
        raise HttpError(404, f"work request {request_id} not found")
    return _out(req)


@router.post("/{request_id}/stop", response=WorkRequestOut, summary="Stop the work your yes started")
@gate("self", kind="turn")
def stop_work_request(request: HttpRequest, request_id: int) -> WorkRequestOut:
    """For the person whose request it is, however it was approved: stops the turn it started and takes back the yes
    that turn carries. The agent that asked is told. What was already done stays done."""
    req = ApprovalRequest.objects.filter(pk=request_id, kind=kind.SLUG, for_user=request.user).first()
    if req is None:
        raise HttpError(404, f"work request {request_id} not found")
    if req.status != ApprovalRequest.DONE:
        raise HttpError(409, "this request has started nothing to stop")
    return _out(live_yes.stop(req.pk, request.user))

"""Django Ninja router for /api/approvals — typed requests for a person's yes or no.

A request names one `kind` from a fixed registry (`GET /api/approvals/kinds`) with typed params;
the server renders what approving will do from those params, and approving runs the kind's
hard-coded handler as the approver. No model is involved in approving.
"""
from __future__ import annotations

from django.db.models import Q
from django.http import HttpRequest
from ninja import Router
from ninja.errors import HttpError

from apps.agents.gates import visible_agent_workspaces
from apps.agents.models import Agent
from apps.api.auth import session_auth
from apps.api.errors import TYPE_CONFLICT, TYPE_FORBIDDEN, TYPE_VALIDATION, ProblemError, refusals
from apps.api.route_gates import gate
from apps.canopy_sessions.models import Session
from apps.events import audit
from apps.harness import sensitivity, turn_asker
from apps.passkeys import services as passkeys
from apps.passkeys import stepup
from apps.passkeys.schemas import PasskeyOptionsOut
from apps.workspaces import permissions as perms

from . import authority, cards, kinds, services
from .models import ApprovalRequest
from .schemas import ApprovalCardOut, ApprovalDecideIn, ApprovalFileIn, ApprovalKindOut, ApprovalPasskeyIn

router = Router(auth=session_auth, tags=["approvals"])

LIST_MAX = 100


def _visible(request: HttpRequest, pk: int) -> ApprovalRequest:
    """A workspace's request, to its members; a personal kind's, to its one person only — whatever
    their workspaces, and to nobody else in that workspace; a `browser_only` kind's, to that person in their own
    browser, never to a token, which is told the same whether or not the request is there."""
    req = (ApprovalRequest.objects.select_related("workspace", "requested_by_agent", "requested_by_user",
                                                  "decided_by", "session").filter(pk=pk).first())
    gone = f"approval request {pk} not found"
    if not stepup.is_browser(request):
        gone += ". Some requests open only in the browser of the person they are for"
    if req is None:
        raise HttpError(404, gone)
    if kinds.is_personal(req.kind):
        if req.for_user_id is None or req.for_user_id != request.user.pk:
            raise HttpError(404, gone)
    elif req.workspace_id not in visible_agent_workspaces(request):
        raise HttpError(404, gone)
    if kinds.is_browser_only(req.kind) and not stepup.is_browser(request):
        raise HttpError(404, gone)
    return req


def _keep_comment_out_of_the_log(request: HttpRequest, req: ApprovalRequest) -> None:
    """A comment on a `browser_only` request may quote it, and tokens read the settings log (`kept_out`)."""
    if kinds.is_browser_only(req.kind):
        audit.withhold(request, "comment")


def _personal_kinds() -> list[str]:
    return [k.slug for k in kinds.all_kinds() if k.personal]


def _asked_in(request: HttpRequest):
    """The conversation of the running turn whose own login made this request, or None. From canopy-web's record of
    the login, never a header or a payload, which any holder of a token could fill in."""
    served = turn_asker.serving(request.user, getattr(request, "auth_credential", None))
    if served is None:
        return None
    turn, session_id = served
    return Session.objects.filter(pk=session_id).first() if session_id else sensitivity.conversation_of(turn)


def _named_is_visible(request: HttpRequest, params) -> None:
    """404 unless the workspace and agent a request names are ones the caller can see; the same
    answer whether they exist or not."""
    seen = visible_agent_workspaces(request)
    workspace, agent = getattr(params, "workspace", None), getattr(params, "agent", None)
    if workspace is not None and workspace not in seen:
        raise HttpError(404, f"workspace {workspace!r} not found")
    if agent is not None and not Agent.objects.filter(slug=agent, workspace_id__in=seen).exists():
        raise HttpError(404, f"agent {agent!r} not found")


def _raise(exc: services.ApprovalError):
    raise HttpError(exc.status, str(exc)) from exc


@router.get("/kinds", response=list[ApprovalKindOut], summary="The kinds of request that can be filed")
@gate("authenticated")
def list_approval_kinds(request: HttpRequest) -> list[dict]:
    """Every kind: its key, who can approve it, what the handler does, and the JSON schema of its
    params. A request must name one of these; there is no free-form request."""
    return kinds.catalog()


@router.get("/", response=list[ApprovalCardOut], summary="Requests waiting on you")
# requests in the caller's own workspaces they hold the authority to approve, and those addressed to them
@gate("member", "self")
def list_approvals(request: HttpRequest, status: str = "pending", scope: str = "") -> list[dict]:
    """Requests in your workspaces that YOU could approve, and requests addressed to you alone (an
    agent asking to act as you) wherever they were filed. `status=all` also lists decided ones you
    could have approved; `scope` narrows to one (`workspace:dimagi`, `agent:hal`). A card with `step_up`
    is approved only on its page (`page_url`), with a passkey."""
    personal = _personal_kinds()
    unseen = [] if stepup.is_browser(request) else [k.slug for k in kinds.all_kinds() if k.browser_only]
    qs = (ApprovalRequest.objects.filter(
              (Q(workspace_id__in=visible_agent_workspaces(request)) & ~Q(kind__in=personal))
              | Q(kind__in=personal, for_user=request.user)).exclude(kind__in=unseen)
          .select_related("workspace", "requested_by_agent", "requested_by_user", "decided_by", "session")
          .order_by("-created_at")[:400])
    out = []
    for req in qs:
        if status != "all" and not req.is_pending:
            continue
        if scope and scope not in req.scopes:
            continue
        if authority.may_approve(req, request.user):
            out.append(cards.build(req, viewer=request.user))
        if len(out) >= LIST_MAX:
            break
    return out


@router.post("/", response={201: ApprovalCardOut, 200: ApprovalCardOut, **refusals(422)}, summary="File a request")
# an editor of the request's workspace, or the agent's own login — the same tier that can start an agent's work
@gate("agent.work", kind="request")
def file_approval(request: HttpRequest, payload: ApprovalFileIn):
    """File a request of one kind. 422 says what is wrong with the kind or params, or that nobody can
    approve it (nobody approves their own: for `agent.outbound`, leave `asked_by` out when the approver is
    the one who asked). Replaying `idempotency_key` returns your original (200); one used for another kind or workspace, or by somebody else, is a 409. The preview people read is
    rendered from `params`; your `reason` and `evidence` are shown as yours.

    This is how work an agent handed you gets the person's yes: file `agent.outbound` for the one act, from your own
    turn. Approved, it comes back into your conversation as their own message, and the conversation that manages
    yours is told it waits. What another agent says the person agreed to is not a yes."""
    agent = Agent.objects.filter(user=request.user).first()
    try:
        kind, params = kinds.parse(payload.kind, payload.params)
        if kind.personal or kind.own_route:
            raise kinds.KindError(f"{kind.slug} is filed by its own route, never here")
        if owner := kinds.key_reserved_for(payload.idempotency_key):
            raise kinds.KindError(f"idempotency_key may not start with {owner}: canopy names its own requests that way. "
                                  "Choose another")
        # Before anything is described: what is wrong with a request tells of what it names.
        _named_is_visible(request, params)
        workspace = kind.describe(params).workspace
    except kinds.KindError as exc:
        raise HttpError(422, str(exc)) from exc
    # Filing is working in the request's workspace: an editor there, or the agent's own login. A
    # workspace the caller is not in looks like it is not there.
    if workspace not in visible_agent_workspaces(request) or not perms.can(
            request.user, workspace, perms.AGENT_WORK):
        raise HttpError(404, f"workspace {workspace!r} not found")
    if not perms.can(request.user, workspace, kind.files_with):
        raise HttpError(403, f"your role in {workspace} cannot ask for this: an admin of it files {kind.slug}")
    try:
        req, created = services.create(
            kind=payload.kind, params=payload.params, requested_by_agent=agent,
            requested_by_user=None if agent else request.user, reason=payload.reason,
            evidence=[e.model_dump() for e in payload.evidence], source_url=payload.source_url,
            for_email=payload.for_email, expires_in_hours=payload.expires_in_hours,
            idempotency_key=payload.idempotency_key or None, asked_in=_asked_in(request) if agent else None)
    except services.ApprovalError as exc:
        _raise(exc)
    if req.workspace_id != workspace:  # a replay of their own key, for a workspace they may since have left
        raise HttpError(409, "that idempotency_key was already used for another request. Choose another")
    return (201 if created else 200), cards.build(req, viewer=request.user)


@router.get("/{approval_id}", response=ApprovalCardOut, summary="One request, with everything needed to decide it")
@gate("member", "self")  # a workspace's to its members; a personal kind's to its one person only
def get_approval(request: HttpRequest, approval_id: int) -> dict:
    """The server-rendered preview of what approving will do, the requester's own words apart from it,
    who it was sent to and how, and — once decided — who decided it, through which channel, and what
    happened. 404 for a request in a workspace you are not in."""
    return cards.build(_visible(request, approval_id), viewer=request.user)


@router.post("/{approval_id}/decide", response=ApprovalCardOut, summary="Approve or decline a request")
# the route takes any member; the kind's own authority check (members.manage, agent owner, …) decides
@gate("member", "self", setting=True, viewer_write="The route accepts any member of the workspace, but "
      "services.decide refuses anyone who does not hold the authority the request's kind needs "
      "(e.g. members.manage for adding a member), so a viewer is refused there")
def decide_approval(request: HttpRequest, approval_id: int, payload: ApprovalDecideIn) -> dict:
    """Approve (runs the kind's handler as you, once) or decline (nothing happens). A request is
    decided once: a second decision is a 409 naming who got there first. 403 when you do not hold
    the authority the kind needs. An approval whose handler refuses comes back `failed` with the reason, and a
    request past its time, or whose kind says it lapsed, comes back `expired` with why (`outcome`).
    A request whose card says `step_up` is approved only from its page (`page_url`) in a browser, with
    a passkey touch made for that request (`approve/begin` + `approve/finish`); here it is 403
    `passkey_for_this_request`. Declining needs no passkey."""
    seen = _visible(request, approval_id)
    _keep_comment_out_of_the_log(request, seen)
    if seen.is_pending and not (services.settle(seen.pk) or seen).is_pending:
        # An answer, not a 409: an error would roll the close back with the rest of the request.
        return cards.build(_visible(request, seen.pk), viewer=request.user)
    # A passkey kind is never approved here, however recently this browser touched a passkey: the
    # touch must be made for THIS request (`approve/finish`), as an act-as-you approval's is.
    if payload.decision == "approve" and seen.is_pending and kinds.needs_step_up(seen.kind):
        raise ProblemError(
            403, "Approve this with your passkey", type_=TYPE_FORBIDDEN,
            detail=f"Approving this needs a passkey touch made for this request, on its page: "
                   f"{cards.page_url(seen)}",
            members={"error": PASSKEY_FOR_THIS_REQUEST,
                     "approve_with": f"POST /api/approvals/{seen.pk}/approve/begin"})
    try:
        req = services.decide(approval_id, request.user, payload.decision, comment=payload.comment, via="web")
    except services.ApprovalError as exc:
        _raise(exc)
    return cards.build(_visible(request, req.pk), viewer=request.user)


#: The 403 `error` for approving a passkey kind any way but its own ceremony.
PASSKEY_FOR_THIS_REQUEST = "passkey_for_this_request"


def _slot(req: ApprovalRequest, user) -> str:
    # One ceremony per request and approver: a challenge begun for one request cannot approve another.
    return f"approval:{req.pk}:{user.pk}"


def _passkey_kind_i_may_approve(request: HttpRequest, approval_id: int) -> ApprovalRequest:
    stepup.require_browser(request, "approving with a passkey")
    stepup.require_a_person(request, "approving with a passkey")
    req = _visible(request, approval_id)
    if not kinds.needs_step_up(req.kind):
        raise ProblemError(422, "No passkey needed", type_=TYPE_VALIDATION,
                           detail="this request is approved with POST …/decide")
    req = services.settle(req.pk) or req
    if not req.is_pending:
        raise ProblemError(409, "Conflict", type_=TYPE_CONFLICT, detail=services.already_decided(req))
    if not authority.may_approve(req, request.user):
        raise ProblemError(403, "Not allowed", type_=TYPE_FORBIDDEN,
                           detail=f"You can't approve this: {authority.why_not_you(req, request.user)}.")
    return req


@router.post("/{approval_id}/approve/begin", response=PasskeyOptionsOut,
             summary="Start approving a request with my passkey")
# a ceremony's challenge for one request; only someone who may approve it, in a browser, gets one
@gate("member", "self", kind="ephemeral-credential", viewer_write="A challenge changes nothing; only someone "
      "holding the kind's authority gets one, and approving is finish's")
def begin_approve_approval(request: HttpRequest, approval_id: int) -> PasskeyOptionsOut:
    """Options for navigator.credentials.get(), to approve THIS request (one whose card says
    `step_up`) with one of your passkeys. A browser session only; no token can. 409 when it is no
    longer waiting, or you have no passkey (`no_passkey`, with where to register one)."""
    req = _passkey_kind_i_may_approve(request, approval_id)
    options = passkeys.begin_assertion(request, slot=_slot(req, request.user))
    if options is None:
        raise ProblemError(409, "No passkey registered", type_=TYPE_CONFLICT,
                           detail="Register a passkey (Settings → Passkeys), then approve.",
                           members={"error": "no_passkey", "register_url": stepup.REGISTER_PATH})
    return PasskeyOptionsOut(options=options)


@router.post("/{approval_id}/approve/finish", response=ApprovalCardOut,
             summary="Approve a request with my passkey")
@gate("member", "self", setting=True, viewer_write="Only someone holding the kind's authority gets past "
      "_passkey_kind_i_may_approve, and services.decide asks again")
def finish_approve_approval(request: HttpRequest, approval_id: int, payload: ApprovalPasskeyIn) -> dict:
    """Verify the passkey assertion begun for this request, then approve it: the kind's handler runs
    as you, once. A card with `choices` needs one of their values as `choice`, and a kind whose card has a
    `client_step` takes what that step made as `attachment` (422 otherwise, the request left waiting). A
    browser session only; no token can. 400 when the passkey does not verify."""
    req = _passkey_kind_i_may_approve(request, approval_id)
    _keep_comment_out_of_the_log(request, req)
    try:
        passkeys.finish_assertion(request, payload.credential, slot=_slot(req, request.user))
    except passkeys.CeremonyError as exc:
        raise ProblemError(400, "Passkey verification failed", type_=TYPE_VALIDATION, detail=str(exc)) from exc
    try:
        req = services.decide(approval_id, request.user, "approve", comment=payload.comment, via="web",
                              stepped_up=True, choice=payload.choice, attachment=payload.attachment)
    except services.ApprovalError as exc:
        _raise(exc)
    if req.status == ApprovalRequest.DONE and kinds.get(req.kind).steps_up_session:
        stepup.mark_stepped_up(request)
    return cards.build(_visible(request, req.pk), viewer=request.user)


@router.post("/{approval_id}/cancel", response=ApprovalCardOut, summary="Withdraw a request")
# whoever filed it, or someone who could have approved it
@gate("member", kind="request", viewer_write="Withdrawing is allowed to whoever filed the request or "
      "could have approved it; services.cancel refuses anyone else, a viewer included")
def cancel_approval(request: HttpRequest, approval_id: int) -> dict:
    _visible(request, approval_id)
    try:
        req = services.cancel(approval_id, request.user)
    except services.ApprovalError as exc:
        _raise(exc)
    return cards.build(_visible(request, req.pk), viewer=request.user)

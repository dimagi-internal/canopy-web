"""`/api/me/act-as-requests/` — an agent asking to act as the person who started its turn,
on canopy-web (`apps/harness/act_as.py`), and the personal approval that asks them.

Asking files an approval of kind `agent.act_as` (`kinds/agent_act_as.py`) addressed to that
person alone; they approve it on its page (`/approvals/<id>`) with a passkey touch made for it,
picking read-only or read + write, or decline it there — the one approval path every kind uses
(`api.py`). These routes are the rest:

* **the agent**, with the login canopy-web issued for its turn — or a chat with no agent,
  with its caller token: asks (POST), reads the status as often as it likes (GET `{id}`),
  collects the token once (POST `{id}/collect`), stops it (POST `{id}/stop`). It reads only requests its own conversation made.
* **the person**: lists theirs (GET), reads one, stops one.
"""
from __future__ import annotations

import uuid
from datetime import datetime
from typing import Annotated, Literal, Union

from django.http import HttpRequest
from ninja import Field, Router, Schema

from django.db import transaction

from apps.api.auth import session_auth
from apps.api.errors import TYPE_CONFLICT, TYPE_FORBIDDEN, TYPE_NOT_FOUND, TYPE_VALIDATION, ProblemError, refusals
from apps.api.route_gates import gate
from apps.harness import act_as, acting_person
from apps.harness.models import ActAsGrant
from apps.workspaces import links

from . import cards, services
from .kinds import agent_act_as
from .models import ApprovalRequest

router = Router(auth=session_auth, tags=["act as you"])


class BoundCredentialsAdd(Schema):
    """Add NEW credentials to the asking agent's own vault: PUT `/api/agents/{agent}/credentials`
    with `{"values": {...}}`, the keys a non-empty subset of `keys`, none of them already set.
    The only bound action that reaches past what an act-as-you permission never reaches."""

    model_config = {"extra": "forbid"}
    kind: Literal["agent_credentials_add"]
    #: The asking turn's own agent; any other is refused (422).
    agent: str = Field(..., max_length=100)
    #: Environment-variable names (A-Z, 0-9, _), never values.
    keys: list[str] = Field(..., min_length=1, max_length=act_as.BOUND_KEYS_MAX)


class BoundRoute(Schema):
    """One exact route, by method and canopy API path. Unlocks nothing an act-as-you
    permission never reaches."""

    model_config = {"extra": "forbid"}
    kind: Literal["route"]
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE"]
    path: str = Field(..., max_length=500)


BoundAction = Annotated[Union[BoundCredentialsAdd, BoundRoute], Field(discriminator="kind")]


class ActAsRequestIn(Schema):
    #: Why the agent needs to act as the person — shown to them verbatim.
    #: Not blank: at least one character that is not whitespace.
    reason: str = Field(..., max_length=act_as.REASON_MAX, pattern=r"[^\s\x1c-\x1f\x85]")
    #: `read`, `write`, or `either` (the person picks; read-only is offered first).
    scope: Literal["read", "write", "either"] = "either"
    #: Bind the permission to just these actions: the approval page shows exactly them and the
    #: token can do nothing else. Empty: a general permission. A bound action that writes makes
    #: the scope `write`.
    bound_actions: list[BoundAction] = Field(default_factory=list, max_length=act_as.BOUND_MAX)


class ActAsCreatedOut(Schema):
    id: uuid.UUID
    status: str
    #: Where the person approves, with their passkey: the request's approval page. Sent to them
    #: as every approval is (a push, Slack, email).
    approve_url: str
    #: When the request lapses if nobody acts on it (4 hours).
    expires_at: datetime
    #: What the permission is bound to, as stored (empty: a general permission). A client that
    #: sent bound actions and reads none back is talking to a canopy that does not bind them.
    bound_actions: list[BoundAction] = Field(default_factory=list)
    #: The bound actions in the words the person reads on the approval page.
    bound_summary: str = ""
    #: What an act-as-you permission never reaches, whatever the person grants (`act_as.NEVER_REACHES`).
    never_reaches: list[str] = Field(default_factory=list)
    #: What to do when the work needs one of those; empty for a request bound to named actions.
    advice: str = ""


#: `ActAsCreatedOut.advice`, for a general request: nobody has checked that the permission reaches the work.
_ADVICE = ("Check your work against `never_reaches` before the person approves: a permission will not open any of it, "
           "so if a step is on that list, stop this request and ask them to do that step themselves. If you know the "
           "calls you will make, ask with `bound_actions` instead: each is checked before anyone is asked.")


class ActAsRequestOut(Schema):
    id: uuid.UUID
    #: pending | approved | declined | expired | stopped
    status: str
    #: What the person granted (`read` | `write`), once approved; "" before.
    scope: str = ""
    requested_scope: str = ""
    #: Pending: when the request lapses. Approved: when the permission ends (30 minutes
    #: from the passkey touch, never extended).
    expires_at: datetime | None = None
    agent: str = ""
    agent_name: str = ""
    person: str = ""
    #: The agent's own words, verbatim.
    reason: str = ""
    turn_id: str = ""
    #: The conversation the turn runs in, when it has one.
    session_url: str = ""
    created_at: datetime | None = None
    approved_at: datetime | None = None
    #: The approval page where the person decides it (app-relative), while it waits.
    approval_url: str = ""
    #: What the permission is bound to (empty: a general permission). Names, never values.
    bound_actions: list[BoundAction] = Field(default_factory=list)
    bound_summary: str = ""
    #: Approved, live, and its token not collected yet: `POST …/{id}/collect` hands it over, once.
    token_ready: bool = False


class ActAsStatusOut(ActAsRequestOut):
    #: The token, in the answer to `POST …/{id}/collect` only, once. Send it as
    #: `Authorization: Bearer <token>`; it signs in as the person. Never shown again.
    token: str | None = None


def _problem(exc: act_as.Refused) -> ProblemError:
    type_ = {404: TYPE_NOT_FOUND, 409: TYPE_CONFLICT, 422: TYPE_VALIDATION}.get(exc.status, TYPE_FORBIDDEN)
    title = {404: "Not found", 409: "Conflict", 422: "Invalid request"}.get(exc.status, "Not allowed")
    return ProblemError(exc.status, title, type_=type_, detail=str(exc))


def _row(request_id) -> ActAsGrant | None:
    return (ActAsGrant.objects.select_related("person", "agent", "agent__workspace", "turn")
            .filter(pk=request_id).first())


def _is_asking_login(request: HttpRequest, grant: ActAsGrant) -> bool:
    """The agent: the login that asked, or any later turn login of the same agent in the
    same conversation for the same person (`act_as.agent_may`) — never the person."""
    return act_as.agent_may(request.user, getattr(request, "auth_credential", None), grant)


def _is_the_person(request: HttpRequest, grant: ActAsGrant) -> bool:
    """The person, acting as themselves — never a turn, a caller token or an act-as token."""
    return request.user.pk == grant.person_id and acting_person.is_person(request)


def _session_url(grant: ActAsGrant) -> str:
    sid = grant.turn.chat_session_id
    ws = act_as.workspace_of(grant)
    path = links.scoped_path_or_none(ws, f"/sessions/{sid}") if sid and ws is not None else None
    return path or ""


def _approval(grant: ActAsGrant) -> ApprovalRequest | None:
    return ApprovalRequest.objects.filter(idempotency_key=agent_act_as.idempotency_key(grant)).first()


def _out(grant: ActAsGrant) -> ActAsRequestOut:
    status = act_as.status_of(grant)
    expires = grant.expires_at if grant.approved_at else grant.request_expires_at
    approval = _approval(grant) if status == ActAsGrant.PENDING else None
    return ActAsRequestOut(
        id=grant.pk, status=status, scope=grant.scope, requested_scope=grant.requested_scope,
        expires_at=expires, agent=act_as.actor(grant),
        agent_name=act_as.actor_name(grant), person=grant.person.email,
        reason=grant.reason, turn_id=str(grant.turn_id), session_url=_session_url(grant),
        created_at=grant.created_at, approved_at=grant.approved_at,
        approval_url=cards.url(approval) if approval is not None and approval.is_pending else "",
        bound_actions=act_as.shown_actions(grant.bound_actions), bound_summary=act_as.describe_bound(grant.bound_actions),
        token_ready=act_as.token_ready(grant))


# --- the agent --------------------------------------------------------------------------------


@router.post("/", response={201: ActAsCreatedOut},
             summary="Ask to act as the person who started this turn, on canopy-web")
@gate("agent-login", "caller-token", kind="request")  # the turn's own login, or an agentless chat's caller token; the person decides
def create_act_as_request(request: HttpRequest, payload: ActAsRequestIn):
    """Call with the login canopy-web issued for your turn, or, in a chat with no agent,
    with that chat's caller token while the person is present in it. canopy-web works out
    who started the turn (never from the request) and asks them — an approval addressed to them
    alone, sent like every approval (a push, Slack, email) and on their supervisor feed and
    Settings — to let you act as them for 30 minutes, read-only or read + write, with their
    passkey. Give them `approve_url`.

    It NEVER reaches, whatever they grant: pairing a machine (a runner) or inviting one to pair, its logins and
    credentials; vault values, members and keys, an agent's credentials, an app's encryption key; making, rotating or
    listing tokens (a storyboard's share link included), authorized apps, or making a test person; passkeys;
    approvals, and permissions to act as someone or to use their accounts; memory settings, collections and grants;
    accepting an invitation to a workspace; a conversation's keys, secrets and sealed files, or deleting its words
    for good; a workspace's host sites and their keys, or acting on a host site; managing canopy learning; starting
    or ending a recording, deleting a meeting, asking for its follow-up; apps on the person's computer, and their
    account menu; anything canopy's own tools do not offer.
    Know the calls you will make? Name them in `bound_actions`: each is checked before anyone is asked (422 says what
    is wrong), the person sees exactly those, and the token does nothing else. The one that reaches further is
    `agent_credentials_add`: new keys for your own agent's vault.

    403 says why when there is no one to ask. Poll `GET /api/me/act-as-requests/{id}` until `token_ready`, then
    `POST …/{id}/collect`, from this turn or a later one of yours in the same conversation; the request waits 4
    hours, past the end of this turn while the conversation is still the person's."""
    try:
        with transaction.atomic():
            grant = act_as.ask(request.user, getattr(request, "auth_credential", None),
                               reason=payload.reason, scope=payload.scope,
                               bound_actions=[a.model_dump() for a in payload.bound_actions])
            approval, _ = services.create(
                kind=agent_act_as.SLUG, params={"request": str(grant.pk)}, requested_by_agent=grant.agent,
                reason=grant.reason, for_email=grant.person.email,
                expires_in_hours=act_as.REQUEST_TTL.total_seconds() / 3600,
                idempotency_key=agent_act_as.idempotency_key(grant),
                session=grant.login_session or grant.turn.chat_session)
    except act_as.Refused as exc:
        raise _problem(exc) from exc
    except services.ApprovalError as exc:
        raise ProblemError(exc.status, "Could not ask", type_=TYPE_CONFLICT, detail=str(exc)) from exc
    return 201, ActAsCreatedOut(id=grant.pk, status=grant.status, approve_url=cards.page_url(approval),
                                expires_at=grant.request_expires_at, bound_actions=act_as.shown_actions(grant.bound_actions),
                                bound_summary=act_as.describe_bound(grant.bound_actions),
                                never_reaches=list(act_as.NEVER_REACHES),
                                advice="" if grant.bound_actions else _ADVICE)


@router.get("/{uuid:request_id}", response=ActAsStatusOut, summary="An act-as-you request's status")
@gate("agent-login", "caller-token", "self",
      step_up="hands out no token (`collect_act_as_token` does), except to the read of the canopy command line's `act-as` "
              "command as the turn login that asked, once, after the person approved with a passkey")
def get_act_as_request(request: HttpRequest, request_id: uuid.UUID) -> ActAsStatusOut:
    """For the agent (the login that asked, or any later turn login of the same agent in the
    same conversation for the same person): the status, read as often as you like. `token_ready`
    says the person approved and the token waits: `POST …/{id}/collect` hands it over, once.
    `token` is empty here. For the person: the request."""
    grant = _row(request_id)
    if grant is None:
        raise ProblemError(404, "Not found", type_=TYPE_NOT_FOUND)
    if _is_asking_login(request, grant):
        act_as.settle(grant)
        token = None
        if act_as.collects_by_reading(request) and act_as.token_ready(grant):
            # Told "approved" with no token, that command gives the token up for lost. A refusal it reports in these
            # words and stores nothing, so its next `status` asks again.
            if why := _may_not_collect(request, grant):
                raise ProblemError(403, "Not allowed", type_=TYPE_FORBIDDEN, detail=why)
            token = act_as.collect_token(grant)
        return ActAsStatusOut(**_out(grant).model_dump(), token=token)
    if _is_the_person(request, grant):
        act_as.settle(grant)
        return ActAsStatusOut(**_out(grant).model_dump())
    raise ProblemError(404, "Not found", type_=TYPE_NOT_FOUND)


def _may_not_collect(request: HttpRequest, grant: ActAsGrant) -> str | None:
    return act_as.collect_refusal(request.user, getattr(request, "auth_credential", None), grant)


def _not_collectable(grant: ActAsGrant) -> str:
    """Why there is no token to collect, and what to do about it."""
    if grant.status == ActAsGrant.PENDING:
        return "the person has not decided this request yet: read its status until `token_ready` is true"
    if grant.status == ActAsGrant.APPROVED:
        return ("this permission's token was already collected, and it is handed out once: use the one you have, "
                "or stop this one and ask again")
    return f"this request is {grant.status}: ask again if you still need it"


# Carries the token, which no browser ever steps up for: only the turn login that asked
# collects it, once, after the person's own passkey approved it.
@router.post("/{uuid:request_id}/collect", response={200: ActAsStatusOut, **refusals(403, 404, 409)},
             summary="Collect an approved act-as-you request's token (once)")
@gate("agent-login", "caller-token", kind="request",
      step_up="the token goes only to the turn login that asked, once, after the person approved "
              "with a passkey; the person's own browser or token never collects it")
def collect_act_as_token(request: HttpRequest, request_id: uuid.UUID) -> ActAsStatusOut:
    """For the agent (the login that asked, or any later turn login of the same agent in the
    same conversation for the same person): `token`, which signs in as the person until
    `expires_at`, while the turn runs or the conversation is still theirs. It is handed out ONCE and
    only its hash is kept, so store it before anything else. 409 says why there is none to
    collect: not decided yet, already collected, or over. 403: in an unreviewed turn that is
    not only that person's own message, a write a reviewed turn asked for is not handed out; it still waits for the
    turn their next message starts."""
    grant = _row(request_id)
    if grant is None or not _is_asking_login(request, grant):
        raise ProblemError(404, "Not found", type_=TYPE_NOT_FOUND)
    act_as.settle(grant)
    if grant.status == ActAsGrant.APPROVED and (why := _may_not_collect(request, grant)):
        raise ProblemError(403, "Not allowed", type_=TYPE_FORBIDDEN, detail=why)
    token = act_as.collect_token(grant) if grant.status == ActAsGrant.APPROVED else None
    if token is None:
        act_as.settle(grant)
        raise ProblemError(409, "No token to collect", type_=TYPE_CONFLICT, detail=_not_collectable(grant))
    return ActAsStatusOut(**_out(grant).model_dump(), token=token)


@router.post("/{uuid:request_id}/stop", response=ActAsRequestOut,
             summary="End an act-as-you request or permission now")
@gate("agent-login", "caller-token", "self", setting=True)
def stop_act_as_request(request: HttpRequest, request_id: uuid.UUID) -> ActAsRequestOut:
    """The agent (the turn login that asked) or the person ends it at once: a waiting
    request is withdrawn, a live token stops signing in from its next request."""
    grant = _row(request_id)
    if grant is None:
        raise ProblemError(404, "Not found", type_=TYPE_NOT_FOUND)
    if _is_asking_login(request, grant):
        by = "agent"
    elif _is_the_person(request, grant):
        by = "person"
    else:
        raise ProblemError(404, "Not found", type_=TYPE_NOT_FOUND)
    with transaction.atomic():
        grant = act_as.stop(grant, by=by)
        approval = _approval(grant)
        if approval is not None and approval.is_pending:
            services.supersede(approval.pk, request.user,
                               why=f"Stopped by {'the agent' if by == 'agent' else grant.person.email}.")
    return _out(grant)


# --- the person ----------------------------------------------------------------------------


@router.get("/", response=list[ActAsRequestOut],
            summary="Agents asking to act as me on canopy-web, and those that may")
@gate("self", "agent-login")  # the person's own; or, for a turn login, its agent's in this conversation
def list_my_act_as_requests(request: HttpRequest) -> list[ActAsRequestOut]:
    """In your browser: your requests still waiting for you, and the permissions still live
    — which agent, why, in which turn, what it may do, and until when. With an agent's turn
    login: that agent's waiting and live requests for this conversation's person, in this
    conversation (or this turn, outside one), so it can recover one it lost track of; never
    a token (collect one with `POST …/{id}/collect`)."""
    qs = ActAsGrant.objects.select_related("person", "agent", "agent__workspace", "turn") \
        .filter(status__in=(ActAsGrant.PENDING, ActAsGrant.APPROVED))
    ob = act_as.agent_turn(request.user, getattr(request, "auth_credential", None))
    if ob is not None:
        sid = act_as.session_of(ob.turn, ob.login)
        qs = qs.filter(agent=ob.agent, person=ob.user, **({"login_session_id": sid} if sid else {"turn": ob.turn}))
    elif acting_person.is_person(request):
        qs = qs.filter(person=request.user)
    else:
        return []
    rows = qs.order_by("-created_at")[:50]
    out = []
    for grant in rows:
        if act_as.settle(grant).status in (ActAsGrant.PENDING, ActAsGrant.APPROVED):
            out.append(_out(grant))
    return out

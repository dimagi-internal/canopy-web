"""`/api/agents/{slug}/credential-requests` — an agent asks for a change to its own vault; someone who
manages that vault approves it.

The rules are `apps/agents/credentials/credential_changes.py`'s module docstring. Asking files an
approval of kind `agent.credential_change` (`kinds/agent_credential_change.py`), approved on its page
with a passkey by someone who could make the change by hand. No route here returns a secret value: the
one that hands out a request's values (`…/sealed`) gives only the ciphertext sealed when it was filed,
and only to someone who could approve it, whose browser writes them under the vault key.
"""
from __future__ import annotations

import datetime as dt

from django.db import transaction
from django.http import HttpRequest
from ninja import Router, Status
from ninja.errors import HttpError
from pydantic import Field

from apps.agents.credentials import credential_changes as cc
from apps.agents.credentials.zk import ZkError
from apps.agents.gates import agent_for_work
from apps.agents.models import AgentCredentialChange
from apps.agents.route_refusals import zk_problem
from apps.api.auth import session_auth
from apps.api.errors import refusals
from apps.api.route_gates import gate
from apps.common.schemas import StrictModel

from . import cards, services
from .kinds.agent_credential_change import SLUG

router = Router(auth=session_auth, tags=["agents"])

#: How long a request waits for a decision before it expires undecided.
PENDING_HOURS = 72
LIST_MAX = 50


class CredentialChangeIn(StrictModel):
    values: dict[str, str] = Field(
        default_factory=dict,
        description="Names to set, with their new values. Sealed to the agent's readers as soon as they arrive; "
                    "never stored or shown in plaintext unless named in `show`.")
    delete: list[str] = Field(default_factory=list, max_length=cc.MAX_NAMES,
                              description="Names whose stored value is removed.")
    show: list[str] = Field(default_factory=list, max_length=cc.MAX_NAMES,
                            description="Names in `values` that are non-secret configuration (a version pin, a "
                                        "URL): their values are kept on the request and shown to the approver.")
    reason: str = Field(min_length=1, max_length=2000,
                        description="Why the agent needs this now, in your own words. Shown to the approver as yours.")


class CredentialChangeEntryOut(StrictModel):
    name: str
    #: `new`, `changed` or `deleted`, as it was when filed.
    change: str
    #: Of a value to set: its length and fingerprint (the same one the approver sees), and the value
    #: itself only for a name filed in `show`.
    length: int | None = None
    fingerprint: str = ""
    value: str | None = None


class CredentialChangeOut(StrictModel):
    id: int
    agent: str
    reason: str
    status: str = Field(description="pending | applied | failed | declined | cancelled | expired")
    changes: list[CredentialChangeEntryOut]
    approval_id: int | None = None
    #: The approval's page, where someone who manages the agent's vault approves it with a passkey.
    approval_url: str = ""
    requested_by: str = ""
    decided_by: str = ""
    decided_at: dt.datetime | None = None
    error: str = ""
    expires_at: dt.datetime | None = None
    created_at: dt.datetime


class CredentialChangeSealedOut(StrictModel):
    id: int
    agent: str
    #: The key version the values were sealed at; the approval sends them back under the vault key at it.
    kv: int
    #: `{name: sealed value}` for each name the request sets (`zks1`/`zks3`): ciphertext canopy-web
    #: cannot open, sealed to the agent's readers when the request was filed.
    values: dict[str, str]


def _email(user) -> str:
    return (getattr(user, "email", "") or "") if user is not None else ""


def _settle(row: AgentCredentialChange) -> AgentCredentialChange:
    """The request as of now: its approval settled first (a pending one past its time closes as
    expired, which closes the request too)."""
    if row.status == AgentCredentialChange.PENDING and row.approval_id:
        services.settle(row.approval_id)
        row.refresh_from_db()
    return row


def _out(row: AgentCredentialChange) -> CredentialChangeOut:
    _settle(row)
    items = [CredentialChangeEntryOut(name=c["name"], change=cc.word(c), length=c.get("length"),
                                     fingerprint=c.get("fingerprint", ""), value=c.get("value"))
             for c in row.changes]
    approval = row.approval if row.approval_id else None
    return CredentialChangeOut(
        id=row.pk, agent=row.agent.slug, reason=row.reason, status=row.status, changes=items,
        approval_id=row.approval_id, approval_url=cards.page_url(approval) if approval else "",
        requested_by=_email(row.requested_by) or f"{row.agent.slug} (its own login)",
        decided_by=_email(row.decided_by), decided_at=row.decided_at, error=row.error,
        expires_at=approval.expires_at if approval else None, created_at=row.created_at)


def _agent(request: HttpRequest, slug: str):
    return agent_for_work(request, slug, allow_own_login=True,
                          forbidden=f"asking to change {slug}'s vault needs the editor role or above, "
                                    "or the agent's own login")


@router.post("/{slug}/credential-requests",
             response={201: CredentialChangeOut, 200: CredentialChangeOut, **refusals(409, 422)},
             summary="Ask someone who manages this agent's vault to set or delete values in it")
# the agent's own login or turn, or a member who may work the agent; filing changes nothing, a person
# who manages the vault decides it on the approval's page with a passkey
@gate("agent.work", "agent-login", kind="request", step_up="filing changes nothing: each value is sealed to the "
      "agent's readers on arrival, and the change is applied only when a vault manager approves it with a passkey")
def request_credential_change(request: HttpRequest, slug: str, payload: CredentialChangeIn):
    """File a change to this agent's own vault: `values` to set, `delete` to remove, and why. Each value
    is sealed to the agent's readers on arrival and never stored in plaintext; the approver sees each
    name as new, changed or deleted, with the value's length and fingerprint (and the value itself only
    for a name in `show`). It files an approval (kind `agent.credential_change`) that someone who manages
    the agent's vault approves with a passkey on its page (`approval_url`); approving writes exactly
    this. Asking again for the same change while it is pending returns it (200). 409 `zk_no_recipients`
    when nobody can read the agent's values yet; 409 for a delegated entry or a name with nothing to
    delete; 422 for a bad name or value, or one the agent's turns could not be handed (a name that is no
    environment variable's, or line breaks while its machines are too old for them): nobody is asked, and
    the message says what to file instead."""
    agent = _agent(request, slug)
    try:
        changes, sealed, kv = cc.plan(agent, payload.values, payload.delete, payload.show)
    except cc.ChangeError as exc:
        raise HttpError(exc.status, str(exc)) from exc
    except ZkError as exc:
        raise zk_problem(exc) from exc
    pending = cc.pending_same(agent, changes)
    if pending is not None and _settle(pending).status == AgentCredentialChange.PENDING:
        return Status(200, _out(pending))
    own = agent.is_own_login(request.user)
    try:
        with transaction.atomic():
            row = cc.file(agent, changes=changes, sealed=sealed, kv=kv, reason=payload.reason.strip(),
                          requested_by=None if own else request.user)
    except cc.ChangeError as exc:
        raise HttpError(exc.status, str(exc)) from exc
    return Status(201, _out(row))


def file_approval(row: AgentCredentialChange, *, by_agent: bool):
    """`credential_changes.register_filer`'s function: the approval for a new request, asked by the
    agent itself (its own login, or canopy-web for it) or by the person who filed it."""
    try:
        approval, _ = services.create(
            kind=SLUG, params={"request": row.pk}, requested_by_agent=row.agent if by_agent else None,
            requested_by_user=None if by_agent else row.requested_by,
            # A login request's reason is canopy-web's, so the card says it (`_login_described`), not "own words".
            reason="" if row.purpose else row.reason,
            expires_in_hours=PENDING_HOURS, idempotency_key=f"{SLUG}:{row.pk}")
    except services.ApprovalError as exc:
        raise cc.ChangeError(str(exc), exc.status) from exc
    return approval


@router.get("/{slug}/credential-requests", response=list[CredentialChangeOut],
            summary="This agent's requests to change its vault, newest first")
@gate("agent.work", "agent-login")
def list_credential_changes(request: HttpRequest, slug: str, status: str = "") -> list[CredentialChangeOut]:
    """The agent's credential change requests (optionally one `status`), newest first, each as of now.
    Names, what happens to each and fingerprints only; never a secret value."""
    agent = _agent(request, slug)
    qs = AgentCredentialChange.objects.filter(agent=agent).select_related(
        "agent", "approval", "requested_by", "decided_by")
    if status:
        qs = qs.filter(status=status)
    return [_out(row) for row in qs[:LIST_MAX]]


@router.delete("/{slug}/credential-requests/{request_id}", response=CredentialChangeOut,
               summary="Withdraw a credential change request still waiting")
# whoever asked (the agent's own login, or the person), or someone who could approve it
@gate("agent.work", "agent-login", kind="request")
def withdraw_credential_change(request: HttpRequest, slug: str, request_id: int) -> CredentialChangeOut:
    """Withdraw a pending request, with its approval: nothing is changed and its sealed values are
    dropped. By whoever asked or someone who could approve it (403 otherwise); 409 for one already closed."""
    agent = _agent(request, slug)
    row = (AgentCredentialChange.objects.select_related("agent", "approval", "requested_by")
           .filter(agent=agent, pk=request_id).first())
    if row is None:
        raise HttpError(404, f"credential change request {request_id} not found")
    _settle(row)
    if row.status != AgentCredentialChange.PENDING:
        raise HttpError(409, f"this credential change request is already {row.status}")
    user = request.user
    asked = agent.is_own_login(user) if row.requested_by_id is None else row.requested_by_id == user.pk
    if not (asked or cc.may_manage(agent, user)):
        raise HttpError(403, "only whoever asked, or someone who manages this agent's vault, can withdraw it")
    with transaction.atomic():
        if row.approval_id:
            try:
                services.cancel(row.approval_id, user)
            except services.ApprovalError as exc:
                raise HttpError(exc.status, str(exc)) from exc
        row.refresh_from_db()
        cc.close(row, AgentCredentialChange.CANCELLED, user=user)
    row.refresh_from_db()
    return _out(row)


@router.get("/{slug}/credential-requests/{request_id}/sealed", response=CredentialChangeSealedOut,
            summary="A pending credential change's values, as sealed when it was filed (ciphertext only)")
# someone who could approve it (cc.may_manage): their browser opens each value sealed to them and
# writes it under the vault key in the approval's one passkey touch
@gate("agent-admin", "vault-admin", step_up="ciphertext only, sealed to the agent's readers; approving it "
      "needs a passkey touch")
def get_credential_change_sealed(request: HttpRequest, slug: str, request_id: int) -> CredentialChangeSealedOut:
    """The values a pending request sets, exactly as sealed to the agent's readers when it was filed,
    for someone who manages the agent's vault and so could approve it (403 otherwise). Their browser
    opens each one with their own vault key and sends it back encrypted under the agent's vault key
    as the approval's attachment. 404 for another agent's request; 409 for one no longer waiting."""
    agent = _agent(request, slug)
    if not cc.may_manage(agent, request.user):
        raise HttpError(403, f"only someone who manages {agent.slug}'s vault, who could approve this, reads its values")
    row = AgentCredentialChange.objects.select_related("agent", "approval").filter(agent=agent, pk=request_id).first()
    if row is None:
        raise HttpError(404, f"credential change request {request_id} not found")
    _settle(row)
    if row.status != AgentCredentialChange.PENDING:
        raise HttpError(409, f"this credential change request is {row.status}, not waiting for approval")
    return CredentialChangeSealedOut(id=row.pk, agent=agent.slug, kv=row.kv, values=dict(row.sealed or {}))

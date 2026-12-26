"""`POST /api/workspaces/{slug}/test-people/adopt` — an agent asks to adopt an existing account as its
test account; a workspace owner who administers the agent approves it with a passkey.

The rails are `apps/agents/testpeople.py`'s module docstring; the approval is
`kinds/test_account_adopt.py`. Asking checks every rail up front, so the approver sees a request
that would run, and files the approval; nothing about the account changes until it is approved.
"""
from __future__ import annotations

import datetime as dt

from django.contrib.auth import get_user_model
from django.http import HttpRequest
from ninja import Router, Status
from ninja.errors import HttpError
from pydantic import Field

from apps.agents import testpeople
from apps.api.route_gates import gate
from apps.common.schemas import StrictModel
from apps.tokens.middleware import minting_refusal
from apps.workspaces import services as wsvc
from apps.workspaces.models import Workspace

from . import cards, services
from .kinds.test_account_adopt import SLUG

router = Router(tags=["workspaces"])

#: How long a request waits for the owner's decision before it expires undecided.
PENDING_HOURS = 72


class AdoptTestAccountIn(StrictModel):
    """The existing account to adopt (by address), the name its token goes under in the agent's vault,
    and why. A person filing it names the agent (one they administer) in `agent`."""

    email: str = Field(max_length=254)
    vault_name: str = Field(max_length=100)
    agent: str = Field(default="", max_length=100)
    expires_in_days: int | None = Field(default=None, ge=1, le=90)
    reason: str = Field(min_length=1, max_length=2000,
                        description="Why the agent needs this account, in your own words. Shown to the approver.")


class AdoptTestAccountOut(StrictModel):
    approval_id: int
    #: The approval's page, where a workspace owner who administers the agent approves it with a passkey.
    approval_url: str
    status: str
    user_id: int
    email: str
    agent: str
    vault_name: str
    expires_at: dt.datetime | None = None


@router.post("/{slug}/test-people/adopt", response={201: AdoptTestAccountOut},
             summary="Ask to adopt an existing account as the agent's test account (an owner approves)")
# members.manage held by the caller itself (testpeople.accountable); never a caller/act-as/OAuth
# token (minting_refusal). Filing changes nothing; the approval needs the owner's passkey.
@gate("members.manage", "agent-login", kind="request")
def adopt_test_account(request: HttpRequest, slug: str, payload: AdoptTestAccountIn) -> Status:
    """Ask to drive an EXISTING account as this agent's test account — a real Google account on the
    workspace's own domain, say, so invite acceptance and Google sign-in can be tested, e.g.
    `{"email": "test-household@marshellis.com", "vault_name": "HOUSEHOLD_TEST_CANOPY_PAT", "reason": "..."}`.

    Refused up front unless the account is at an address on one of the workspace's VERIFIED
    canopy-hosted mail domains, is a member of this workspace only and only as `app_member`,
    `viewer` or `editor`, is not staff, an agent's login or mailbox, or an agent's owner, and is not
    already a test account. Files an approval (`approval_url`) that a workspace OWNER who also
    administers the agent approves with a passkey; approving marks the account a test account. Then
    run `canopy test-person token --workspace <slug> <user_id>` on a machine that runs the agent: it
    makes the account's token and stores it in the agent's vault under `vault_name` (never returned;
    this tool cannot store it). `canopy test-person adopt` files this request too. The agent renews
    it with `POST .../test-people/{user_id}/renew`; deleting or lapsing it releases it and never
    deletes the account. A workspace admin, or an agent whose own login is one, with a session or a
    personal access token (a caller, act-as or OAuth token is refused)."""
    ws = Workspace.objects.filter(slug=slug).first()
    if ws is None or not wsvc.is_member(request.user, slug):
        raise HttpError(404, "not found")
    refused = minting_refusal(request, locked=True)
    if refused:
        raise HttpError(403, refused)
    try:
        _by, own = testpeople.accountable(request.user, ws)
        agent = testpeople.vault_agent(request.user, own, payload.agent, ws)
        target = get_user_model().objects.filter(email__iexact=payload.email.strip(), is_active=True).first()
        vault_name = testpeople.check_adoptable(workspace=ws, user=target, vault_name=payload.vault_name,
                                                agent=agent)
    except testpeople.Refused as exc:
        raise HttpError(exc.status, str(exc)) from exc
    try:
        approval, _ = services.create(
            kind=SLUG, params={"workspace": ws.slug, "user_id": target.pk, "agent": agent.slug,
                               "vault_name": vault_name, "expires_in_days": payload.expires_in_days},
            requested_by_agent=agent if own is not None else None,
            requested_by_user=None if own is not None else request.user,
            reason=payload.reason, expires_in_hours=PENDING_HOURS)
    except services.ApprovalError as exc:
        raise HttpError(exc.status, str(exc)) from exc
    return Status(201, AdoptTestAccountOut(
        approval_id=approval.pk, approval_url=cards.url(approval), status=approval.status, user_id=target.pk,
        email=target.email, agent=agent.slug, vault_name=vault_name, expires_at=approval.expires_at))

"""Test people over HTTP: `/api/workspaces/{slug}/test-people/` (`apps/agents/testpeople.py`).

A workspace admin, or an agent acting for one, makes a login to test the workspace with, in one
call and with no human: no Google step, no invite to accept, its token sealed straight into the
requesting agent's vault (never returned). See docs/architecture/access.md § Getting into a
workspace."""
from __future__ import annotations

import uuid

from django.http import HttpRequest
from ninja import Router, Status
from ninja.errors import HttpError

from apps.api.route_gates import gate
from apps.passkeys import stepup
from apps.tokens.middleware import minting_refusal
from apps.workspaces import guests
from apps.workspaces import services as wsvc
from apps.workspaces.models import TestPerson, Workspace, WorkspaceMembership

from . import testpeople
from .credentials import google_mint
from .credentials.oauth_api import mint_out, mint_problem
from .models import Agent
from .schemas import GoogleMintOut
from .schemas.testpeople import TestAccountGoogleIn, TestPersonIn, TestPersonOut, TestPersonRenewIn

router = Router(tags=["workspaces"])


def _workspace(request: HttpRequest, slug: str) -> Workspace:
    # 404, never 403, to anyone who is not in the workspace: its existence does not leak.
    ws = Workspace.objects.filter(slug=slug).first()
    if ws is None or not wsvc.is_member(request.user, slug):
        raise HttpError(404, "not found")
    return ws


def _may(request: HttpRequest, ws: Workspace) -> None:
    try:
        testpeople.accountable(request.user, ws)
    except testpeople.Refused as exc:
        raise HttpError(exc.status, str(exc)) from exc


def _out(tp: TestPerson) -> TestPersonOut:
    # authz-exempt: the test person's own row
    m = WorkspaceMembership.objects.filter(workspace=tp.workspace, user=tp.user).first()
    role = m.role if m is not None else ""
    return TestPersonOut(user_id=tp.user_id, email=tp.user.email, role=guests.public_role(role),
                         scope=(m.scope or {}) if m is not None and role == WorkspaceMembership.GUEST else {},
                         agent=tp.agent_slug, vault_name=tp.vault_name, adopted=tp.adopted,
                         created_at=tp.created_at, expires_at=tp.expires_at)


def _one(ws: Workspace, user_id: int) -> TestPerson:
    tp = TestPerson.objects.filter(workspace=ws, user_id=user_id).select_related("user", "workspace").first()
    if tp is None:
        raise HttpError(404, "no such test person here")
    return tp


@router.post("/{slug}/test-people/", response={201: TestPersonOut},
             summary="Make a test person (its token goes to the requesting agent's vault)")
# members.manage held by the caller itself (a person, or an agent's login made an admin):
# testpeople.accountable; never a caller/act-as/OAuth token (minting_refusal).
# Browser: + passkey step-up (it writes a secret into a vault).
@gate("members.manage", "agent-login", setting=True, step_up=True)
def create_test_person(request: HttpRequest, slug: str, payload: TestPersonIn) -> Status:
    """A new login for testing this workspace as one of its people would use it, e.g.
    `{"email": "household-test@marshellis.com", "role": "app_member", "scope": {"apps": {"home":
    "household"}}, "vault_name": "HOUSEHOLD_TEST_PAT"}`.

    Made at once (no invite, no Google step), at an address on one of the workspace's VERIFIED
    canopy-hosted mail domains, never an existing canopy user (409). Role `app_member` (with a
    `scope` the app vouches for), `viewer` or `editor`; admin and owner are refused (403). Its
    token is minted and stored in the REQUESTING agent's vault under `vault_name` (an agent's
    own login: its own vault; a person names one they administer in `agent`) and is never
    returned. Marked as a test everywhere: labelled on the members list, sent no notifications,
    kept out of coaching, learning and analytics. It is removed at `expires_at` (default 30
    days) unless renewed. A workspace admin or owner, or an agent whose own login is one, with a session or a
    personal access token (a caller, act-as or OAuth token is refused)."""
    ws = _workspace(request, slug)
    _may(request, ws)
    refused = minting_refusal(request)  # a caller, act-as or OAuth token never mints a login
    if refused:
        raise HttpError(403, refused)
    if stepup.is_browser(request):
        stepup.require_recent_step_up(request)
    try:
        tp = testpeople.create(workspace=ws, caller=request.user, email=payload.email, role=payload.role,
                                scope=payload.scope or None, vault_name=payload.vault_name,
                                agent_slug=payload.agent, expires_in_days=payload.expires_in_days)
    except testpeople.Refused as exc:
        raise HttpError(exc.status, str(exc)) from exc
    return Status(201, _out(tp))


@router.get("/{slug}/test-people/", response=list[TestPersonOut], summary="List test people")
@gate("members.manage", "agent-login")  # testpeople.accountable, as on create
def list_test_people(request: HttpRequest, slug: str) -> list[TestPersonOut]:
    """The workspace's test people, soonest to expire first. Who may make one may list them."""
    ws = _workspace(request, slug)
    _may(request, ws)
    rows = TestPerson.objects.filter(workspace=ws, user__is_active=True).select_related("user", "workspace")
    return [_out(tp) for tp in rows.order_by("expires_at")]


@router.post("/{slug}/test-people/{user_id}/renew", response=TestPersonOut, summary="Renew a test person")
@gate("members.manage", "agent-login", setting=True)  # testpeople.accountable, as on create
def renew_test_person(request: HttpRequest, slug: str, user_id: int, payload: TestPersonRenewIn) -> TestPersonOut:
    """Push its expiry out to `expires_in_days` from now (default 30, at most 90); its token's too.
    Like making one, never with a caller, act-as or OAuth token."""
    ws = _workspace(request, slug)
    _may(request, ws)
    refused = minting_refusal(request)  # extending a login's life is minting it again
    if refused:
        raise HttpError(403, refused)
    return _out(testpeople.renew(_one(ws, user_id), payload.expires_in_days))


@router.delete("/{slug}/test-people/{user_id}", response={204: None}, summary="Delete a test person")
@gate("members.manage", "agent-login", setting=True)  # testpeople.accountable, as on create
def delete_test_person(request: HttpRequest, slug: str, user_id: int) -> Status:
    """Revokes its tokens, takes its token out of the agent's vault, removes it from the workspace
    and ends the account. An ADOPTED test account is released instead: the tokens adopting it
    minted are revoked and its vault entry goes; the account and its memberships stay."""
    ws = _workspace(request, slug)
    _may(request, ws)
    testpeople.remove(_one(ws, user_id), by=request.user)
    return Status(204, None)


def _managed(request: HttpRequest, ws: Workspace, user_id: int) -> tuple[TestPerson, Agent]:
    """An adopted test account here and the agent that manages it, for that agent's own login or one
    of its admins; 404 for anyone else (its Google sign-in is the managing agent's business)."""
    tp = _one(ws, user_id)
    agent = Agent.objects.filter(slug=tp.agent_slug).first() if tp.adopted else None
    if agent is None or not (testpeople.own_agent(request.user) == agent or agent.is_admin(request.user)):
        raise HttpError(404, "no adopted test account here that you manage")
    return tp, agent


@router.post("/{slug}/test-people/{user_id}/google", response=GoogleMintOut,
             summary="Connect an adopted test account's own Google account to the agent that manages it")
# the managing agent's own login, or an admin of it; the token is exchanged and sealed on a runner
@gate("agent-login", "agent-admin", kind="action")
def start_test_account_google(request: HttpRequest, slug: str, user_id: int,
                              payload: TestAccountGoogleIn) -> GoogleMintOut:
    """The agent that manages an ADOPTED test account starts that account's own Google sign-in for
    itself, with no person: `google-delegated-<account>`, sealed only to the cloud runners that run
    the agent, in force while the account is still its adopted test account (released or lapsed: it
    stops, and release deletes it). It adds nothing to what the agent already holds: the account's
    canopy token is in its vault. `services` defaults to `["gmail"]`.

    Poll `GET .../google/{mint_id}` until `authorize_url` is set, open it in a browser that is NOT
    signed in to canopy as anyone else, and sign in to Google as the test account; Google returns to
    canopy and the runner finishes. 409 `no_mint_runner` when no cloud runner that runs the agent is online."""
    ws = _workspace(request, slug)
    tp, agent = _managed(request, ws, user_id)
    try:
        mint = google_mint.start_delegated(agent, user=tp.user, account=tp.user.email, services=payload.services,
                                           requested_by=request.user)
    except google_mint.MintRefused as exc:
        raise mint_problem(exc) from exc
    return mint_out(mint)


@router.get("/{slug}/test-people/{user_id}/google/{mint_id}", response=GoogleMintOut,
            summary="How connecting an adopted test account's Google account is going")
@gate("agent-login", "agent-admin")
def get_test_account_google(request: HttpRequest, slug: str, user_id: int, mint_id: uuid.UUID) -> GoogleMintOut:
    """`status`, `authorize_url` and, once it ends, `outcome` — never a code or a token."""
    ws = _workspace(request, slug)
    tp, agent = _managed(request, ws, user_id)
    mint = google_mint.get(agent, mint_id, delegated_by=tp.user)
    if mint is None:
        raise HttpError(404, "no such sign-in")
    return mint_out(mint)

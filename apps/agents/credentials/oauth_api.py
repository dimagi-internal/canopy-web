"""The routes behind the "Connect Google mailbox" button.

The sign-in finishes on one of the agent's runners, so canopy-web never holds the
token (`google_mint.py`): these routes start it, report it, and receive Google's
return trip. The callback CANNOT live under `/agents/{slug}/` — one redirect URI has
to serve every agent (see google_oauth.callback_url), so the agent and the sign-in
travel in signed state and the callback is mounted at a fixed path.

What lands at the end is an ordinary AgentCredential named `gog-token`, holding
ciphertext of exactly the JSON that `gog auth tokens import` accepts. Nothing
downstream learns that a browser was involved.
"""
from __future__ import annotations

import uuid
from urllib.parse import urlencode

from django.conf import settings
from django.http import HttpRequest, HttpResponse, HttpResponseRedirect
from django.shortcuts import render
from ninja import Router
from ninja.errors import HttpError

from apps.api.auth import session_auth
from apps.api.errors import TYPE_CONFLICT, TYPE_VALIDATION, ProblemError, refusals
from apps.api.route_gates import gate

from ..gates import agent_for_admin
from ..schemas import GoogleDelegateIn, GoogleMintOut, GoogleMintStartIn
from . import google_mint, google_oauth

router = Router(auth=session_auth, tags=["agents"])

# The credential slot the fleet already names in every agent's declaration.
GOG_TOKEN_REF = google_mint.GOG_TOKEN_REF


def mint_out(mint) -> GoogleMintOut:
    return GoogleMintOut(
        id=mint.id, status=mint.status, outcome=mint.outcome, authorize_url=mint.authorize_url,
        runner=mint.runner.name if mint.runner_id else "", account=mint.account,
        expected_account=google_mint.expected_for(mint), delegated=bool(mint.delegated_by_id),
        session_minutes=mint.session_minutes,
        detail=mint.detail,
        created_at=mint.created_at, updated_at=mint.updated_at)


def mint_problem(exc: google_mint.MintRefused) -> ProblemError:
    return ProblemError(exc.status, "Google sign-in", detail=exc.detail, members={"error": exc.code},
                        type_=TYPE_CONFLICT if exc.status == 409 else TYPE_VALIDATION)


@router.post("/{slug}/google/mint", response=GoogleMintOut,
             summary="Start connecting this agent's Google account (finished on its runner)")
# the mint's token is exchanged and encrypted on the runner: nothing secret here
@gate("agent-admin", kind="action")
def start_google_mint(request: HttpRequest, slug: str, payload: GoogleMintStartIn | None = None) -> GoogleMintOut:
    """For the agent's owner or an admin (the mint replaces its `gog-token`). Hands
    the sign-in to one of the agent's online runners; 409 `no_mint_runner` when none
    is online — there is no fallback, because canopy never holds the token. Poll
    `get_google_mint` until `authorize_url` is set (a few seconds), then open it with
    a top-level navigation: a redirect followed inside a fetch shows nothing."""
    agent = agent_for_admin(request, slug)
    try:
        mint = google_mint.start(agent, user=request.user, login_hint=payload.login_hint if payload else "")
    except google_mint.MintRefused as exc:
        raise mint_problem(exc) from exc
    return mint_out(mint)


@router.get("/{slug}/google/mint/{mint_id}", response=GoogleMintOut,
            summary="How a Google sign-in for this agent is going")
@gate("agent-admin")
def get_google_mint(request: HttpRequest, slug: str, mint_id: uuid.UUID) -> GoogleMintOut:
    """`status` and, once it ends, `outcome` — never a code or a token."""
    agent = agent_for_admin(request, slug)
    mint = google_mint.get(agent, mint_id)
    if mint is None:
        raise HttpError(404, "no such sign-in")
    return mint_out(mint)


@router.post("/{slug}/google/delegate", response={200: GoogleMintOut, **refusals(422)},
             summary="Start connecting MY OWN Google account to this agent (finished on its runner)")
# the token is exchanged and sealed on the runner to the machines that may hold it
@gate("agent-admin", kind="action")
def start_google_delegation(request: HttpRequest, slug: str, payload: GoogleDelegateIn) -> GoogleMintOut:
    """Your own Google account (`account`, e.g. you@gmail.com), or the Google account of an agent
    you own (sign in as it; 403 `not_the_lenders_owner` if you are not its owner), for the agent to use on its
    runner as a credential you delegate to it: `google-delegated-<account>`, sealed only to
    the cloud runners that run the agent and runners of your own, readable by nobody in
    canopy — you included. `services` defaults to `["gmail"]`. You must be one of the
    agent's admins: a delegated credential is in force only while its person is. 409
    `no_mint_runner` when no runner that may hold it is online. Poll
    `get_google_delegation` until `authorize_url` is set, then open it with a top-level
    navigation and sign in as `account`; you come back to the agent's connect page.
    Withdraw it at Settings, `DELETE /api/me/delegated-credentials/{id}`.
    An `account` that is not a Google account address is a 422."""
    agent = agent_for_admin(request, slug)
    try:
        mint = google_mint.start_delegated(agent, user=request.user, account=payload.account,
                                           services=payload.services, session_minutes=payload.session_minutes)
    except google_mint.MintRefused as exc:
        raise mint_problem(exc) from exc
    return mint_out(mint)


@router.get("/{slug}/google/delegate/{mint_id}", response=GoogleMintOut,
            summary="How connecting my own Google account to this agent is going")
@gate("agent-admin")
def get_google_delegation(request: HttpRequest, slug: str, mint_id: uuid.UUID) -> GoogleMintOut:
    """Your own sign-in only: `status` and, once it ends, `outcome` — never a code or a token."""
    agent = agent_for_admin(request, slug)
    mint = google_mint.get(agent, mint_id, delegated_by=request.user)
    if mint is None:
        raise HttpError(404, "no such sign-in")
    return mint_out(mint)


oauth_router = Router(auth=session_auth, tags=["agents"])


def _return_page(request: HttpRequest, *, ok: bool, heading: str, message: str, next_step: str,
                 agent_name: str = "", account: str = "") -> HttpResponse:
    """The page Google's return trip ends on when it cannot go back to the canopy page
    itself (another browser profile, or a session window): canopy's card, escaped."""
    return render(request, "agents/google_signin_return.html", {
        "ok": ok, "heading": heading, "message": message, "next_step": next_step,
        "agent_name": agent_name, "account": account})


# auth=None: Google may return the person to a browser profile that is not signed in to
# canopy — Chrome finishes a sign-in for an account another of its profiles holds IN that
# profile, which is the usual way to sign in as an agent's own Google account. The signed
# state is the capability: it names the sign-in and the person who started it, expires
# (`STATE_MAX_AGE`), and is honoured only while that sign-in is waiting for its code and
# that person is still an admin of the agent. The code alone is useless without the PKCE
# verifier, which only the runner holds, and `finish` stores no token for an account other
# than the one the sign-in expects. A canopy session for someone else is still refused.
@oauth_router.get("/google/callback", auth=None, summary="Google returns here; a runner finishes the sign-in")
@gate("signed-link")  # the signed state names the sign-in and its starter, who must still be an admin
def google_callback(request: HttpRequest, code: str = "", state: str = "", error: str = ""):
    from django.core import signing

    from ..models import Agent, AgentGoogleMint

    def back(agent, status: str, mint=None):
        # The deployment's public base (it may carry a path prefix): the same base the
        # redirect_uri is built from, so the round trip starts and ends on one address.
        root = settings.CANOPY_PUBLIC_BASE_URL.rstrip("/")
        query = urlencode({"google": status, **({"mint": str(mint.id)} if mint else {})})
        if agent is None:
            return HttpResponseRedirect(f"{root}/?{query}")
        done = status in ("pending", "ok")
        if mint is not None and mint.delegated_by_id and mint.session_minutes:
            # A session is started from a page, in a window of its own that the page closes
            # once the runner finishes: say so plainly in case it is left open.
            if done:
                return _return_page(request, ok=True, heading="Google sign-in received",
                                    message=f"{agent.name} can use your Google account for this session.",
                                    next_step="Go back to the canopy page you started from.",
                                    agent_name=agent.name, account=google_mint.expected_for(mint))
            return _return_page(request, ok=False, heading="The sign-in did not finish",
                                message="Google did not complete the sign-in.",
                                next_step="Go back to the canopy page and start it again.", agent_name=agent.name)
        if not request.user.is_authenticated:
            # Another browser profile: the agent's page would only ask it to log in to
            # canopy. Say where the result shows instead. "Received", not "connected":
            # the runner still has to finish it, and the canopy page shows how that ends.
            account = google_mint.expected_for(mint) if mint is not None else ""
            if done:
                return _return_page(request, ok=True, heading="Google sign-in received",
                                    message=f"Canopy is finishing connecting {agent.name}'s Google account.",
                                    next_step="Go back to the canopy page you started from: it shows the "
                                              "result within about 30 seconds.",
                                    agent_name=agent.name, account=account)
            return _return_page(request, ok=False, heading="The sign-in did not finish",
                                message="Google did not complete the sign-in, or the link had expired.",
                                next_step="Go back to the canopy page and start it again.",
                                agent_name=agent.name, account=account)
        if mint is not None and mint.for_team_id:
            # Lent to a team: back to the team's page, where its lent accounts are listed.
            return HttpResponseRedirect(f"{root}/w/{mint.for_team_id}/team?{query}#lent")
        if mint is not None and mint.delegated_by_id:
            # A person's own account: back to the page they connected it from.
            return HttpResponseRedirect(
                f"{root}/w/{agent.workspace.slug}/agents/{agent.slug}/connect/google?{query}")
        path = f"/w/{agent.workspace.slug}/agents/{agent.slug}/settings"
        return HttpResponseRedirect(f"{root}{path}?{query}#credentials")

    if not state:
        raise HttpError(400, "missing state")
    try:
        claims = google_oauth.unsign_state(state)
    except signing.BadSignature as exc:
        # Tampering or expiry: a code redeemed under a state we cannot vouch for could
        # attach someone else's mailbox to this agent.
        raise HttpError(400, "the sign-in link expired or was altered — start again") from exc
    if request.user.is_authenticated and str(claims.get("user")) != str(request.user.pk):
        raise HttpError(403, "this sign-in was started by a different user")

    team_mint = AgentGoogleMint.objects.filter(pk=claims.get("mint") or None, agent__slug=claims.get("agent") or "",
                                               for_team__isnull=False).select_related("agent", "for_team").first() \
        if claims.get("mint") else None
    if team_mint is not None:
        # Lent to a team: its starter must still be an owner or admin of the team, signed in or not.
        from . import team_lending  # noqa: PLC0415 — team_lending is only for this branch

        agent, mint = team_mint.agent, team_mint
        if str(mint.requested_by_id) != str(claims.get("user")):
            raise HttpError(403, "this sign-in was started by a different user")
        if not team_lending.may_lend(mint.for_team, mint.delegated_by):
            raise HttpError(403, "whoever started this sign-in is no longer an owner or admin of the team")
    elif request.user.is_authenticated:
        agent = agent_for_admin(request, claims["agent"])
    else:
        agent = Agent.objects.filter(slug=claims.get("agent") or "").first()
        if agent is None:
            raise HttpError(404, "no such agent")
    if team_mint is None:
        mint = AgentGoogleMint.objects.filter(pk=claims.get("mint") or None, agent=agent).first() \
            if claims.get("mint") else None
    if mint is not None and str(mint.requested_by_id) != str(claims.get("user")):
        raise HttpError(403, "this sign-in was started by a different user")
    if mint is not None and team_mint is None and not request.user.is_authenticated:
        starter = mint.delegated_by or mint.requested_by
        if starter is None or not agent.is_admin(starter):
            raise HttpError(403, "whoever started this sign-in is no longer an admin of this agent")
    if mint is None:
        return back(agent, "expired")
    mint = google_mint.receive_code(mint, code=code, error=error)
    if mint.status == AgentGoogleMint.COMPLETING:
        return back(agent, "pending", mint)
    return back(agent, mint.outcome or "expired", mint)

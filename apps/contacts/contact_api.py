"""`/api/contact/…` — everything a person with no canopy account may reach.

**The prefix is the security boundary, not a convention.** A `ContactToken`
produces no `request.user`, so `LoginRequiredMiddleware` refuses every path in
canopy except the ones listed there — and `/api/contact/` is the only prefix
listed. A surface becomes reachable by a contact by being moved here
deliberately, never by a view forgetting to check who is calling.

That is the opposite of the arrangement that failed before. `Agent.workspace`
was nullable and six predicates each grew a "no tenant ⇒ allow" leg, because
the decision was distributed across everything that happened to receive one.
Here it is made once, in a tuple of path prefixes.
"""

from __future__ import annotations

import logging

from canopy_sdk import attested_context as wire
from canopy_sdk import contract
from django.core.cache import cache
from django.http import HttpRequest
from ninja import Router, Schema
from ninja.errors import HttpError
from ninja.security import HttpBearer

from apps.agents.published_profiles import contact_scoped, page_sites, surface_of
from apps.api.route_gates import gate
from apps.canopy_sessions.conversation_keys import CannotHold
from apps.canopy_sessions.models import Session
from apps.canopy_sessions.schemas import (
    MessagePageOut,
    PageActionOut,
    PageActionResultIn,
    PageActionsDeclareIn,
    PageActionSpec,
    PageStateIn,
    PageStateOut,
)
from apps.canopy_sessions.services import note_request_grant
from apps.common import streaming
from apps.harness.runner_requirements import SENSITIVE_DATA
from apps.embedding import assertions
from apps.embedding import defaults as agent_defaults
from apps.embedding.audit import client_ip
from apps.embedding.audit import record as audit
from apps.embedding.rate_limit import (
    ContactSendRateLimitError,
    ContactTokenRateLimitError,
    check_contact_send,
    check_contact_token_client,
    check_contact_token_issuer,
)
from apps.harness import acting_person, latency, sensitivity
from apps.harness import initiator as who
from apps.harness.models import Turn, TurnEvent
from apps.harness.schemas import TurnOut
from apps.host_grants.reply_relay import final_reply
from apps.tokens.models import ContactToken, EmbedAuditLog
from apps.tokens.schemas import WsTicketOut

#: Published as `tokens_contact_<name>` before this module moved from apps/tokens;
#: those operationIds are MCP tool names and `generated.ts` keys, so they stay.
OPERATION_LABEL = "tokens_contact"

log = logging.getLogger(__name__)

#: A contact's session is short and re-established from the host's assertion,
#: which the host can mint again at any time without troubling the visitor.
#: There is no refresh: a contact's session is a visit, not a login.
CONTACT_TOKEN_TTL_SECONDS = 30 * 60

#: When the arrival carried a host grant, the token lives only this long, so
#: the widget re-mints — and the host issues a fresh ID-JAG — while the visitor is
#: using it (host grant contract v1, "Freshness"). The panel's client refetches a
#: token 5 minutes before it expires, so ten minutes means a fresh grant about every
#: five. The panel asks for a grant only once the person has sent a message in it,
#: and the person confirms it with their passkey; each re-mint inherits that
#: confirmation and its end (`host_grants._inherit`), so one touch lasts 30 minutes
#: however often the token is renewed. Only a canopy user arriving as themselves
#: gets one: a contact has no passkey.
HOST_GRANT_REMINT_SECONDS = 10 * 60


class ContactAuth(HttpBearer):
    """Requires a resolved contact — never a user, never an app on its own."""

    def authenticate(self, request: HttpRequest, token: str):
        contact = getattr(request, "contact", None)
        if contact is None:
            return None
        # Returned as the "user" Ninja stamps on the request; the views read
        # `request.contact`. Returning the contact rather than True keeps
        # `request.auth` meaningful in a traceback.
        return contact


contact_auth = ContactAuth()
contact_router = Router(auth=contact_auth, tags=["contact"])

#: Unauthenticated: the assertion IS the credential.
contact_token_router = Router(auth=None, tags=["contact"])


class ContactTokenIn(Schema):
    assertion: str
    #: An agent the site may offer — the agent the visitor is arriving for.
    #:
    #: Each tenant registers a site itself, so `iss` names a site only within a
    #: tenant. The assertion's signed `canopy_workspace` claim says which one
    #: directly; without it, this agent's workspace does. Neither = the one live
    #: site with that name, which is what every integration written before this
    #: meant — and a 409 `ambiguous_issuer` once a second tenant registers the
    #: same name. Both = they must agree (409 `workspace_mismatch`).
    agent_slug: str = ""
    #: Optional: an ID-JAG the site issued for its OWN MCP server, naming the
    #: same visitor (host grant contract v1). canopy redeems it so the agent can
    #: call the site's tools AS this visitor. Absent, or refused, the chat opens
    #: exactly as before and the agent simply cannot reach the site as them.
    id_jag: str = ""


class ContactTokenOut(Schema):
    token: str
    expires_at: str
    contact_id: int
    display_name: str
    #: "user" when the visitor has an existing canopy account they arrive as
    #: (the token is then a delegated USER token — their own ACL); "contact"
    #: otherwise. The widget does not need this (it discovers its principal),
    #: but a host that behaves differently for its canopy users can read it.
    kind: str = "contact"
    #: Whether a host grant was redeemed on this arrival — i.e. whether the
    #: agent can reach this site's tools as this visitor until the token next
    #: needs re-minting. Never the grant itself.
    host_grant: bool = False


class ContactAgentOut(Schema):
    slug: str
    name: str
    description: str
    #: The one to open on: the agent the page bound, else the site's default
    #: (a contact has no preference of their own). At most one row is true.
    default: bool = False


class ContactMeOut(Schema):
    contact_id: int
    display_name: str
    identity: str
    app: str
    agents: list[ContactAgentOut]


_STATUS = {
    "malformed": 400, "no_issuer": 400, "incomplete": 400, "no_subject": 400,
    "no_jti": 400, "unknown_issuer": 401, "bad_signature": 401, "no_key": 401,
    "wrong_audience": 401, "expired": 401, "too_long": 400, "replayed": 401,
    "rate_limited": 429, "ambiguous_issuer": 409, "workspace_mismatch": 409,
    "bad_workspace": 400, "bad_channel": 400,
}


@contact_token_router.post("/contact-token", response=ContactTokenOut, auth=None,
                           summary="Exchange a signed assertion for a contact token")
# auth=None; site-signed assertion (+ optional ID-JAG)
@gate("host", kind="ephemeral-credential", step_up="a contact token; no browser session")
def contact_token(request: HttpRequest, payload: ContactTokenIn) -> ContactTokenOut:
    """A host site vouches for one of its visitors, and gets them a session.

    No `Authorization` header: the assertion is the credential, and that is the
    point. A shared secret would still have to exist, be distributed, and be
    the thing an attacker looks for — whereas a signature proves the claim
    without canopy holding anything that could make one.

    The workspace comes from the app's own row, never the assertion. The
    assertion's `canopy_workspace` (or the named agent) only SELECTS which
    tenant's registration of the site name to verify against — and only that
    registration's keys can make it verify — so a host cannot place its
    visitor in a tenant whose registration does not hold its key.
    """
    from apps.contacts import services as contact_services

    # Two budgets, in the order the work happens. This endpoint is
    # unauthenticated: the assertion IS the credential, so there is nobody to
    # bill until one has been checked, and a limit checked after the signature
    # has not saved the CPU the signature cost.
    try:
        check_contact_token_client(client_ip(request))
    except ContactTokenRateLimitError as exc:
        audit(event=EmbedAuditLog.EXCHANGE, request=request, ok=False,
              reason="rate_limited", detail="per-client, before parsing")
        raise HttpError(429, f"rate_limited: {exc}")

    try:
        # Named, not yet trusted. Nothing may act on this app until the
        # signature verifies below — it is read here only to bill the right
        # budget for the verification it is about to ask for.
        claimed = assertions.issuer_of(payload.assertion, agent_slug=payload.agent_slug)
    except assertions.AssertionError_ as exc:
        audit(event=EmbedAuditLog.EXCHANGE, request=request, ok=False,
              reason=exc.code, detail="signed assertion")
        raise HttpError(_STATUS.get(exc.code, 401), f"{exc.code}: {exc.message}")

    try:
        # The site's own budget when a superuser set one (a relay site mints one token
        # per person per half hour), else the deployment's.
        check_contact_token_issuer(claimed.name, getattr(claimed, "contact_token_issuer_limit", None))
    except ContactTokenRateLimitError as exc:
        audit(event=EmbedAuditLog.EXCHANGE, request=request, app=claimed, ok=False,
              reason="rate_limited", detail="per-issuer")
        raise HttpError(429, f"rate_limited: {exc}")

    try:
        app, claims = assertions.verify_for_issuer(payload.assertion,
                                                       agent_slug=payload.agent_slug)
    except assertions.AssertionError_ as exc:
        audit(event=EmbedAuditLog.EXCHANGE, request=request, ok=False,
              reason=exc.code, detail="signed assertion")
        raise HttpError(_STATUS.get(exc.code, 401), f"{exc.code}: {exc.message}")

    # What the site requires of the runner its visitor's conversations run on
    # (`sensitive_data`). Read only from a VERIFIED assertion, carried on the token minted
    # below, and stamped from there onto every session that token touches.
    try:
        runner_reqs = contract.parse_runner_requirements(
            claims.get(contract.RUNNER_REQUIREMENTS_CLAIM))
    except ValueError as exc:
        # Refused, not ignored: ignoring it would drop a requirement the host
        # believes it made, and run its visitor wherever routing says.
        audit(event=EmbedAuditLog.EXCHANGE, request=request, app=app, ok=False,
              reason="bad_runner_requirements", detail=str(exc)[:200])
        raise HttpError(400, f"bad_runner_requirements: {exc}")

    # The agent the site BOUND this arrival to (a page that chose its agent), from
    # the VERIFIED assertion. It must be the agent the request names — the one
    # the site was resolved by and `_tenant_for` checks against its allow-list —
    # so the token cannot be bound to one agent while the tenant check ran on
    # another. Refused, never served unbound: unbound widens what the host narrowed.
    try:
        bound_slug = contract.parse_agent_claim(claims.get(contract.AGENT_CLAIM))
    except ValueError as exc:
        audit(event=EmbedAuditLog.EXCHANGE, request=request, app=app, ok=False,
              reason="bad_agent", detail=str(exc)[:200])
        raise HttpError(400, f"bad_agent: {exc}")
    if bound_slug and bound_slug != (payload.agent_slug or "").strip():
        audit(event=EmbedAuditLog.EXCHANGE, request=request, app=app, ok=False,
              reason="agent_mismatch",
              detail=f"signed={bound_slug!r} named={payload.agent_slug!r}")
        raise HttpError(400, f"agent_mismatch: the assertion is bound to {bound_slug!r}; "
                             f"send agent_slug={bound_slug!r}")

    # A RELAY arrival (`contract.CHANNEL_CLAIM`): the site carries this person's
    # conversation server-to-server over a channel of its own, from the VERIFIED
    # assertion. Refused, not ignored, when malformed: ignoring it would serve a
    # relay as a widget and record the wrong channel on every turn.
    try:
        relay_channel = contract.parse_channel_claim(claims.get(contract.CHANNEL_CLAIM))
    except ValueError as exc:
        audit(event=EmbedAuditLog.EXCHANGE, request=request, app=app, ok=False,
              reason="bad_channel", detail=str(exc)[:200])
        raise HttpError(400, f"bad_channel: {exc}")

    try:
        workspace = _tenant_for(app, payload.agent_slug)
    except HttpError:
        audit(event=EmbedAuditLog.EXCHANGE, request=request, app=app, ok=False,
              reason="not_granted", detail=f"agent={payload.agent_slug!r}")
        raise
    bound_agent = None
    if bound_slug:
        from apps.agents.models import Agent

        # `_tenant_for` just proved the site offers it; its own workspace's row
        # only, as `delegation.offered_agent_ids` reads it.
        bound_agent = Agent.objects.filter(slug=bound_slug,
                                           workspace_id=app.workspace_id).first()
        if bound_agent is None:
            audit(event=EmbedAuditLog.EXCHANGE, request=request, app=app, ok=False,
                  reason="not_granted", detail=f"agent={bound_slug!r}")
            raise HttpError(403, f"not_granted: {app.name!r} does not offer an agent "
                                 f"named {bound_slug!r}")
    # Only for an arrival that is going to be served: a refused one says
    # nothing about what the site is asking of the visitors it does serve.
    if list(runner_reqs) != (app.last_runner_requirements or []):
        type(app).objects.filter(pk=app.pk).update(last_runner_requirements=list(runner_reqs))

    contact = contact_services.record_embed_visitor(
        workspace=workspace,
        app=app,
        external_id=str(claims.get("sub") or ""),
        email=str(claims.get("email") or ""),
        display_name=str(claims.get("name") or ""),
        # A verified signature over this specific visitor. Tier 2 on the shared
        # ladder — the same standing as a DKIM-signed message, and honestly not
        # more: it proves the SITE said this, not that the human is who the site
        # thinks. Person-level identity still needs `promote_to_user`.
        grade="app_signed",
        detail=f"jti={claims.get('jti')} iss={claims.get('iss')}",
    )
    if contact is None:
        raise HttpError(400, "the assertion does not identify a visitor")

    # A relay arrival is always served as the CONTACT: the person is on the host's
    # channel, not at a canopy browser, and a delegated USER token would hand the host
    # their whole conversation history and the `/api/contact/` routes a relay drives
    # would refuse it.
    user = None if relay_channel else \
        contact_services.resolve_arrival(app=app, contact=contact, claims=claims)
    grant = _redeem_host_grant(request, app, payload.id_jag, claims=claims,
                               contact=contact, user=user, runner_requirements=runner_reqs,
                               agent=bound_agent)
    granted = grant is not None
    ttl = HOST_GRANT_REMINT_SECONDS if granted else CONTACT_TOKEN_TTL_SECONDS
    if user is not None:
        # An existing canopy account arrives AS ITSELF: a delegated user token,
        # the same short-lived revocable row canopy's own widget mints. Never a
        # new account — resolve_arrival only finds, it does not create.
        from apps.tokens.models import DelegatedToken

        raw, token = DelegatedToken.issue(app=app, user=user, ttl_seconds=ttl,
                                          assurance=DelegatedToken.ASSURANCE_HOST_SIGNED,
                                          runner_requirements=runner_reqs,
                                          bound_agent=bound_agent, host_grant=grant)
        audit(event=EmbedAuditLog.EXCHANGE, request=request, app=app, subject=user,
              detail=f"contact={contact.identity} arrived as user {user.pk} "
                     f"(assurance=host_signed) ttl={ttl}s host_grant={granted}"
                     f"{f' agent={bound_slug}' if bound_slug else ''}")
        return ContactTokenOut(token=raw, expires_at=token.expires_at.isoformat(),
                               contact_id=contact.pk, display_name=contact.display_name,
                               kind="user", host_grant=granted)

    raw, token = ContactToken.issue(app=app, contact=contact, ttl_seconds=ttl,
                                    runner_requirements=runner_reqs,
                                    verified_email=_trusted_email(app, claims),
                                    bound_agent=bound_agent, host_grant=grant,
                                    channel=relay_channel)
    audit(event=EmbedAuditLog.EXCHANGE, request=request, app=app,
          detail=f"contact={contact.identity} grade=app_signed ttl={ttl}s host_grant={granted}"
                 f"{f' agent={bound_slug}' if bound_slug else ''}"
                 f"{f' relay={relay_channel}' if relay_channel else ''}")
    return ContactTokenOut(
        token=raw,
        expires_at=token.expires_at.isoformat(),
        contact_id=contact.pk,
        display_name=contact.display_name,
        host_grant=granted,
    )


def _trusted_email(app, claims: dict) -> str:
    """The visitor's address as an HCP identity — only from a site canopy trusts
    for it (`AppCredential.asserts_verified_email`), and only when that site signed
    `email_verified: true` for it on this arrival. "" otherwise: an untrusted
    site's address stays what `record_embed_visitor` says it is — recorded, never
    an identity."""
    if not getattr(app, "asserts_verified_email", False) or claims.get("email_verified") is not True:
        return ""
    from apps.contacts import services as contact_services

    return contact_services._normalize(str(claims.get("email") or ""))


def _redeem_host_grant(request, app, id_jag: str, *, claims: dict, contact, user,
                       runner_requirements=(), agent=None):
    """Redeem the site's ID-JAG, if it sent one: the `HostGrant`, or None. Never
    fails the arrival.

    Only ever called AFTER the arrival assertion verified, so the visitor it
    names is one the site has just vouched for; `check_id_jag` then requires
    the grant to name that same `sub`. Every refusal is an Event (and a log
    line with the code — never the token), because "the agent could not reach
    the site as me" otherwise has nowhere to be seen.
    A contact is never redeemed one: an act-as-you permission is confirmed with a
    passkey, which only a canopy user has. Nothing is recorded for that — a host
    sending a grant with every arrival is not misconfigured.
    """
    from apps.host_grants import host_grants

    if user is None or not (id_jag or "").strip():
        return None
    subject = str(claims.get("sub") or "").strip()
    if len(id_jag) > host_grants.MAX_ID_JAG_BYTES:
        host_grants.record_outcome(app, ok=False, subject=subject, code="too_large")
        return None
    try:
        grant = host_grants.redeem(app, id_jag.strip(), subject=subject,
                                   contact=contact, user=user,
                                   runner_requirements=runner_requirements, agent=agent)
    except host_grants.HostGrantError as exc:
        log.warning("host grant refused for %s: %s", app.name, exc.code)
        host_grants.record_outcome(app, ok=False, subject=subject, code=exc.code,
                                   detail=exc.message)
        return None
    except Exception as exc:  # noqa: BLE001 - a bug here must not close the chat
        log.exception("host grant redemption failed for %s", app.name)
        host_grants.record_outcome(app, ok=False, subject=subject, code="error",
                                   detail=type(exc).__name__)
        return None
    host_grants.record_outcome(app, ok=True, subject=subject, scope=grant.scope)
    if grant.confirmed_at is not None:
        # MCP Apps: list the site's tools as this visitor in the background, so a
        # result from the agent's own login (path D) finds its View. Only once the
        # person confirmed the page (else at their passkey, `grants_api`).
        from apps.mcp_apps_host import mcp_apps_views

        mcp_apps_views.refresh_index_soon(app, grant)
    return grant


@contact_router.post("/ws-ticket", response=WsTicketOut,
                     summary="Trade this contact token for a one-time socket ticket")
@gate("contact", kind="ephemeral-credential")  # a one-time socket ticket standing for the caller's own contact token
def contact_ws_ticket(request: HttpRequest) -> WsTicketOut:
    """A single-use ticket to open my chat socket with, in place of the token.

    Open the socket with `?ticket=<ticket>` instead of `?token=`: the ticket
    works once, within `expires_in` seconds. Fetch a fresh one for every
    connection, reconnects included.
    """
    from apps.tokens import ws_ticket

    return WsTicketOut(ticket=ws_ticket.mint(ws_ticket.bearer(request)),
                       expires_in=ws_ticket.TICKET_TTL_SECONDS)


@contact_router.get("/me", response=ContactMeOut, summary="Who canopy thinks I am")
@gate("contact")
def contact_me(request: HttpRequest) -> ContactMeOut:
    """The contact's own view: themselves, and the agents this site may offer.

    Deliberately not the workspace's agent index. A contact is not a member, so
    the list is the app's allowlist and nothing is intersected with memberships
    they do not have — the same three-way question `/api/embed/agents` answers
    for users, minus the leg that does not apply.
    """
    from apps.agents.models import Agent

    contact = request.contact
    app = request.delegated_app
    rows = _for_contacts(app, _bound(request, (
        Agent.objects.filter(embedding_apps__app=app, workspace_id=contact.workspace_id)
        .order_by("slug")
        .distinct()
    ), "pk"), request)
    chosen = agent_defaults.resolve([a.pk for a in rows], app=app,
                                    bound_agent_id=getattr(request, "bound_agent_id", None))
    return ContactMeOut(
        contact_id=contact.pk,
        display_name=contact.display_name,
        identity=contact.identity,
        app=app.name,
        agents=[
            ContactAgentOut(slug=a.slug, name=a.name, description=a.description,
                            default=a.pk == chosen.default_id)
            for a in rows
        ],
    )


# --- a contact's own conversations --------------------------------------------
#
# Mirrored here rather than opened up on `/api/canopy-sessions/`, and the
# duplication is the point: those routes stay strictly user-only, so a contact
# cannot reach one by a view forgetting to ask who is calling. Each of these is
# a thin delegation to the same service the user-facing route calls, so the two
# cannot drift on behaviour — only on who is allowed through.


class ContactSessionOut(Schema):
    id: str
    agent_slug: str | None
    title: str
    #: See `SessionOut.opening`.
    opening: str = ""
    status: str
    created_at: str
    #: The host's own descriptive keys, as it set them (e.g. ace-web's
    #: `origin_key`, `opp_slug`) — never canopy's (`host_metadata`).
    metadata: dict = {}
    #: See `SessionOut.origin_resource`.
    origin_resource: str = ""


class ContactSessionCreateIn(Schema):
    agent_slug: str
    title: str = ""
    #: The host's link for this conversation — the same rule as a user's
    #: (`canopy_sessions.services.host_metadata`), so a contact's chat carries
    #: e.g. its opportunity exactly as a user's does.
    metadata: dict = {}


class ContactSendIn(Schema):
    text: str
    client_id: str = ""
    #: The routing SOURCE, as a user's send may declare it — so a host's work for a
    #: contact (ace-web's runs: `ace_web`) routes like the same host's work for a
    #: user. Only sources a caller may name; `email` and `slack` are channels
    #: canopy attests itself. A relay token (one minted with `canopy_channel`) may
    #: also name `site_message`, which is its default.
    origin: str = ""
    #: What the host knows about this moment, ATTESTED: a compact JWS signed with the
    #: site's own key (`typ: canopy-context+jwt`; `canopy_sdk.attested_context`), about
    #: this conversation (`session`) and this person (`sub`, the id the site signed into
    #: their arrival). The agent reads it on this turn only, beside the words and
    #: labelled as the host's. Another person's or conversation's is refused 422
    #: `context_mismatch`; one that does not verify, 422 `bad_context`.
    context: str | None = None
    #: When the HOST stored the person's message (ISO 8601 or epoch seconds), so the
    #: wait canopy measures starts where the person's did (`harness.latency`). A time
    #: in the future or hours old is ignored, never refused: it only feeds a trace.
    received_at: str | float | None = None


def _tenant_for(app, agent_slug: str):
    """Which tenant this token is for: the site's own, always.

    The site was already resolved inside the named workspace's or agent's
    tenant (`embed_apps.resolve_site`), so there is no tenant left to choose — only
    whether this tenant's site may offer the agent. Checked separately because
    a tenant can register a site and not yet allow it any agents, and "not
    authorized" with no reason sends an integrator to re-read their keys.
    """
    slug = (agent_slug or "").strip()
    # Same answer for "no such agent" and "not offered here": a site must not
    # be able to discover a tenant's agents by guessing slugs.
    if slug and not app.allowed_agents.filter(agent__slug=slug).exists():
        raise HttpError(403, f"not_granted: {app.name!r} does not offer an agent "
                             f"named {slug!r}")
    return app.workspace


def _for_contacts(app, agents, request=None) -> list:
    """The agents of `agents` a contact may talk to on `app`'s pages: never one that
    serves the site on pages (`published_profiles.page_sites`) — on a page such an agent
    reaches the site only as the person, under an act-as-you permission confirmed with a
    passkey, and with its own login there withheld; a contact has no passkey, so it could
    do nothing there — UNLESS its owner marked its entry for the site `contact_scoped`
    (`published_profiles.contact_scoped`). Then a contact's turn reaches the site's tools
    bound to that one contact, the site authorizing every call against them
    (`host_gateway.resolve`'s subject mode). A site offering only agents of the first kind
    shows a contact no panel.

    An agent whose entry serves a SURFACE of the site (`surface_of`) holds only conversations
    that are not sensitive (`apps/host_grants/surfaces.py`), so an arrival the site signed as
    requiring sensitive-data runners (its pages') is never offered it: the panel on a staff
    page lists none of the site's worker agents. (Starting one is refused with the reason,
    `start_session`'s `surface_mismatch`, so that path passes no request.)"""
    sensitive = SENSITIVE_DATA in (getattr(request, "runner_requirements", None) or ())
    return [a for a in agents
            if (app.name not in page_sites(a) or contact_scoped(a, app.name))
            and not (sensitive and surface_of(a, app.name))]


def _bound(request: HttpRequest, rows, field: str = "agent_id"):
    """`rows` narrowed to the one agent this contact's token is bound to (a page
    that chose its agent — `ContactToken.bound_agent`), if it is. Every contact
    route that names an agent or a conversation passes through this, so a token
    minted on a data page for `labsdata` can neither start nor continue a
    conversation with any other agent the site offers."""
    bound = getattr(request, "bound_agent_id", None)
    return rows.filter(**{field: bound}) if bound else rows


def _session_or_404(request: HttpRequest, session_id):
    """This contact's session, or 404. Never anybody else's.

    `contact_session_q` is disjoint from `visible_session_q` by construction,
    so there is no ordering of gates here to get wrong — a user's conversation
    simply is not in the set this can return.
    """
    from apps.canopy_sessions.access import contact_session_q
    from apps.canopy_sessions.models import Session

    session = (
        _bound(request, Session.objects.select_related("agent")
               .filter(contact_session_q(request.contact)))
        .filter(pk=session_id)
        .first()
    )
    if session is None:
        raise HttpError(404, "session not found")
    return session


def _session_out(s) -> ContactSessionOut:
    from apps.canopy_sessions.services import is_host_key
    from apps.canopy_sessions.transcript_read import opening_of

    return ContactSessionOut(
        id=str(s.id),
        agent_slug=s.agent.slug if s.agent_id else None,
        title=s.title,
        opening=opening_of(s),
        status=s.status,
        created_at=s.created_at.isoformat(),
        metadata={k: v for k, v in (s.metadata or {}).items() if is_host_key(k)},
        origin_resource=s.origin_resource,
    )


@contact_router.post("/sessions", response=ContactSessionOut,
                     summary="Start a conversation with an agent this site offers")
@gate("contact", kind="conversation")
def start_session(request: HttpRequest, payload: ContactSessionCreateIn) -> ContactSessionOut:
    """The agent must be one the SITE was allowed to offer.

    Not one the contact can reach — a contact reaches nothing, having no
    membership. So this is the app's allowlist intersected with the contact's
    own workspace, and there is deliberately no third leg.
    """
    from apps.agents.models import Agent

    contact = request.contact
    app = request.delegated_app
    agent = (
        _bound(request, Agent.objects.filter(
            slug=payload.agent_slug,
            embedding_apps__app=app,
            workspace_id=contact.workspace_id,
        ), "pk")
        .first()
    )
    if agent is None or not _for_contacts(app, [agent]):
        raise HttpError(404, f"{payload.agent_slug!r} is not offered here")

    from apps.canopy_sessions import services as session_services

    try:
        metadata = session_services.host_metadata(payload.metadata)
    except ValueError as exc:
        raise HttpError(422, str(exc))
    # Server-owned, from the token: which site, and its runner requirements.
    session_services.stamp_host_metadata(metadata, request)
    # The part of the site the agent's entry serves: a contact holds a conversation only on a
    # surface the site declares not sensitive, or on the site itself as before.
    from apps.host_grants import surfaces  # noqa: PLC0415 — as `_redeem_host_grant`'s: loads with a call

    try:
        surface = surfaces.for_contact(app, agent)
    except surfaces.SurfaceRefused as exc:
        raise HttpError(422, f"{exc.code}: {exc.message}") from None
    if surface is not None:
        if sensitivity.is_sensitive(Session(metadata=metadata)):
            # The surface holds no sensitive data, and this arrival requires sensitive-data
            # runners: refused, never dropped, as a requirement the site signed is never dropped.
            raise HttpError(422, f"surface_mismatch: {app.name}'s {surface.name!r} surface holds no "
                                 "sensitive data, and this arrival requires it; sign its visitors' "
                                 "assertions with no sensitive_data runner requirement")
        metadata[surfaces.SESSION_KEY] = surface.name
    # A sensitive site's conversation is sealed to its people's vault keys, and a
    # contact has none: refused before the conversation exists.
    if sensitivity.is_sensitive(Session(metadata=metadata)):

        raise HttpError(422, str(CannotHold()))
    # The same constructor a user's session goes through — so a contact's
    # conversation is recorded the same way (its transcript is its record under a
    # real runner) — with no `created_by`: there is no user, and leaving it null is
    # what keeps this row out of `visible_session_q` for every member of the tenant.
    session = session_services.create_session(
        workspace=contact.workspace, agent=agent, contact=contact,
        title=(payload.title or "")[:200], metadata=metadata,
    )
    audit(event=EmbedAuditLog.MINT, request=request, app=app,
          detail=f"contact={contact.identity} started session {session.id} with {agent.slug}")
    from apps.harness import prepare  # noqa: PLC0415 — harness loads with a call

    prepare.ring(session)
    return _session_out(session)


@contact_router.get("/sessions", response=list[ContactSessionOut],
                    summary="My conversations on this site")
@gate("contact")
def list_sessions(request: HttpRequest, source: str = "", origin_key: str = "",
                  opp_slug: str = "", opp_run_id: str = "", resource: str = "",
                  page_path: str = "", state: str = "all") -> list[ContactSessionOut]:
    """The same host filters a user's list takes, over the contact's OWN
    conversations only — a filter narrows, it never widens what `contact_session_q`
    already allows. `state` is `active` (not archived), `archived`, or `all`
    (the default)."""
    from apps.canopy_sessions.access import contact_session_q
    from apps.canopy_sessions.models import Session

    # `all` stays the default so a host that never passed `state` sees the list
    # it always saw; the widget asks for `active` so a chat its visitor closed
    # stays closed.
    if state not in ("active", "archived", "all"):
        raise HttpError(422, "state must be one of: active, archived, all")
    rows = _bound(request, Session.objects.select_related("agent")
                  .filter(contact_session_q(request.contact)))
    if state == "active":
        rows = rows.filter(status=Session.ACTIVE)
    elif state == "archived":
        rows = rows.filter(status=Session.ARCHIVED)
    from apps.canopy_sessions.services import host_filters
    from apps.canopy_sessions.transcript_read import with_opening

    rows = host_filters(rows, source=source, origin_key=origin_key, opp_slug=opp_slug,
                        opp_run_id=opp_run_id, resource=resource, page_path=page_path)
    return [_session_out(s) for s in with_opening(rows).order_by("-created_at")[:50]]


@contact_router.get("/sessions/{session_id}", response=ContactSessionOut,
                    summary="One of my conversations")
@gate("contact")
def get_session(request: HttpRequest, session_id: str) -> ContactSessionOut:
    return _session_out(_session_or_404(request, session_id))


@contact_router.post("/sessions/{session_id}/archive", response=ContactSessionOut,
                     summary="Put one of my conversations away")
@gate("contact", kind="conversation")
def contact_archive_session(request: HttpRequest, session_id: str) -> ContactSessionOut:
    """Takes it off `state=active`, so a list that asks for active
    conversations stops offering it. Idempotent, and nothing is deleted: the
    conversation and its record are untouched."""
    from apps.canopy_sessions.models import Session

    session = _session_or_404(request, session_id)
    if session.status != Session.ARCHIVED:
        session.status = Session.ARCHIVED
        session.save(update_fields=["status", "updated_at"])
    return _session_out(session)


@contact_router.post("/sessions/{session_id}/send", response=dict,
                     summary="Say something")
@gate("contact", kind="conversation")
def send(request: HttpRequest, session_id: str, payload: ContactSendIn) -> dict:
    from apps.canopy_sessions import send_paths

    session = _session_or_404(request, session_id)
    if not payload.text.strip():
        raise HttpError(422, "message text is required")
    from apps.harness.schemas import chat_send_origin

    relay = bool(getattr(request, "relay_channel", ""))
    try:
        origin = chat_send_origin(payload.origin, relay=relay)
    except ValueError as exc:
        raise HttpError(422, str(exc)) from None
    if relay and not origin:
        origin = contract.RELAY_ORIGIN  # `Turn.ORIGIN_SITE_MESSAGE`
    attested = _attested_context(request, session, payload.context) if payload.context else None
    _spend_send(request)

    # The page this was sent from: the agent reaches its site through that page's grant.
    note_request_grant(session, request)

    # `user` is the anonymous request user. `enqueue_turn` ignores an
    # unauthenticated one, so the turn simply carries no `enqueued_by` — which
    # is correct: nobody with an account sent this. A routing rule that wants
    # to know reads `turn.session.contact`, the authoritative answer.
    message, turn = send_paths.send_from(
        "contact", session=session, text=payload.text, user=request.user,
        client_id=payload.client_id, origin=origin or None,
        runner_requirements=getattr(request, "runner_requirements", ()),
        # A contact's own token is their chat surface (the widget).
        chat_surface=True,
        initiator=who.for_request(request, via=who.channel(request, "contact")),
        origin_ref={HOST_CONTEXT_KEY: attested} if attested else None,
    )
    if turn is not None and payload.received_at is not None:
        received = latency.site_received_at(payload.received_at)
        if received is not None:
            latency.mark(turn, site_received=received)
    return {"turn_id": str(turn.id) if turn else None, "message_id": message.id,
            "note": send_paths.not_run_note(turn)}


#: Where a send's attested context is kept on its turn (`Turn.origin_ref`), and what
#: the envelope's `host_context` block is built from (`caller_context._host_context`).
HOST_CONTEXT_KEY = "host_context"


def _attested_context(request: HttpRequest, session, token: str) -> dict:
    """The site's signed context for this send, verified: `{site, format, body}`.

    Checked against the SITE's own keys (`assertions.keys_for_app`, the keys its
    arrival assertion verified with), and bound to this conversation and this
    person: a site cannot put words in another person's turn, or carry a context
    from one conversation into another. Its `jti` is spent once, failing closed.
    A sensitive conversation keeps no plaintext the person did not seal, so a
    context there is refused rather than stored open."""
    app = request.delegated_app
    if sensitivity.is_sensitive(session):
        raise HttpError(422, "bad_context: a sensitive conversation takes no host context")
    try:
        keys = assertions.keys_for_app(app, token)
    except assertions.AssertionError_ as exc:
        raise HttpError(422, f"bad_context: {exc.code}: {exc.message}") from None

    def spend(claims: dict) -> None:
        ttl = max(1, int(claims["exp"]) - int(claims["iat"]) + contract.LEEWAY_SECONDS)
        # Fails CLOSED: a cache that cannot record the jti reads as a replay.
        if not cache.add(f"host-context:jti:{app.pk}:{claims['jti']}", 1, timeout=ttl):
            raise wire.ContextError("replayed", "this context has already been used")

    try:
        claims = wire.verify_context(token, keys, site=app.name, sub=session.contact.external_id,
                                     session=str(session.pk), spend_jti=spend,
                                     algorithms=assertions.allowed_algorithms())
    except wire.ContextError as exc:
        if exc.code == "mismatch":
            raise HttpError(422, f"context_mismatch: {exc.message}") from None
        raise HttpError(422, f"bad_context: {exc.code}: {exc.message}") from None
    return {"site": app.name, "format": claims["format"], "body": claims["body"]}


def _spend_send(request: HttpRequest) -> None:
    """Count this send against the contact's budget (`rate_limit.check_contact_send`):
    429 `rate_limited` over it. After the request is known to be well-formed, so a
    malformed one costs nothing, and before anything is written."""
    try:
        check_contact_send(request.contact.pk)
    except ContactSendRateLimitError as exc:
        # Logged, not audited: a host looping on one person would otherwise write
        # an audit row per refused send.
        log.info("contact %s over its send budget: %s", request.contact.pk, exc)
        raise HttpError(429, f"rate_limited: {exc}") from None


@contact_router.get("/sessions/{session_id}/messages", response=MessagePageOut,
                    summary="Earlier messages")
@gate("contact")
def messages(request: HttpRequest, session_id: str, before: int, limit: int = 50):
    """The SAME page a user's scroll-back returns (`MessagePageOut`), so a chat UI
    renders a contact's conversation with the one renderer it already has.

    """
    from apps.api.pagination import clamp_limit
    from apps.canopy_sessions import transcript_read as session_transcript_read
    from apps.canopy_sessions.schemas import MessageOut

    session = _session_or_404(request, session_id)
    rows, has_more = session_transcript_read.messages_before(
        session, before=before, limit=clamp_limit(limit)
    )
    # A contact only ever talks through a widget, which never shows tool calls
    # (except a tool result that carries an app View — `for_widget`).
    from apps.mcp_apps_host import mcp_apps_views

    # The contact is the conversation's own person, on its own surface: a sensitive
    # conversation reads back for them (`sensitivity.reads_content`).
    rows = sensitivity.readable(rows, session, chat_surface=True, contact=request.contact)
    mcp_apps_views.annotate(session, rows)
    rows = session_transcript_read.for_widget(rows)
    return {"messages": [MessageOut.from_orm(m) for m in rows], "has_more_before": has_more}


@contact_router.post("/sessions/{session_id}/attach", response=dict,
                     summary="I am watching this conversation (stream it live)")
@gate("contact", kind="conversation")
def attach(request: HttpRequest, session_id: str) -> dict:
    """The same viewer signal a user's chat sends, so a contact watching their
    own conversation sees the agent's reply as it is written, not when it lands."""
    from apps.canopy_sessions import transcript_ingest as session_transcript_ingest

    return {"streaming": session_transcript_ingest.attach_session(_session_or_404(request, session_id))}


@contact_router.post("/sessions/{session_id}/detach", response=dict,
                     summary="I stopped watching")
@gate("contact", kind="conversation")
def detach(request: HttpRequest, session_id: str) -> dict:
    from apps.canopy_sessions import transcript_ingest as session_transcript_ingest

    return {"streaming": session_transcript_ingest.detach_session(_session_or_404(request, session_id))}


# --- the page this contact is looking at --------------------------------------------
# The same two declarations a signed-in user's page makes, over the contact's OWN
# session only.
#
# These were missing rather than withheld, and the gap was load-bearing: the
# widget skipped both for a contact because "`/api/contact/` is their entire
# surface and neither declaration is on it", so an embedded agent could hold a
# conversation with a visitor and never learn what that visitor was looking at.
# A host could only get page state by having its visitors resolve to canopy
# ACCOUNTS — which needs a verified email on a domain the site may resolve, an
# existing canopy user, and a workspace membership. That made a page-aware panel
# a privilege of staff on their own products, for no reason a boundary asked for.
#
# Nothing here widens the boundary: the prefix is unchanged, the session is
# resolved by the same `_session_or_404`, and page state is strictly less
# sensitive than the message history a contact can already read. The agent reads
# it with the chat's key (canopy_sessions.ChatKey), which does not depend on who
# created the session — a contact's deliberately has no `created_by`.


@contact_router.put("/sessions/{session_id}/page-state", response=PageStateOut,
                    summary="What I am looking at")
@gate("contact", kind="conversation")
def declare_page_state(request: HttpRequest, session_id: str,
                       payload: PageStateIn) -> PageStateOut:
    """Replaces the declaration wholesale, exactly as the user route does.

    A state over the server's cap is refused with `too_large`: send the
    selection (ids, filters) and the tool that resolves it, not the rows.
    """
    from apps.canopy_sessions import page_state

    session = _session_or_404(request, session_id)
    note_request_grant(session, request)
    try:
        stored = page_state.set_page_state(session, payload.state)
    except page_state.PageStateError as exc:
        # 422 as on the user route: well-formed request, unacceptable CONTENT.
        raise HttpError(422, f"{exc.code}: {exc.message}")
    return PageStateOut(state=stored, version=int(stored.get("version") or 0))


@contact_router.put("/sessions/{session_id}/page-actions", response=list[PageActionSpec],
                    summary="What my page can do")
@gate("contact", kind="conversation")
def declare_page_actions(request: HttpRequest, session_id: str,
                         payload: PageActionsDeclareIn) -> list[PageActionSpec]:
    """Replaces the declaration wholesale — merging would leave the agent able
    to call into a page the visitor has left."""
    from apps.canopy_sessions import page_actions

    session = _session_or_404(request, session_id)
    note_request_grant(session, request)
    page_actions.set_declared_actions(session, [a.dict() for a in payload.actions])
    return [PageActionSpec(**a) for a in page_actions.declared_actions(session)]


@contact_router.post("/sessions/{session_id}/page-actions/{action_id}/result",
                     response=PageActionOut,
                     summary="My page reporting an action's outcome")
@gate("contact", kind="conversation")
def resolve_page_action(request: HttpRequest, session_id: str, action_id: str,
                        payload: PageActionResultIn) -> PageActionOut:
    """Posted by the page after it runs the callback.

    Scoped to the contact's own session and then to that session's actions, so
    one page cannot resolve another's — the same two gates as the user route,
    with contact ownership standing where membership stands there.
    """
    import uuid as _uuid

    from apps.canopy_sessions import page_actions

    session = _session_or_404(request, session_id)
    try:
        pk = _uuid.UUID(str(action_id))
    except ValueError:
        raise HttpError(404, "no such page action on this session")
    action = session.page_actions.filter(pk=pk).first()
    if action is None:
        raise HttpError(404, "no such page action on this session")
    action = page_actions.resolve(action, result=payload.result, error=payload.error)
    return PageActionOut(id=str(action.id), name=action.name, status=action.status,
                         result=action.result, error=action.error)


# --- a host's work FOR a contact (ace-web's runs) ------------------------------------
# The same four things a host does for a USER while executing their command —
# stop, read a turn, read its transcript, ask whether any runner can take it —
# over the contact's OWN conversations only.

def _turn_or_404(request: HttpRequest, turn_id: str):
    import uuid as _uuid

    from apps.canopy_sessions.access import contact_session_q
    from apps.canopy_sessions.models import Session
    from apps.harness.models import Turn

    try:
        pk = _uuid.UUID(str(turn_id))
    except ValueError:
        raise HttpError(404, "turn not found") from None
    mine = _bound(request, Session.objects.filter(contact_session_q(request.contact))).values("pk")
    turn = (Turn.objects.select_related("chat_session", "initiator_user", "initiator_contact",
                                        "claimed_by")
            .filter(pk=pk, chat_session__in=mine).first())
    if turn is None:
        raise HttpError(404, "turn not found")
    return turn


@contact_router.post("/sessions/{session_id}/stop", response=dict,
                     summary="Cancel every unfinished turn in my conversation")
@gate("contact", kind="conversation")
def stop(request: HttpRequest, session_id: str) -> dict:
    from apps.canopy_sessions import control as session_control

    # The ONE stop, as REST and the chat socket use: turns, else the session.
    return {"cancelled": bool(session_control.stop_session(_session_or_404(request, session_id)))}


@contact_router.get("/turns/unclaimable", response=list[dict],
                    summary="My queued turns no online runner can take")
@gate("contact")
def my_unclaimable(request: HttpRequest) -> list[dict]:
    from django.db.models import Q

    from apps.canopy_sessions.access import contact_session_q
    from apps.canopy_sessions.models import Session
    from apps.harness import claim_reach

    mine = _bound(request, Session.objects.filter(contact_session_q(request.contact))).values("pk")
    return claim_reach.unclaimable_queued_turns(
        ws_slugs={request.contact.workspace_id}, turn_q=Q(chat_session__in=mine))


class ContactTurnOut(TurnOut):
    # The turn's answer once it is `done`: the prose a host shows its person, without what
    # the agent said before a later tool call (`reply_relay.final_reply`, the same text a
    # `final` reply webhook carries). Null while the turn runs, when it did not end `done`,
    # and in a sensitive conversation, whose words are never handed out as plaintext.
    reply: str | None = None


@contact_router.get("/turns/{turn_id}", response=ContactTurnOut, summary="One turn of my conversation")
@gate("contact")
def my_turn(request: HttpRequest, turn_id: str):
    turn = _turn_or_404(request, turn_id)
    turn.reply = None
    if turn.status == Turn.DONE and not sensitivity.is_sensitive(turn):
        turn.reply = final_reply(TurnEvent.objects.filter(turn=turn).order_by("seq"))
    return turn


@contact_router.get("/turns/{turn_id}/transcript", summary="That turn's raw transcript")
@gate("contact")
def my_turn_transcript(request: HttpRequest, turn_id: str):
    from django.http import StreamingHttpResponse

    from apps.harness import ledger

    return StreamingHttpResponse(streaming.chunks(request, ledger.iter_transcript(_turn_or_404(request, turn_id))),
                                 content_type="application/x-ndjson")


# --- MCP Apps: the View a contact is looking at -------------
#
# The same five routes a canopy user's chat has (`canopy_sessions/app_views_api.py`),
# for a contact in their OWN session. `/api/contact/` is excluded from MCP whole.


from apps.canopy_sessions.app_views_api import (  # noqa: E402
    AppCallIn,
    AppContextIn,
    AppMessageIn,
    AppReadIn,
)


def _app_viewer(request):
    from apps.mcp_apps_host import mcp_apps_views

    return mcp_apps_views.Viewer(contact=request.contact,
                                 chat_surface=sensitivity.request_is_chat_surface(request),
                                 person=acting_person.is_person(request),
                                 page_grant_id=getattr(request, "host_grant_id", None))


def _app_run(fn, *args):
    from apps.mcp_apps_host import mcp_apps_views

    try:
        return fn(*args)
    except mcp_apps_views.ViewRefusal as exc:
        raise HttpError(exc.status, f"{exc.code}: {exc.message}") from None


@contact_router.get("/sessions/{session_id}/apps/{tool_call_id}/resource", response=dict,
                    summary="Load an app view, as you")
@gate("contact")
def contact_app_view_resource(request: HttpRequest, session_id: str, tool_call_id: str):
    from apps.mcp_apps_host import mcp_apps_views

    return _app_run(mcp_apps_views.resource, _session_or_404(request, session_id),
                    _app_viewer(request), tool_call_id)


@contact_router.post("/sessions/{session_id}/apps/{tool_call_id}/call", response=dict,
                     summary="An app view's tools/call, as you")
@gate("contact", kind="conversation")  # own session + own host grant
def contact_app_view_call(request: HttpRequest, session_id: str, tool_call_id: str,
                          payload: AppCallIn):
    from apps.mcp_apps_host import mcp_apps_views

    return _app_run(mcp_apps_views.call, _session_or_404(request, session_id),
                    _app_viewer(request), tool_call_id, payload.name, payload.arguments or {})


@contact_router.post("/sessions/{session_id}/apps/{tool_call_id}/read", response=dict,
                     summary="An app view's resources/read, as you")
@gate("contact", kind="conversation")
def contact_app_view_read(request: HttpRequest, session_id: str, tool_call_id: str,
                          payload: AppReadIn):
    from apps.mcp_apps_host import mcp_apps_views

    return _app_run(mcp_apps_views.read, _session_or_404(request, session_id),
                    _app_viewer(request), tool_call_id, payload.uri)


@contact_router.post("/sessions/{session_id}/apps/{tool_call_id}/subscribe", response=dict,
                     summary="An app view's resources/subscribe, as you")
@gate("contact", kind="conversation")  # own session + own host grant
def contact_app_view_subscribe(request: HttpRequest, session_id: str, tool_call_id: str,
                               payload: AppReadIn):
    from apps.mcp_apps_host import mcp_apps_views  # noqa: PLC0415 — as every View route here

    return _app_run(mcp_apps_views.subscribe, _session_or_404(request, session_id),
                    _app_viewer(request), tool_call_id, payload.uri)


@contact_router.post("/sessions/{session_id}/apps/{tool_call_id}/unsubscribe", response=dict,
                     summary="An app view's resources/unsubscribe, as you")
@gate("contact", kind="conversation")
def contact_app_view_unsubscribe(request: HttpRequest, session_id: str, tool_call_id: str,
                                 payload: AppReadIn):
    from apps.mcp_apps_host import mcp_apps_views  # noqa: PLC0415 — as every View route here

    return _app_run(mcp_apps_views.unsubscribe, _session_or_404(request, session_id),
                    _app_viewer(request), tool_call_id, payload.uri)


@contact_router.put("/sessions/{session_id}/apps/{tool_call_id}/context", response=dict,
                    summary="An app view's ui/update-model-context")
@gate("contact", kind="conversation")
def contact_app_view_context(request: HttpRequest, session_id: str, tool_call_id: str,
                             payload: AppContextIn):
    from apps.mcp_apps_host import mcp_apps_views

    _app_run(mcp_apps_views.update_context, _session_or_404(request, session_id),
             _app_viewer(request), tool_call_id, payload.dict(exclude_none=True))
    return {}


@contact_router.post("/sessions/{session_id}/apps/{tool_call_id}/message", response=dict,
                     summary="An app view's ui/message: a message from you, which starts a turn")
@gate("contact", kind="conversation")
def contact_app_view_message(request: HttpRequest, session_id: str, tool_call_id: str,
                             payload: AppMessageIn):
    from apps.canopy_sessions import send_paths
    from apps.mcp_apps_host import mcp_apps_views

    session = _session_or_404(request, session_id)
    text = payload.text
    ref = _app_run(mcp_apps_views.check_message, session, _app_viewer(request), tool_call_id, text)
    _spend_send(request)
    note_request_grant(session, request)
    message, turn = send_paths.send_from(
        "contact_app_view", session=session, text=text, user=request.user,
        client_id=payload.client_id,
        runner_requirements=getattr(request, "runner_requirements", ()),
        chat_surface=True,
        initiator=who.for_request(request, via=f"app_view:{ref['site']}"),
    )
    return {"turn_id": str(turn.id) if turn else None, "message_id": str(message.id),
            "note": send_paths.not_run_note(turn)}


# HCP for contacts who opt in from a trusted site — its own module, mounted here so
# it shares this router's auth and the `/api/contact/` boundary.
from .contact_hcp_api import contact_hcp_router  # noqa: E402

contact_router.add_router("/hcp", contact_hcp_router)

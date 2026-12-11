"""A host site checking an agent's pool slot out for one of its people, signed with its own key.

`POST /api/sites/capability-leases`. When a person checks a Connect test worker out in
connect-web (connect-labs), the same account may be signed in on a device under a
canopy lease, and the two break each other. So the site takes the SAME lease: one lock
per slot, whoever holds it (docs/architecture/capabilities.md § 6, "Sites").

The request is a compact JWS signed by the site's own key (the one canopy verifies its
visitor assertions with; nothing new is shared), sent as the body (`application/jwt`):
`typ` `canopy-capability-lease+jwt`, `iss` = its host-site name, `aud` = this URL, at
most 60 s, a single-use `jti`, optional `canopy_workspace`, and

- `op`: `list` | `acquire` | `heartbeat` | `release`;
- `agent`, `capability`: the pool;
- `acquire`: `slot` (required — a site checks out a named thing), `holder` (who, in
  words, ≤120), `person` (the person's email: a reservation's `holders` are checked
  against it), `reservation` (act for it);
- `heartbeat` / `release`: `lease_id` (only a lease this site took).

The scope is the pool and nothing else: the site must be allowed to offer the agent
(`tokens.AppCredentialAgent`) AND named in the capability's `sites` (set by the agent's
own login or a workspace admin, `PUT …/capabilities/{name}/sites`). A site's lease has no
`requested_by`, so it never carries slot data: the site holds its own copy of what it
needs. An acquire on a held slot is refused at once (409, naming the holder), never
queued — a person at a page is waiting for an answer.
"""
from __future__ import annotations

import jwt
from canopy_sdk import contract
from canopy_sdk.contract import ContractError, normalize_url
from canopy_sdk.keys import too_weak_for
from django.conf import settings
from django.core.cache import cache
from django.http import HttpRequest, JsonResponse
from ninja import Router

from apps.agents.models import Agent
from apps.api.route_gates import gate
from apps.embedding import assertions
from apps.host_grants import client_identity, site_agents
from apps.tokens.models import AppCredentialAgent

from . import reservations, services, slot_data
from .models import AgentCapability, CapabilityLease

PATH = "/api/sites/capability-leases"
TYP = "canopy-capability-lease+jwt"
MAX_LIFETIME = 60
REQUIRED = ("iss", "aud", "iat", "exp", "jti", "op", "agent", "capability")
OPS = ("list", "acquire", "heartbeat", "release")


class SiteLeaseRefused(Exception):  # noqa: N818 — named as site_agents.SiteAgentsRefused
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def audiences() -> list[str]:
    bases = [client_identity.public_base(), (getattr(settings, "CANOPY_PUBLIC_BASE_URL", "") or "").rstrip("/")]
    return list(dict.fromkeys(normalize_url(b) + PATH for b in bases if b))


def verify(token: str):
    """`(app, claims)` for a request signed by a registered site's own key."""
    try:
        app = site_agents.site_for_request(token)
        keys = assertions.keys_for_app(app, token)
    except site_agents.SiteAgentsRefused as exc:
        raise SiteLeaseRefused(exc.status, exc.code, exc.message) from exc
    except assertions.AssertionError_ as exc:
        raise SiteLeaseRefused(401, exc.code, exc.message) from exc
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError as exc:
        raise SiteLeaseRefused(400, "malformed", "the body is not a compact JWS") from exc
    if header.get("typ") != TYP:
        raise SiteLeaseRefused(401, "bad_typ", f"this request must have typ {TYP}")
    accepted = assertions.allowed_algorithms()
    if header.get("alg") not in accepted:
        raise SiteLeaseRefused(400, "bad_alg", "unsupported signing algorithm")
    claims, last = None, None
    for key in keys:
        if too_weak_for(key, header.get("alg")):
            continue
        try:
            claims = jwt.decode(token, key, algorithms=accepted, audience=audiences(),
                                leeway=contract.LEEWAY_SECONDS,
                                options={"require": list(REQUIRED), "verify_aud": True, "verify_exp": True})
            break
        except jwt.InvalidAudienceError as exc:
            raise SiteLeaseRefused(401, "wrong_audience", "the request is addressed to a different canopy") from exc
        except jwt.ExpiredSignatureError as exc:
            raise SiteLeaseRefused(401, "expired", "the request has expired") from exc
        except jwt.MissingRequiredClaimError as exc:
            raise SiteLeaseRefused(400, "incomplete", f"the request is missing {exc.claim!r}") from exc
        except Exception as exc:  # noqa: BLE001 — try the next key
            last = exc
    if claims is None:
        raise SiteLeaseRefused(401, "bad_signature", f"no key registered for this site verifies the request ({last})")
    try:
        contract.check_lifetime(claims, MAX_LIFETIME, leeway=contract.LEEWAY_SECONDS, what="a lease request")
        jti = contract.check_jti(claims)
    except ContractError as exc:
        raise SiteLeaseRefused(401, exc.code, exc.message) from exc
    if claims.get("iss") != app.name:
        raise SiteLeaseRefused(401, "unknown_issuer", f"no host site named {claims.get('iss')!r}")
    ttl = max(1, int(claims["exp"]) - int(claims["iat"]) + contract.LEEWAY_SECONDS)
    # Fails CLOSED: a cache that cannot record the jti reads as a replay.
    if not cache.add(f"site-leases:jti:{app.pk}:{jti}", 1, timeout=ttl):
        raise SiteLeaseRefused(401, "replayed", "this request has already been used")
    return app, claims


def _str(claims: dict, key: str, limit: int) -> str:
    value = claims.get(key)
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > limit or any(ord(c) < 32 for c in value):
        raise SiteLeaseRefused(400, "malformed", f"{key} must be a string of at most {limit} characters")
    return value.strip()


def _pool(app, claims: dict) -> AgentCapability:
    """The pool the request names, if this site may hold its slots; one refusal for
    every way it may not, so a prober learns nothing about which agents exist."""
    slug, name = _str(claims, "agent", 100), _str(claims, "capability", 40)
    agent = Agent.objects.filter(slug=slug).select_related("workspace").first()
    cap = services.active_capability(agent, name) if agent is not None else None
    allowed = (cap is not None and services.is_pool(cap) and app.name in (cap.sites or [])
               and AppCredentialAgent.objects.filter(app=app, agent=agent).exists())
    if not allowed:
        raise SiteLeaseRefused(403, "not_allowed",
                               f"{app.name} may not hold {slug}/{name}'s slots: the agent must let it "
                               f"(PUT /api/agents/{slug}/capabilities/{name}/sites) and the site must "
                               "be allowed to offer the agent")
    return cap


def lease_view(lease: CapabilityLease) -> dict:
    return {
        "lease_id": str(lease.pk), "slot": lease.slot or None, "status": lease.status,
        "ready": lease.status == CapabilityLease.READY, "holder": lease.holder, "held_by": reservations.holder_of(lease),
        "reservation": lease.reservation or None, "site": lease.site or None,
        "expires_at": lease.expires_at.isoformat() if lease.expires_at else None,
        "idle_release_s": lease.idle_release_s, "reason": lease.reason,
    }


def _listing(app, cap: AgentCapability) -> dict:
    rows = {r["slot"]: r for r in slot_data.listing(cap)}
    held = slot_data.held_by(cap)
    slots = []
    for slot, row in rows.items():
        lease = held.get(slot)
        slots.append({
            "slot": slot, "name": row["public"].get("name", ""), "phone": row["public"].get("phone", ""),
            "reservation": row["reservation"],
            "lease": lease_view(lease) if lease is not None else None,
            "mine": lease is not None and lease.site == app.name,
        })
    return {"agent": cap.agent.slug, "capability": cap.name, "slots": slots,
            "reservations": [reservations.state(r) for r in reservations.live(cap)]}


def _own_lease(app, cap: AgentCapability, claims: dict) -> CapabilityLease:
    lease_id = _str(claims, "lease_id", 64)
    lease = (CapabilityLease.objects.filter(capability=cap, site=app.name, pk=lease_id)
             .select_related("agent", "capability", "requested_by").first()
             if services._is_uuid(lease_id) else None)
    if lease is None:
        raise SiteLeaseRefused(404, "not_found", f"{app.name} holds no lease {lease_id!r} on {cap.name}")
    return lease


def handle(app, claims: dict) -> dict:
    op = claims.get("op")
    if op not in OPS:
        raise SiteLeaseRefused(400, "malformed", f"op must be one of {', '.join(OPS)}")
    cap = _pool(app, claims)
    if op == "list":
        return _listing(app, cap)
    if op == "acquire":
        slot, holder = _str(claims, "slot", 40), _str(claims, "holder", 120)
        if not slot or not holder:
            raise SiteLeaseRefused(400, "malformed", "an acquire names the slot and the holder")
        try:
            lease = services.acquire(cap.agent, cap.name, params={"slot": slot}, by=None, holder=holder,
                                     reservation=_str(claims, "reservation", 60) or None, site=app.name,
                                     person=_str(claims, "person", 254), refuse_if_held=True)
        except services.CapabilityError as e:
            raise SiteLeaseRefused(e.status, "refused", e.detail) from e
        if lease.status != CapabilityLease.READY:  # a race lost between the check and the hand-out
            services.release(lease, reason="the slot was taken a moment before")
            raise SiteLeaseRefused(409, "refused", f"{slot} was just taken; try again")
        return {"lease": lease_view(lease)}
    lease = _own_lease(app, cap, claims)
    if op == "heartbeat":
        return {"lease": lease_view(services.heartbeat(lease))}
    reason = _str(claims, "reason", 200) or f"released by {app.name}"
    return {"lease": lease_view(services.release(lease, reason=reason))}


# ---- the route ----------------------------------------------------------------------

router = Router(tags=["capabilities"])

_JWT_BODY = {"requestBody": {"required": True, "content": {
    "application/jwt": {"schema": {"type": "string", "description": "a compact JWS signed by the site's key"}}}}}


def _token(request: HttpRequest) -> str:
    if (request.content_type or "").lower() != "application/jwt":
        raise SiteLeaseRefused(415, "unsupported_media_type",
                               "send the signed request as the body, Content-Type: application/jwt")
    try:
        token = request.body.decode("ascii").strip()
    except UnicodeDecodeError:
        raise SiteLeaseRefused(400, "malformed", "the body is not a compact JWS") from None
    if not token:
        raise SiteLeaseRefused(400, "malformed", "the body is empty")
    return token


@router.post("", auth=None, openapi_extra=_JWT_BODY,
             summary="A host site checks an agent's pool slot out for one of its people, signed")
@gate("host", kind="action")  # auth=None; a request signed by the site's own registered key IS the credential
def site_capability_lease(request: HttpRequest):
    """One lock per slot, whoever holds it: a site (connect-labs) takes the same lease
    a device session does when one of its people checks the slot out there.

    The body is a compact JWS signed by the site's own key (`Content-Type:
    application/jwt`): `typ` `canopy-capability-lease+jwt`, `iss` = its host-site name,
    `aud` = this URL, at most 60 s, single-use `jti`, optional `canopy_workspace`, and
    `op` (`list` | `acquire` | `heartbeat` | `release`), `agent`, `capability`;
    `acquire` adds `slot`, `holder`, and optionally `person` (email) and `reservation`;
    `heartbeat`/`release` add `lease_id`. The site must be allowed to offer the agent
    and named in the capability's `sites`. An acquire on a held or reserved slot is
    409 naming the holder or reservation; it is never queued. A site's lease never
    carries slot data. Errors: `{"code", "detail"}` with the HTTP status."""
    try:
        app, claims = verify(_token(request))
        return JsonResponse(handle(app, claims))
    except SiteLeaseRefused as e:
        return JsonResponse({"code": e.code, "detail": e.message}, status=e.status)

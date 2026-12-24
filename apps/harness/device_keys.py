"""Runner device keys and the DPoP device proof (Canopy Vault).

A runner registers the PUBLIC half of an EC P-256 key it holds (ideally in the
Secure Enclave or a TPM). Once a person approves it, a request to
`/credentials/resolve` can carry an RFC 9449 DPoP proof signed by that key, and
for a zero-knowledge agent (every agent that holds a value) it must.

The proof (the contract both halves build against):

* a compact JWS in the `DPoP` header, `typ: dpop+jwt`, `alg: ES256`, the public
  `jwk` in its header;
* claims `htm` (the method), `htu` (scheme + host + path, no query), `iat` within
  ±120 s, and a `jti` used once.

Verification reuses canopy_sdk's JOSE building blocks (the same ones the host
grant contract uses), with this contract's algorithm list (ES256 only) and its
wider ±120 s window. The `jti` is consumed in the cache, so a replayed proof is
refused inside the window it would otherwise be fresh for.
"""
from __future__ import annotations

import functools
import time
from urllib.parse import urlsplit

from canopy_sdk.contract import jwk_thumbprint
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

from apps.events import audit

from .models import Runner, RunnerDeviceKey

ALG = "ES256"
IAT_WINDOW_SECONDS = 120
#: How long a seen jti is remembered: the whole window it could be fresh in,
#: both sides of now, plus slack.
JTI_TTL_SECONDS = 2 * IAT_WINDOW_SECONDS + 30
PROOF_HEADER = "HTTP_DPOP"


class ProofError(ValueError):
    """The proof is missing, malformed, stale, replayed, or for another request.

    `jkt`: the key that signed it, when the signature held and something else refused
    it (a stale proof), so the refusal can say whose it was. `late`: it was signed too long
    before it arrived, which is what a machine that slept mid-request sends."""

    def __init__(self, message: str, *, jkt: str = "", late: bool = False):
        super().__init__(message)
        self.jkt, self.late = jkt, late


class KeyError_(ValueError):
    """A public JWK that is not an EC P-256 public key."""


def normalize_public_jwk(jwk) -> dict:
    """The JWK reduced to its RFC 7638 required members, after checking it is a
    valid P-256 PUBLIC key (on the curve, no private members)."""
    from canopy_sdk.contract import ContractError
    from canopy_sdk.keys import public_key_for

    if not isinstance(jwk, dict):
        raise KeyError_("public_jwk must be a JWK object")
    if jwk.get("kty") != "EC" or jwk.get("crv") != "P-256":
        raise KeyError_("public_jwk must be an EC P-256 key")
    try:
        public_key_for(jwk, ALG, algorithms=(ALG,))
    except ContractError as exc:
        raise KeyError_(f"public_jwk is not a usable P-256 public key: {exc}") from exc
    return {k: jwk[k] for k in ("crv", "kty", "x", "y")}


#: The JWK members an RFC 7638 thumbprint can depend on (EC, OKP and RSA keys).
_THUMB_MEMBERS = ("kty", "crv", "x", "y", "e", "n")


def thumbprint(jwk: dict) -> str:
    """The key's RFC 7638 thumbprint. Computed once per key: a keeper's poll asks it of
    every eligible machine for every agent (canonical JSON and a SHA-256 each time,
    thousands of times a poll), and it depends only on the key's own members."""
    if isinstance(jwk, dict):
        members = tuple(jwk.get(m) for m in _THUMB_MEMBERS)
        if all(v is None or isinstance(v, str) for v in members):
            return _thumbprint_of(members)
    return jwk_thumbprint(jwk)


@functools.lru_cache(maxsize=2048)
def _thumbprint_of(members: tuple) -> str:
    """`jwk_thumbprint` of the key with these members (a bad key raises, and is not kept)."""
    return jwk_thumbprint({m: v for m, v in zip(_THUMB_MEMBERS, members, strict=True) if v is not None})


def strip_to_flat(path: str) -> str:
    """The path as the flat API route sees it: no legacy `/canopy` prefix, no
    `/w/<workspace>` tenant segment (WorkspaceResolveMiddleware strips it on the
    way in, so `request.path` never has it), no trailing slash."""
    prefix = (getattr(settings, "CANOPY_STRIP_PREFIX", "") or "/canopy").rstrip("/")
    if prefix and (path == prefix or path.startswith(prefix + "/")):
        path = path[len(prefix):]
    if path.startswith("/api/w/"):
        rest = path[len("/api/w/"):]
        _, _, tail = rest.partition("/")
        path = "/api/" + tail
    return path.rstrip("/")


def htu_matches(htu: str, request) -> bool:
    """Does the proof's `htu` name THIS endpoint on a host that serves canopy?

    Behind the load balancer the request's own URL is not what the client
    signed: the old address arrives with a `/canopy` prefix that is stripped
    before Django, and a tenant URL's `/w/<ws>` is rewritten to the flat route.
    So the check is the parts that bind the proof — an https (or, locally, http)
    URL, a host this deployment answers to, and the same flat path."""
    parts = urlsplit(htu or "")
    if parts.query or parts.fragment or parts.scheme not in ("https", "http"):
        return False
    host = (parts.hostname or "").lower()
    allowed = {h.lower() for h in getattr(settings, "ALLOWED_HOSTS", []) if h and h != "*"}
    allowed.add(request.get_host().split(":")[0].lower())
    base = urlsplit(getattr(settings, "CANOPY_PUBLIC_BASE_URL", "") or "").hostname
    if base:
        allowed.add(base.lower())
    if host not in allowed:
        return False
    return strip_to_flat(parts.path) == strip_to_flat(request.path)


def verify_proof(request, *, now: float | None = None, proof: str | None = None,
                 method: str | None = None, htu_ok=None) -> str:
    """Verify the request's DPoP proof and consume its jti. Returns the `jkt`.

    By default the proof is the request's `DPoP` header, for that request's own method
    and URL. A proof made for ANOTHER endpoint (a host site checking a runner's request
    to the site, `runner_attestations`) passes `proof`, its `method` and `htu_ok`, a
    predicate on the proof's `htu`; nothing else about the check loosens.

    Raises ProofError with a reason; never returns a jkt for a proof that did
    not verify."""
    from canopy_sdk import jose
    from canopy_sdk.contract import ContractError, check_jti
    from canopy_sdk.keys import public_key_for

    proof = request.META.get(PROOF_HEADER, "") if proof is None else proof
    if not proof:
        raise ProofError("no DPoP proof")
    try:
        header = jose.unverified_header(proof, algorithms=(ALG,))
        if header.get("typ") != "dpop+jwt":
            raise ProofError("a DPoP proof must have typ dpop+jwt")
        jwk = header.get("jwk")
        key = public_key_for(jwk, ALG, algorithms=(ALG,))
        claims = jose.decode(proof, key, algorithms=[ALG], required=("iat", "jti", "htm", "htu"),
                             leeway=IAT_WINDOW_SECONDS)
        jti = check_jti(claims)
    except ContractError as exc:
        raise ProofError(str(exc)) from exc
    if str(claims.get("htm", "")).upper() != (method or request.method).upper():
        raise ProofError("the proof is for a different HTTP method")
    htu = str(claims.get("htu", ""))
    if not (htu_ok(htu) if htu_ok else htu_matches(htu, request)):
        raise ProofError("the proof is for a different URL")
    iat = claims.get("iat")
    current = time.time() if now is None else now
    if not isinstance(iat, (int, float)) or isinstance(iat, bool):
        raise ProofError("the proof is not fresh")
    age = int(current - iat)
    if abs(current - iat) > IAT_WINDOW_SECONDS:
        when = f"signed {age}s before it arrived" if age > 0 else f"dated {-age}s in the future"
        raise ProofError(f"the proof is not fresh: {when} (limit {IAT_WINDOW_SECONDS}s)",
                         jkt=thumbprint(jwk), late=age > 0)
    jkt = thumbprint(jwk)
    # add() is atomic: False means the jti was already seen — a replay.
    if not cache.add(f"dpop-jti:{jkt}:{jti}", 1, timeout=JTI_TTL_SECONDS):
        raise ProofError("the proof's jti has already been used")
    return jkt


def runner_serves_agent(runner, agent, facts=None) -> bool:
    """May this box read `agent`'s secrets? Four ways, and only four:

    - it RUNS the agent — `routing.runner_routes_agent`, the claim's own static
      gates (enabled routing, enrollment, the hold check), so a box the vault
      accepts is a box that could claim the agent's turns, and the reverse;
    - it HOLDS a live turn of the agent right now — a pinned dispatch or a chat
      bound to it claims there without routing, and that turn needs the secrets;
    - it is the agent's OWNER'S OWN laptop (not a cloud box), for working on the
      agent by hand;
    - it is a PRIVATE runner whose owner holds an active license for the agent
      (`private_runner_licensed`).

    A `computer` runner (a person's computer with no runner app) is asked only the
    last two, as its owner: they administer the agent, or hold its license.

    A cloud box the owner also owns is not a reason on its own: it reads only what
    it runs.

    `facts` (`routing.ServingFacts`) answers from one read of many runners and
    agents; without it, the facts of this one pair are read."""
    if facts is not None:
        if (runner.kind == Runner.COMPUTER and runner.owner_id
                and runner.status != Runner.RETIRED and not facts.owner_may_reach(runner.owner_id, agent)):
            return False  # someone else's agent on a person's own computer: the commonest pair
        # Asked of the same pair by several checks in one request (each vault a keeper
        # holds asks every agent it serves): answered once per `facts`.
        return facts.once(("serves", runner.pk, agent.pk), lambda: _runner_serves_agent(runner, agent, facts))
    return _runner_serves_agent(runner, agent, None)


def _runner_serves_agent(runner, agent, facts) -> bool:
    from .routing import ServingFacts, runner_routes_agent

    if runner.status == Runner.RETIRED:
        return False
    if runner.kind == Runner.COMPUTER:
        # A computer used in plain Claude Code runs nothing of the fleet and holds
        # no claimed turn: its key serves exactly what its owner may use there —
        # an agent they administer, or one they hold an active license for.
        if runner.owner is None:
            return False
        if facts is None:
            return agent.is_admin(runner.owner) or private_runner_licensed(runner, agent, None)
        # The answer is the owner's, not the machine's: asked once per (owner, agent)
        # however many of their computers hold a key (a poll asks every key x agent).
        return facts.once(("computer-serves", runner.owner_id, runner.private, agent.pk),
                          lambda: facts.is_admin(runner.owner, agent) or private_runner_licensed(runner, agent, facts))
    facts = facts or ServingFacts([runner], [agent])
    if runner_routes_agent(runner, agent, facts):
        return True
    if facts.holds_live_turn(runner, agent):
        return True
    if (runner.kind != Runner.CLOUD and bool(agent.owner_id)
            and runner.owner_id == agent.owner_id):
        return True
    return private_runner_licensed(runner, agent, facts)


def private_runner_licensed(runner, agent, facts=None) -> bool:
    """A PRIVATE runner whose owner holds an ACTIVE license for `agent`:
    the person uses the agent on their own machine, and its secrets are read there only
    during their own turns (`licenses.credential_principal`). With `facts`, each
    (agent, owner) license is read once however many of the owner's boxes ask."""
    if not runner.private or runner.owner is None:
        return False
    from apps.agents.credentials import licenses

    def read() -> bool:
        return licenses.active(agent, runner.owner) is not None

    if facts is None:
        return read()
    return facts.once(("license", agent.pk, runner.owner_id), read)


def agents_served(runner):
    """The agents this box should PREPARE: the ones it runs
    (`routing.agents_routed_to`). Not the owner's-laptop or live-turn arms of
    `runner_serves_agent`: those read secrets for one session or one turn, and a
    box that staged more would ask for vaults it never uses."""
    from .routing import agents_routed_to

    return agents_routed_to(runner)


def known_key(jkt: str):
    """The ACTIVE device key with this thumbprint, whichever agents it serves —
    so a refusal can tell an approved box that does not run the agent from a
    proof nobody approved."""
    return (RunnerDeviceKey.objects.select_related("runner")
            .filter(jkt=jkt, status=RunnerDeviceKey.ACTIVE).first())


def pending_key(jkt: str):
    """The PENDING device key with this thumbprint: registered, nobody has approved it
    yet. A refusal names it so its owner is told "waiting for you to approve it", not
    "a key nobody approved" (which reads as a stranger's machine)."""
    return (RunnerDeviceKey.objects.select_related("runner", "runner__owner")
            .filter(jkt=jkt, status=RunnerDeviceKey.PENDING).first())


def active_key_for_agent(agent, jkt: str):
    """The ACTIVE device key with this thumbprint, if its runner serves `agent`."""
    key = known_key(jkt)
    if key is None or not runner_serves_agent(key.runner, agent):
        return None
    RunnerDeviceKey.objects.filter(pk=key.pk).update(last_used_at=timezone.now())
    return key


def serving_facts(agents):
    """`routing.ServingFacts` over every runner not retired, for asking
    `keys_for_agent` (or the setup checklist) of many agents with one read of
    the fleet."""
    from apps.agents.credentials.vault_members import read_once_memo  # noqa: PLC0415 — agents imports harness

    from .routing import ServingFacts

    # Inside `read_once` (a keeper's poll builds several of these, one per set of agents)
    # the fleet is read once: its runners, flags, enrollments and machines come primed.
    memo = read_once_memo()
    runners = memo.get("serving-runners") if memo is not None else None
    if runners is None:
        runners = list(Runner.objects.exclude(status=Runner.RETIRED)
                       .select_related("owner").prefetch_related("declared_flags", "enrollments"))
        if memo is not None:
            memo["serving-runners"] = runners
    return ServingFacts(runners, agents)


def keys_for_agent(agent, facts=None):
    """Every device key on a runner that serves this agent (for its Settings).
    Pass `facts` from `serving_facts` when asking for many agents."""
    facts = facts or serving_facts([agent])
    runners = [r for r in facts.runners if runner_serves_agent(r, agent, facts)]
    return (RunnerDeviceKey.objects.filter(runner__in=runners)
            .select_related("runner__fleet", "approved_by").order_by("-created_at"))


def revoke(key: RunnerDeviceKey, *, by) -> RunnerDeviceKey:
    """Revoke (or reject, while pending) a device key: the next proof it signs is
    refused. Idempotent; the change is noted in the settings audit."""
    before = key.status
    if key.status != RunnerDeviceKey.REVOKED:
        key.status = RunnerDeviceKey.REVOKED
        key.revoked_by = by
        key.revoked_at = timezone.now()
        key.save(update_fields=["status", "revoked_by", "revoked_at"])
        from . import machine_logins  # noqa: PLC0415 — only a revocation pays for it

        machine_logins.revoke_for_key(key)
    audit.note_change(scope=f"runner-device-key:{key.runner.name}/{key.jkt[:12]}",
                      before=before, after=key.status)
    return key

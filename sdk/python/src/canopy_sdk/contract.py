"""The host grant contract, defined ONCE.

Everything the two sides of an embedded canopy agent must agree on lives here:
the version, the token types, the claims each JWT must carry, the lifetime caps,
the algorithms, the DPoP proof rules, and the small pure helpers that compute a
value both sides must get byte-for-byte identical (a JWK thumbprint, an ``ath``,
an RFC 8414 metadata URL).

Before this module, canopy-web (the redeemer) and connect-labs (the first host)
each held their own copy — and they already disagreed in small ways: which
claims an ID-JAG must carry, whether a thumbprint of a malformed key raises.
``canopy_sdk.host`` and ``canopy_sdk.consumer`` both import from here, so a
change to the contract is a change to one file, and the round-trip test in
canopy-web's CI runs the two halves against each other.

Nothing here does I/O and nothing here reads settings.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from collections.abc import Iterable, Mapping
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

# --- version -------------------------------------------------------------------

#: The wire contract this package implements. Bumped only for a change a
#: deployed peer would notice; additive, optional fields do not bump it.
CONTRACT_VERSION = "1"

# --- token and grant types -------------------------------------------------------

#: The ``typ`` header of an Identity Assertion JWT Authorization Grant
#: (draft-ietf-oauth-identity-assertion-authz-grant).
ID_JAG_TYP = "oauth-id-jag+jwt"
#: The ``typ`` header of a DPoP proof (RFC 9449 §4.2).
DPOP_TYP = "dpop+jwt"
#: RFC 7523 §2.1 — the grant canopy redeems an ID-JAG with.
JWT_BEARER_GRANT = "urn:ietf:params:oauth:grant-type:jwt-bearer"
#: RFC 7523 §2.2 — ``private_key_jwt`` client authentication.
CLIENT_ASSERTION_TYPE = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"
#: The only ``token_type`` a host may answer with. A bearer token here would be
#: usable by anyone who copied it.
TOKEN_TYPE_DPOP = "DPoP"
TOKEN_ENDPOINT_AUTH_METHOD = "private_key_jwt"

# --- algorithms --------------------------------------------------------------------

#: What a host may sign the VISITOR ASSERTION with. Asymmetric only: with a
#: symmetric algorithm the verification key is the signing key, so publishing a
#: "public" key would publish the ability to sign. RS256 is accepted here (and
#: only here) because early hosts registered RSA keys for the assertion.
ASSERTION_ALGORITHMS: tuple[str, ...] = ("PS256", "EdDSA", "ES256", "RS256")
#: What every OTHER JWT in the contract may use: the ID-JAG, canopy's client
#: assertion, and every DPoP proof. Never RSA PKCS#1 v1.5, never HMAC.
GRANT_ALGORITHMS: tuple[str, ...] = ("PS256", "EdDSA", "ES256")

#: The algorithm new keys sign with: RSASSA-PSS, SHA-256, MGF1-SHA-256, a 32-byte
#: salt (RFC 7518 §3.5 — PyJWT's ``PS256`` is exactly this), over an RSA key of at
#: least ``RSA_MIN_BITS``. The crypto policy rules out Ed25519 and the NIST curves
#: for keys we hold, so a key a party generates today is RSA-4096.
TARGET_ALGORITHMS: tuple[str, ...] = ("PS256",)
#: Still verified so keys already deployed keep working through a rotation window.
#: A verifier turns them off by narrowing its accepted set (``restrict_algorithms``),
#: not by a new release. Hardware-bound DPoP keys (Secure Enclave, TPM) can only
#: sign ES256 and keep it.
LEGACY_ALGORITHMS: tuple[str, ...] = ("EdDSA", "ES256")
#: The smallest RSA modulus a PS256 key may have, signing or verifying.
RSA_MIN_BITS = 4096

#: Key type and curve each grant algorithm needs, so a proof cannot pair
#: ``alg: ES256`` with an Ed25519 key (or the reverse) and slip through a
#: library's key coercion. An RSA key has no curve.
KEY_SHAPES: dict[str, tuple[str, str | None]] = {
    "PS256": ("RSA", None),
    "EdDSA": ("OKP", "Ed25519"),
    "ES256": ("EC", "P-256"),
}


def restrict_algorithms(base: Iterable[str], accepted: Iterable[str] | None) -> tuple[str, ...]:
    """``base`` narrowed to what a verifier's policy ``accepted`` — the switch that
    turns a legacy algorithm off without a release. ``None`` accepts all of
    ``base``. An algorithm outside ``base`` is never added: policy can only take
    away. Raises ``ValueError`` if nothing is left, or ``accepted`` names an
    algorithm the contract does not know (a typo must not read as "accept none")."""
    base = tuple(base)
    if accepted is None:
        return base
    if isinstance(accepted, str):
        accepted = [a.strip() for a in accepted.split(",")]
    wanted = {a for a in accepted if a}
    unknown = wanted - set(ASSERTION_ALGORITHMS) - set(GRANT_ALGORITHMS)
    if unknown:
        raise ValueError(f"unknown JWS algorithm(s): {', '.join(sorted(unknown))}")
    out = tuple(a for a in base if a in wanted)
    if not out:
        raise ValueError(f"no accepted algorithm is left of {list(base)}")
    return out


#: The private members of a JWK. A "public" JWK carrying one is a key leak at
#: best and a confused sender at worst; refused either way.
PRIVATE_JWK_MEMBERS = frozenset({"d", "p", "q", "dp", "dq", "qi", "k"})

# --- lifetimes (seconds) ---------------------------------------------------------------

#: The visitor assertion: used once, at the start of a session.
ASSERTION_MAX_LIFETIME = 120
#: The ID-JAG: redeemed immediately, so this only has to cover the hop.
ID_JAG_MAX_LIFETIME = 300
#: canopy's ``private_key_jwt`` client assertion.
CLIENT_ASSERTION_MAX_LIFETIME = 60
#: A host-issued access token: 30 minutes. A longer ``expires_in`` is clamped by
#: canopy, never trusted — a host bug must not make a visitor's token outlive the
#: visit. A grant is minted only once the person sends from the page (the panel
#: asks for it then, not on load), and a conversation reads only through the grant
#: of the page that last acted in it, so this is how long a page's permission lasts
#: after the person last acted there.
ACCESS_TOKEN_MAX_LIFETIME = 1800
#: Clock skew tolerated on ``exp`` / ``iat`` of the assertion, ID-JAG and client
#: assertion, both directions.
LEEWAY_SECONDS = 30
#: A DPoP proof is fresh by construction (one per request); its ``iat`` must be
#: within this many seconds of the verifier's clock, either side.
DPOP_IAT_WINDOW_SECONDS = 60
#: How long a host may cache canopy's client metadata document and JWKS.
CLIENT_METADATA_MAX_CACHE_SECONDS = 3600

# --- sizes -------------------------------------------------------------------------------

#: A compact JWS in this contract is a handful of claims; anything this large is
#: not one, and is refused before a signature check spends CPU on it.
MAX_JWT_BYTES = 8 * 1024
#: canopy's signed site agents response is the one JWS that is a DOCUMENT, not a
#: handful of claims: one entry per agent allowed on the site, each with its
#: description, URLs, runner flags and problems. Six agents already outgrow
#: ``MAX_JWT_BYTES``, so it has its own cap, equal to the body ``canopy_sdk.fetch``
#: will read at all. Every other token keeps ``MAX_JWT_BYTES``.
MAX_SITE_AGENTS_BYTES = 64 * 1024
#: A ``jti`` is an opaque unique string (usually a UUID). Bounded so a hostile
#: one cannot be arbitrarily large.
MAX_JTI_LENGTH = 256

# --- claims ---------------------------------------------------------------------------------

ASSERTION_REQUIRED_CLAIMS: tuple[str, ...] = ("iss", "sub", "aud", "exp", "iat", "jti")
#: What a host may require of the runner a visitor's conversation runs on. A
#: LIST, so a later requirement is a new flag rather than a new claim.
RUNNER_REQUIREMENTS_CLAIM = "canopy_runner_requirements"
#: Every flag a runner's owner may declare and a host may require. The ONLY list:
#: canopy-web imports it rather than keeping a copy.
RUNNER_FLAGS: frozenset[str] = frozenset({"sensitive_data"})


def parse_runner_requirements(value) -> tuple[str, ...]:
    """The claim's value as a sorted, deduped tuple. ``None`` / ``[]`` -> ``()``.

    Raises ``ValueError`` for anything else: a string, a non-string member, an
    unknown flag. Both halves fail CLOSED on it: a host at boot, canopy at arrival.
    """
    if value is None:
        return ()
    if not isinstance(value, (list, tuple)) or not all(isinstance(v, str) for v in value):
        raise ValueError(f"{RUNNER_REQUIREMENTS_CLAIM} must be a list of strings")
    unknown = set(value) - RUNNER_FLAGS
    if unknown:
        raise ValueError(f"unknown runner requirement(s): {', '.join(sorted(unknown))}")
    return tuple(sorted(set(value)))


#: The agent a host BOUND this arrival to — a page that chose its agent
#: (``panel_context(..., agent=...)``). canopy then holds the token, and any host
#: grant redeemed with it, to that one agent: a conversation with any other agent
#: is refused. Absent = the site's whole allow-list, as before. Must equal the
#: arrival's ``agent_slug`` field and be an agent the site offers.
AGENT_CLAIM = "canopy_agent"
#: Longest agent slug either side accepts in ``AGENT_CLAIM``.
MAX_AGENT_SLUG_LENGTH = 100


def parse_agent_claim(value) -> str:
    """The claim's value, stripped. ``None`` / ``""`` -> ``""`` (unbound).

    Raises ``ValueError`` for a non-string or an over-long slug: canopy refuses
    the arrival rather than serve it unbound, which would widen what the host
    narrowed."""
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > MAX_AGENT_SLUG_LENGTH:
        raise ValueError(f"{AGENT_CLAIM} must be an agent slug")
    return value.strip()


#: The RELAY CHANNEL an arrival is for: the host carries this person's
#: conversation server-to-server over a channel of its own (``personalid``,
#: ``whatsapp``, ``sms``), and the person never opens canopy. canopy records turns
#: sent with the token as ``relay:<site>:<channel>`` rather than ``widget:<site>``,
#: lets them name the ``RELAY_ORIGIN`` source, and always serves the arrival as a
#: CONTACT (never as a canopy account the person may also hold). Absent = a widget.
CHANNEL_CLAIM = "canopy_channel"
#: A channel name: lower-case letters, digits, ``_`` and ``-``; at most 32.
CHANNEL_PATTERN = r"^[a-z0-9_-]{1,32}$"
#: The turn source a relayed message is (``Turn.origin``): a message a host site
#: carried for the person, who is present on the host's channel.
RELAY_ORIGIN = "site_message"


def parse_channel_claim(value) -> str:
    """The claim's value. ``None`` / ``""`` -> ``""`` (no channel: a widget).

    Raises ``ValueError`` for anything not matching ``CHANNEL_PATTERN``: canopy
    refuses the arrival rather than record a channel it cannot name."""
    import re

    if value is None or value == "":
        return ""
    if not isinstance(value, str) or not re.fullmatch(CHANNEL_PATTERN, value):
        raise ValueError(f"{CHANNEL_CLAIM} must match {CHANNEL_PATTERN}")
    return value


#: The canopy WORKSPACE (tenant) a host's signed request or assertion is for —
#: its slug. A Host-site name is unique only within a workspace, so canopy
#: needs the tenant beside it; this names it directly, where ``AGENT_CLAIM``
#: (and the arrival's ``agent_slug``) name it only through an agent, which a
#: tenant can delete or move. When both are sent, canopy selects by this one and
#: refuses (``workspace_mismatch``) if the agent is not in that workspace.
WORKSPACE_CLAIM = "canopy_workspace"
#: Longest workspace slug either side accepts in ``WORKSPACE_CLAIM``.
MAX_WORKSPACE_SLUG_LENGTH = 64


def parse_workspace_claim(value) -> str:
    """The claim's value, stripped. ``None`` / ``""`` -> ``""`` (not named).

    Raises ``ValueError`` for a non-string or an over-long slug."""
    if value is None:
        return ""
    if not isinstance(value, str) or len(value) > MAX_WORKSPACE_SLUG_LENGTH:
        raise ValueError(f"{WORKSPACE_CLAIM} must be a workspace slug")
    return value.strip()


#: What canopy requires before it spends an ID-JAG. ``scope`` is carried too, but
#: the SCOPE is the host's to decide, so it is the host that requires it.
ID_JAG_REQUIRED_CLAIMS: tuple[str, ...] = (
    "iss", "sub", "aud", "exp", "iat", "jti", "client_id", "resource")
HOST_ID_JAG_REQUIRED_CLAIMS: tuple[str, ...] = ID_JAG_REQUIRED_CLAIMS + ("scope",)
CLIENT_ASSERTION_REQUIRED_CLAIMS: tuple[str, ...] = ("iss", "sub", "aud", "exp", "iat", "jti")
DPOP_REQUIRED_CLAIMS: tuple[str, ...] = ("iat", "jti", "htm", "htu")

# --- HTTP ------------------------------------------------------------------------------------

DPOP_HEADER = "DPoP"
DPOP_NONCE_HEADER = "DPoP-Nonce"
#: Informational header naming the acting agent. The host logs it; it is never
#: trusted for authorization.
ACTOR_HEADER = "Canopy-Actor"
#: canopy's signed statement about the call in front of the host: which agent, at
#: which commit, under which declaration, on which runner, in which conversation.
#: Unlike ``Canopy-Actor`` it IS
#: verifiable: ``canopy_sdk.host.verify_execution``.
EXECUTION_HEADER = "Canopy-Execution"
EXECUTION_TYP = "canopy-execution+jwt"
EXECUTION_MAX_LIFETIME = 60
EXECUTION_REQUIRED_CLAIMS: tuple[str, ...] = (
    "iss", "aud", "iat", "exp", "jti", "cnf", "agent", "runner", "requirements", "turn")
#: canopy's signed word that a request is the PERSON's own MCP Apps View reading what
#: the host keeps for them — no agent acting. Sent only on a View's ``resources/read``,
#: never beside ``Canopy-Execution`` (an agent's call), and bound to the person (``sub``,
#: the host's own id for them), the resource (``uri``), the conversation (``session``),
#: the DPoP key and the access token. A host must never infer "the person is looking"
#: from a MISSING statement: ``canopy_sdk.host.verify_view``.
VIEW_HEADER = "Canopy-View"
VIEW_TYP = "canopy-view+jwt"
VIEW_ACTOR = "view"
VIEW_MAX_LIFETIME = 60
VIEW_REQUIRED_CLAIMS: tuple[str, ...] = (
    "iss", "aud", "iat", "exp", "jti", "cnf", "ath", "actor", "sub", "uri", "session")

#: canopy's signed word that a request is an agent's turn with ONE of the host's own
#: contacts — a person the host vouches for and canopy knows only as the host's id for
#: them (``sub``) — and nothing else: no grant, no token. Sent as ``Authorization:
#: CanopySubject <jws>`` beside a DPoP proof (no ``ath``: there is no access token) by
#: canopy's gateway, only for a host-site entry its owner marked ``contact_scoped``. The
#: host authorizes EVERY call against ``sub``: ``canopy_sdk.host.verify_subject``.
SUBJECT_AUTH_SCHEME = "CanopySubject"
SUBJECT_TYP = "canopy-subject+jwt"
SUBJECT_MAX_LIFETIME = 60
SUBJECT_REQUIRED_CLAIMS: tuple[str, ...] = (
    "iss", "aud", "iat", "exp", "jti", "cnf", "sub", "site", "agent", "turn", "session")

#: Where a canopy deployment serves its Client ID Metadata Document (its
#: ``client_id`` IS this URL) and its client-auth JWKS, relative to its base URL.
CLIENT_METADATA_PATH = "/oauth/client.json"
CLIENT_JWKS_PATH = "/oauth/jwks.json"
#: The arrival endpoint a host POSTs the assertion (and optional ID-JAG) to.
ARRIVAL_PATH = "/api/auth/contact-token"
ARRIVAL_ASSERTION_FIELD = "assertion"
ARRIVAL_ID_JAG_FIELD = "id_jag"
ARRIVAL_AGENT_FIELD = "agent_slug"

AS_METADATA_WELL_KNOWN = "oauth-authorization-server"      # RFC 8414
PRM_WELL_KNOWN = "oauth-protected-resource"                # RFC 9728

#: The live probe (a canopy extension, optional for a host). The RFC 8414
#: metadata field naming the host's probe endpoint — present only while the
#: host has a probe identity configured.
PROBE_ENDPOINT_METADATA_FIELD = "canopy_probe_endpoint"
#: The claim a probe ID-JAG carries (``true``), so a host's audit can tell probe
#: traffic from a real visitor's. Never on an ID-JAG issued for a visitor.
PROBE_CLAIM = "canopy_probe"
#: Form fields that would name WHO or WHAT a probe is for. The probe identity is
#: the host's to fix, so a request carrying any of these is refused rather than
#: silently ignored — a caller that thinks it chose is a caller that is wrong.
PROBE_FORBIDDEN_FIELDS = frozenset({
    "sub", "subject", "login_hint", "user", "user_id", "username", "requested_subject",
    "assertion", "id_jag", "tool", "arguments",
})

#: RFC 6749 / RFC 9449 error codes a host's token endpoint answers with.
OAUTH_ERRORS = frozenset({
    "invalid_request", "invalid_client", "invalid_grant", "invalid_scope",
    "invalid_target", "unsupported_grant_type", "invalid_dpop_proof",
    "use_dpop_nonce",
})

#: The fields of canopy's Client ID Metadata Document, exactly.
CLIENT_METADATA_FIELDS: tuple[str, ...] = (
    "client_id", "client_name", "jwks_uri", "token_endpoint_auth_method",
    "grant_types", "dpop_bound_access_tokens")


class ContractError(Exception):
    """A statement that breaks the contract. ``code`` is stable and safe to log;
    the message names the failed check and never contains a credential."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


# --- encoding helpers ---------------------------------------------------------------------------


def b64url(data: bytes) -> str:
    """Unpadded base64url (RFC 7515 §2)."""
    return base64.urlsafe_b64encode(data).decode().rstrip("=")


def ath(access_token: str) -> str:
    """The DPoP ``ath`` claim: base64url(SHA-256(ASCII access token)), RFC 9449 §4.2."""
    return b64url(hashlib.sha256(access_token.encode("ascii")).digest())


def _has_surrogate(value: str) -> bool:
    return any(0xD800 <= ord(c) <= 0xDFFF for c in value)


def _resource_key(uri) -> dict:
    """A resource URI as a statement names it: scheme lower-cased, query pairs decoded,
    sorted and RE-ENCODED (``urlencode``), so a host that rebuilds the URI from its
    template computes the same digest — and ``%26`` (a value holding ``&``) never hashes
    like ``&`` (a second pair). A percent-escape that is not UTF-8 decodes to its own
    escape character (``surrogateescape``) and re-encodes to the same byte, so no two
    queries meet. A URI that itself holds a surrogate code point is not a URI: it is named
    raw, under a key no well-formed URI is named under, and never raises."""
    raw = str(uri or "")
    if _has_surrogate(raw):
        return {"uri!": json.dumps(raw)}  # ASCII-escaped: encodable, and distinct by key
    parts = urlsplit(raw)
    pairs = parse_qsl(parts.query, keep_blank_values=True, errors="surrogateescape")
    query = urlencode(sorted(pairs), errors="surrogateescape")
    return {"uri": urlunsplit((parts.scheme.lower(), parts.netloc, parts.path, query, ""))}


def _legacy_resource_key(uri) -> str:
    """The URI as dimagi-canopy before 0.22 named it: pairs decoded and joined unquoted.
    Accepted by ``rpc_matches`` for one deploy window only (see the CHANGELOG)."""
    parts = urlsplit(str(uri or ""))
    query = "&".join(f"{k}={v}" for k, v in sorted(parse_qsl(parts.query, keep_blank_values=True)))
    return urlunsplit((parts.scheme.lower(), parts.netloc, parts.path, query, ""))


def _digest(method: str, subject: dict) -> str:
    canonical = json.dumps({"method": method, **subject}, sort_keys=True, separators=(",", ":"),
                           ensure_ascii=False, default=str)
    # `surrogatepass`: a lone surrogate in the arguments encodes (to bytes valid UTF-8 never
    # holds, so it meets no other string) instead of raising; every other string's bytes
    # are what they always were.
    return b64url(hashlib.sha256(canonical.encode("utf-8", "surrogatepass")).digest())


def rpc_digest(method: str, params=None) -> str:
    """The ``rpc`` claim: what ONE JSON-RPC request asks, hashed, so a statement rides only
    the request it was made for. base64url(SHA-256(canonical JSON of the method and its
    subject)): for ``tools/call`` the tool ``name`` and ``arguments``; for ``resources/read``
    the ``uri`` (``_resource_key``); for any other method the method alone. ``_meta`` and
    the JSON-RPC ``id`` are not part of it — a host's framework seldom shows them. Never
    raises on a string, however malformed."""
    method = str(method or "")
    p = params if isinstance(params, Mapping) else {}
    if method == "tools/call":
        subject = {"name": str(p.get("name") or ""), "arguments": p.get("arguments") or {}}
    elif method == "resources/read":
        subject = _resource_key(p.get("uri"))
    else:
        subject = {}
    return _digest(method, subject)


def _legacy_rpc_digest(method: str, params=None) -> str | None:
    method = str(method or "")
    if method != "resources/read":
        return None  # every other method's digest is unchanged
    p = params if isinstance(params, Mapping) else {}
    try:
        return _digest(method, {"uri": _legacy_resource_key(p.get("uri"))})
    except (UnicodeError, ValueError):
        return None


def rpc_matches(claimed, method: str, params=None) -> bool:
    """Whether a statement's ``rpc`` claim is the digest of this request.

    Accepts the digest as dimagi-canopy before 0.22 computed a ``resources/read`` too, so
    a host on this version keeps verifying a canopy that has not yet moved, and the other
    way round (the two agree on every URI whose query needs no escaping — Labs' own).
    The old form goes in 0.23."""
    claimed = str(claimed or "")
    if not claimed:
        return False
    if constant_time_equal(claimed, rpc_digest(method, params)):
        return True
    legacy = _legacy_rpc_digest(method, params)
    return legacy is not None and constant_time_equal(claimed, legacy)


def rpc_digest_of_body(body) -> str | None:
    """``rpc_digest`` of a JSON-RPC request body (bytes or str), or None when the body is
    not one request (empty, a batch, a response)."""
    try:
        msg = json.loads(body.decode("utf-8") if isinstance(body, (bytes, bytearray)) else (body or ""))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(msg, Mapping) or not isinstance(msg.get("method"), str):
        return None
    return rpc_digest(msg["method"], msg.get("params"))


def rpc_of_body(body) -> tuple[str, dict] | None:
    """``(method, params)`` of a JSON-RPC request body, or None."""
    try:
        msg = json.loads(body.decode("utf-8") if isinstance(body, (bytes, bytearray)) else (body or ""))
    except (ValueError, UnicodeDecodeError):
        return None
    if not isinstance(msg, Mapping) or not isinstance(msg.get("method"), str):
        return None
    params = msg.get("params")
    return msg["method"], dict(params) if isinstance(params, Mapping) else {}


def token_checksum(raw: str) -> str:
    """What a host STORES for an access token it issued: hex SHA-256. The raw
    token is never stored."""
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def constant_time_equal(a, b) -> bool:
    """Constant-time string equality. Anything that is not a string is unequal,
    so a claim of the wrong JSON type can never match."""
    if not isinstance(a, str) or not isinstance(b, str):
        return False
    return hmac.compare_digest(a.encode(), b.encode())


def jwk_thumbprint(jwk: Mapping) -> str:
    """RFC 7638 SHA-256 thumbprint of a public OKP, EC or RSA JWK.

    It is the ``kid`` canopy (and a host) publish, and the ``jkt`` a host binds a
    DPoP token to (``cnf.jkt``), so it must be the value any other library
    computes: the REQUIRED members only, sorted, no whitespace.
    """
    kty = jwk.get("kty") if isinstance(jwk, Mapping) else None
    if kty == "OKP":
        members = ("crv", "kty", "x")
    elif kty == "EC":
        members = ("crv", "kty", "x", "y")
    elif kty == "RSA":
        members = ("e", "kty", "n")
    else:
        raise ContractError("bad_key", f"unsupported key type {kty!r}")
    if not all(isinstance(jwk.get(m), str) for m in members):
        raise ContractError("bad_key", "the key is missing a required member")
    canonical = json.dumps({m: jwk[m] for m in members}, separators=(",", ":"), sort_keys=True)
    return b64url(hashlib.sha256(canonical.encode()).digest())


def normalize_url(url: str) -> str:
    """Trailing slash trimmed, surrounding space dropped — how issuers and
    resources are compared."""
    return (url or "").strip().rstrip("/")


def normalize_htu(url: str) -> str:
    """RFC 9449 §4.3: scheme and host lower-cased, no query or fragment, no
    trailing slash — how a proof's ``htu`` is compared to the request URL."""
    try:
        parts = urlsplit(url or "")
    except ValueError:
        return ""
    path = parts.path.rstrip("/")
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), path, "", ""))


def metadata_url(issuer: str) -> str:
    """RFC 8414 §3.1: the well-known segment goes between host and path."""
    parts = urlsplit(normalize_url(issuer))
    path = parts.path.rstrip("/")
    return f"{parts.scheme}://{parts.netloc}/.well-known/{AS_METADATA_WELL_KNOWN}{path}"


def protected_resource_metadata_url(resource: str) -> str:
    """RFC 9728 §3.1: the same insertion rule, for the resource's metadata."""
    parts = urlsplit(normalize_url(resource))
    path = parts.path.rstrip("/")
    return f"{parts.scheme}://{parts.netloc}/.well-known/{PRM_WELL_KNOWN}{path}"


def client_id_for(canopy_base_url: str) -> str:
    """canopy's OAuth ``client_id`` for a deployment: the URL of its CIMD."""
    return normalize_url(canopy_base_url) + CLIENT_METADATA_PATH


def client_metadata_document(client_id: str, jwks_uri: str, *, client_name: str = "canopy") -> dict:
    """The Client ID Metadata Document, exactly the contract's shape."""
    return {
        "client_id": client_id,
        "client_name": client_name,
        "jwks_uri": jwks_uri,
        "token_endpoint_auth_method": TOKEN_ENDPOINT_AUTH_METHOD,
        "grant_types": [JWT_BEARER_GRANT],
        "dpop_bound_access_tokens": True,
    }


def scopes_of(value) -> list[str]:
    """A space-separated scope string as a list, order kept, duplicates dropped."""
    out: list[str] = []
    for scope in str(value or "").split():
        if scope not in out:
            out.append(scope)
    return out


# --- claim validators ------------------------------------------------------------------------


def lifetime(claims: Mapping) -> int:
    return int(claims["exp"]) - int(claims["iat"])


def check_lifetime(claims: Mapping, max_lifetime: int, *, leeway: int = 0,
                   code: str = "too_long", what: str = "a token") -> None:
    """``exp - iat`` must not exceed the cap. ``exp`` alone only proves the
    issuer chose an end; a year-long assertion rebuilds a standing secret."""
    span = lifetime(claims)
    if span > max_lifetime + leeway:
        raise ContractError(code, f"{what} may live at most {max_lifetime}s; this one lives {span}s")


def check_jti(claims: Mapping) -> str:
    """A usable ``jti``: a non-empty string of bounded length."""
    jti = claims.get("jti")
    if not isinstance(jti, str) or not jti or len(jti) > MAX_JTI_LENGTH:
        raise ContractError("missing_claim", "the token needs a jti")
    return jti


def check_dpop_iat(iat, *, now: float | None = None) -> int:
    current = time.time() if now is None else now
    if not isinstance(iat, (int, float)) or isinstance(iat, bool) \
            or abs(current - iat) > DPOP_IAT_WINDOW_SECONDS:
        raise ContractError("bad_proof", "the proof is not fresh")
    return int(iat)


def tools_for_scopes(scopes: Iterable[str], scope_tools: Mapping[str, Iterable[str]]) -> frozenset[str]:
    """The union of the tools each scope unlocks. An unknown scope unlocks nothing."""
    allowed: set[str] = set()
    for scope in scopes or ():
        allowed |= set(scope_tools.get(scope, ()))
    return frozenset(allowed)

"""A product reports to canopy which parts of it are used, and reads back what canopy holds.

A PRODUCT is something people use (an app, a site, a service), owned by one canopy workspace
and divided into areas a user would recognise. It sends canopy counts per area per week,
never a person, an id or a message, and proposes its list of areas; its owners in canopy
confirm them. Works for any product, inside canopy's organisation or not::

    from canopy_sdk.products import ProductClient

    # A product that is already a site connected to canopy signs with the key it has:
    client = ProductClient("my-product", canopy_url="https://canopy.dimagi.com",
                           site_name="my-site", signing_key=PEM, workspace="my-workspace")
    # Any other product uses a product key, made in canopy on the product's card:
    client = ProductClient("my-product", canopy_url="https://canopy.dimagi.com", key="cprk_...")

    client.propose_areas({"product": "my-product", "name": "My product",
                          "areas": [{"key": "reports", "name": "Reports"}]})
    client.report_week(monday, {"reports": {"requests": 120, "people": 9, "errors": 1}})  # the week's Monday
    client.areas()
    client.usage(weeks=4)

Both credentials open the same four calls and nothing else. Prefer signing: canopy holds only
the site's public key, so there is no secret to hand over, store or rotate on canopy's side.

The signed request, for a product that is not in Python: ``Authorization: Bearer <JWS>``, a
compact JWS signed with the site's key, ``typ`` ``canopy-product-request+jwt``, and claims
``iss`` (the site's name in canopy), ``product``, ``aud`` (the URL called, without its query),
``iat``, ``exp`` (at most 60 s later), ``jti`` (used once), ``body_sha256`` (hex SHA-256 of the
exact body sent; of nothing for a GET) and optionally ``canopy_workspace``.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import time
from collections.abc import Callable, Iterable, Mapping, Sequence

from . import contract
from .contract import ContractError, constant_time_equal, normalize_url
from .jose import new_jti, sign, unverified_header
from .keys import load_private_key, public_jwk, too_weak_for

#: The product API under canopy's base URL.
API_PATH = "/api/product/v1"
AREA_USAGE, MANIFEST, AREAS = "area-usage", "manifest", "areas"
#: Distinct from every other token a site signs, so none can be replayed as another.
REQUEST_TYP = "canopy-product-request+jwt"
MAX_LIFETIME = 60
REQUIRED_CLAIMS: tuple[str, ...] = ("iss", "aud", "iat", "exp", "jti", "product", "body_sha256")
#: The largest answer the client reads.
MAX_ANSWER_BYTES = 2 * 1024 * 1024


class ProductError(Exception):
    """A request that could not be made, or that canopy refused. ``code`` names why; the
    message never holds a credential. ``status`` is canopy's HTTP status when it answered."""

    def __init__(self, code: str, message: str, *, status: int | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def endpoint_url(canopy_url: str, call: str) -> str:
    """The URL of one call (``AREA_USAGE``, ``MANIFEST``, ``AREAS``): the request's ``aud``."""
    return f"{normalize_url(canopy_url)}{API_PATH}/{call}"


def body_digest(body: bytes) -> str:
    return hashlib.sha256(body or b"").hexdigest()


def request_token(site_name: str, site_key, audience: str, product: str, *, body: bytes = b"",
                  workspace: str = "", now: float | None = None) -> str:
    """The site's signed request for ``product``: 60 seconds, used once, good for this URL and
    this body only."""
    name, slug = str(site_name or "").strip(), str(product or "").strip()
    if not name or not slug:
        raise ProductError("not_configured", "a signed request needs the site's name and the product")
    key = load_private_key(site_key, what="the site signing key")
    issued = int(time.time() if now is None else now)
    claims = {"iss": name, "product": slug, "aud": audience, "iat": issued, "exp": issued + MAX_LIFETIME,
              "jti": new_jti(), "body_sha256": body_digest(body)}
    workspace = contract.parse_workspace_claim(workspace or None)
    if workspace:
        claims[contract.WORKSPACE_CLAIM] = workspace
    return sign(claims, key, headers={"kid": public_jwk(key)["kid"], "typ": REQUEST_TYP})


def verify_request(token: str, keys: Sequence, *, audiences: Iterable[str], body: bytes = b"",
                   spend_jti: Callable[[dict], None] | None = None,
                   algorithms: Sequence[str] = contract.ASSERTION_ALGORITHMS,
                   leeway: int = contract.LEEWAY_SECONDS) -> dict:
    """canopy's check of a product's signed request against its site's ``keys``: OUR algorithm
    list, ``typ``, ``aud`` one of ``audiences``, the life capped at 60 s, ``body_sha256`` the
    digest of the ``body`` received, then the single-use ``jti``. Returns the claims or raises
    ``ProductError``."""
    import jwt

    try:
        header = unverified_header(token, algorithms=algorithms)
    except ContractError as exc:
        raise ProductError(exc.code, exc.message) from exc
    if header.get("typ") != REQUEST_TYP:
        raise ProductError("bad_typ", f"a product's request must have typ {REQUEST_TYP}")
    wanted = [a for a in (normalize_url(x) for x in audiences) if a]
    claims = None
    last: Exception | None = None
    for key in keys:
        if too_weak_for(key, header.get("alg")):
            continue
        try:
            claims = jwt.decode(token, key, algorithms=list(algorithms), audience=wanted, leeway=leeway,
                                options={"require": list(REQUIRED_CLAIMS), "verify_aud": True, "verify_exp": True})
            break
        except jwt.InvalidAudienceError as exc:
            raise ProductError("wrong_audience", "the request is addressed to a different URL") from exc
        except jwt.ExpiredSignatureError as exc:
            raise ProductError("expired", "the request has expired") from exc
        except jwt.MissingRequiredClaimError as exc:
            raise ProductError("incomplete", f"the request is missing {exc.claim!r}") from exc
        except Exception as exc:  # noqa: BLE001 - try the next key
            last = exc
    if claims is None:
        raise ProductError("bad_signature", f"no key registered for this site verifies the request ({last})")
    try:
        contract.check_lifetime(claims, MAX_LIFETIME, leeway=leeway, what="a product request")
        contract.check_jti(claims)
    except ContractError as exc:
        raise ProductError(exc.code, exc.message) from exc
    if not isinstance(claims["product"], str) or not claims["product"]:
        raise ProductError("malformed", "product is the product's slug")
    if not constant_time_equal(str(claims["body_sha256"]), body_digest(body)):
        raise ProductError("wrong_body", "the body is not the one that was signed")
    if spend_jti is not None:
        spend_jti(claims)
    return claims


class ProductClient:
    """One product's line to canopy. Give it ``site_name`` and ``signing_key`` (a connected
    site) or ``key`` (a product key), never both."""

    def __init__(self, product: str, *, canopy_url: str, site_name: str = "", signing_key=None,
                 workspace: str = "", key: str = "", send: Callable[..., tuple] | None = None):
        if not product or not canopy_url:
            raise ProductError("not_configured", "name the product and canopy's URL")
        if bool(key) == bool(signing_key):
            raise ProductError("not_configured", "give either a product key, or a site's name and signing key")
        if signing_key and not site_name:
            raise ProductError("not_configured", "a signing key needs the site's name in canopy")
        self.product = product
        self._canopy_url, self._site, self._signing_key = canopy_url, site_name, signing_key
        self._workspace, self._key = workspace, key
        self._send = send or _send

    @classmethod
    def from_host(cls, config, product: str, **kw) -> ProductClient:
        """From the ``canopy_sdk.host.HostConfig`` the site already has."""
        return cls(product, canopy_url=config.canopy_base_url, site_name=config.app_name,
                   signing_key=config.signing_key, workspace=config.workspace, **kw)

    def report_week(self, week_start: dt.date | str, areas: Mapping[str, Mapping], *,
                    unmapped_requests: int | None = None, source: Sequence[str] = ()) -> dict:
        """One week's counts: ``{area key: {requests, actions, people, sessions, errors,
        error_classes, p95_ms, views, top_share_pct}}``, any of them left out. ``week_start`` is
        a Monday (UTC). Sending a week again replaces it."""
        body = {"product": self.product, "week_start": str(week_start), "source": list(source),
                "areas": [{"key": k, "metrics": dict(m)} for k, m in areas.items()]}
        if unmapped_requests is not None:
            body["unmapped"] = {"requests": unmapped_requests}
        return self._call("POST", AREA_USAGE, body)

    def propose_areas(self, manifest: Mapping | str) -> dict:
        """The product's areas (``{product, name, areas: [{key, name, description, …}]}`` or its
        YAML text). Only proposes: the product's owners confirm each in canopy."""
        return self._call("POST", MANIFEST, {"manifest": manifest})

    def areas(self) -> dict:
        return self._call("GET", AREAS)

    def usage(self, weeks: int = 8) -> dict:
        return self._call("GET", AREA_USAGE, query=f"?weeks={int(weeks)}")

    def _call(self, method: str, call: str, payload=None, *, query: str = "") -> dict:
        from . import fetch

        url = endpoint_url(self._canopy_url, call)
        body = b"" if payload is None else json.dumps(payload, separators=(",", ":")).encode()
        bearer = self._key or request_token(self._site, self._signing_key, url, self.product, body=body,
                                            workspace=self._workspace)
        try:
            status, raw = self._send(method, url + query, body, {"Authorization": f"Bearer {bearer}"})
        except fetch.FetchError as exc:
            raise ProductError("unreachable", str(exc)) from exc
        try:
            answer = json.loads(raw or b"{}")
        except ValueError:
            answer = {}
        if not isinstance(answer, dict):
            answer = {}
        if status >= 400:
            detail = str(answer.get("detail") or f"HTTP {status}")
            code, sep, _ = detail.partition(":")
            raise ProductError(code if sep and code.isidentifier() else "refused", detail, status=status)
        return answer


def _send(method: str, url: str, body: bytes, headers: dict) -> tuple[int, bytes]:
    from . import fetch

    if method == "GET":
        try:
            text = fetch.get_text(url, headers=headers, accept="application/json", max_bytes=MAX_ANSWER_BYTES)
        except fetch.FetchError as exc:
            if getattr(exc, "status", None):
                return exc.status, json.dumps({"detail": getattr(exc, "detail", "") or str(exc)}).encode()
            raise
        return 200, text.encode()
    status, raw, _headers = fetch.post_bytes(url, body, content_type="application/json", headers=headers,
                                             max_bytes=MAX_ANSWER_BYTES)
    return status, raw

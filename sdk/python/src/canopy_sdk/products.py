"""A product reports to canopy which parts of it are used, and reads back what canopy holds.

A PRODUCT is something people use (an app, a site, a service), owned by one canopy workspace
and divided into areas a user would recognise. It sends canopy counts per area per week,
never a person, an id or a message, and its own list of areas. Works for any product,
inside canopy's organisation or not::

    from canopy_sdk.products import ProductClient

    # A product that is already a host site signs with the key it has:
    client = ProductClient("my-product", canopy_url="https://canopy.dimagi.com",
                           site_name="my-site", signing_key=PEM, workspace="my-workspace")
    # Any other product uses a product key, made in canopy on the product's card:
    client = ProductClient("my-product", canopy_url="https://canopy.dimagi.com", key="cprk_...")

    client.send_areas({"product": "my-product", "name": "My product",
                       "areas": [{"key": "reports", "name": "Reports"}]})
    client.report_week(monday, {"reports": {                    # the week's Monday
        "requests": 120, "people": 9, "errors": 1,              # the area's totals
        "by_actor": {"person": {"requests": 80}, "agent": {"requests": 40}}}},
        definitions={"requests": {"version": 1, "means": "Web requests and agent tool calls."}})
    client.areas()
    client.usage(weeks=4)

Both credentials open the same calls and nothing else (``report_errors`` is what ``canopy_sdk.errors``
sends for you; ``send_mail`` works once an admin of the product's workspace turns it on). Prefer signing: canopy holds only
the site's public key, so there is no secret to hand over, store or rotate on canopy's side.

The signed request, for a product that is not in Python: ``Authorization: Bearer <JWS>``, a
compact JWS signed with the site's key, ``typ`` ``canopy-product-request+jwt``, and claims
``iss`` (the site's name in canopy), ``product``, ``aud`` (the URL called, without its query),
``method`` (``GET``, ``POST``), ``query_sha256`` (hex SHA-256 of the query string as sent, without
its ``?``; of nothing when there is none), ``iat``, ``exp`` (at most 60 s later), ``jti`` (used
once), ``body_sha256`` (hex SHA-256 of the exact body sent; of nothing for a GET) and optionally
``canopy_workspace``.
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
AREA_USAGE, MANIFEST, AREAS, ERRORS, MAIL = "area-usage", "manifest", "areas", "errors", "mail"
#: Distinct from every other token a site signs, so none can be replayed as another.
REQUEST_TYP = "canopy-product-request+jwt"
MAX_LIFETIME = 60
REQUIRED_CLAIMS: tuple[str, ...] = ("iss", "aud", "iat", "exp", "jti", "product", "body_sha256")
#: What binds a request to its method and query. Checked whenever a request carries them;
#: ``verify_request(..., require_bound=True)`` refuses one that does not.
BOUND_CLAIMS: tuple[str, ...] = ("method", "query_sha256")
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
    """The URL of one call (``AREA_USAGE``, ``MANIFEST``, ``AREAS``, ``ERRORS``, ``MAIL``): the request's ``aud``."""
    return f"{normalize_url(canopy_url)}{API_PATH}/{call}"


def body_digest(body: bytes) -> str:
    return hashlib.sha256(body or b"").hexdigest()


def manifest_version(manifest: Mapping | str) -> str:
    """Which list of areas a week was counted with: the SHA-256 canopy keeps of a manifest."""
    text = manifest if isinstance(manifest, str) else json.dumps(manifest, sort_keys=True)
    return hashlib.sha256(text.encode()).hexdigest()


def request_token(site_name: str, site_key, audience: str, product: str, *, body: bytes = b"",
                  method: str = "", query: str = "", workspace: str = "", now: float | None = None) -> str:
    """The site's signed request for ``product``: 60 seconds, used once, good for this URL and
    this body only, and for this ``method`` and ``query`` (without its ``?``). Always give the
    method."""
    name, slug = str(site_name or "").strip(), str(product or "").strip()
    if not name or not slug:
        raise ProductError("not_configured", "a signed request needs the site's name and the product")
    key = load_private_key(site_key, what="the site signing key")
    issued = int(time.time() if now is None else now)
    claims = {"iss": name, "product": slug, "aud": audience, "iat": issued, "exp": issued + MAX_LIFETIME,
              "jti": new_jti(), "body_sha256": body_digest(body)}
    if method:
        claims |= {"method": method.upper(), "query_sha256": body_digest(query.encode())}
    workspace = contract.parse_workspace_claim(workspace or None)
    if workspace:
        claims[contract.WORKSPACE_CLAIM] = workspace
    return sign(claims, key, headers={"kid": public_jwk(key)["kid"], "typ": REQUEST_TYP})


def verify_request(token: str, keys: Sequence, *, audiences: Iterable[str], body: bytes = b"",
                   method: str = "", query: str = "", require_bound: bool = False,
                   spend_jti: Callable[[dict], None] | None = None,
                   algorithms: Sequence[str] = contract.ASSERTION_ALGORITHMS,
                   leeway: int = contract.LEEWAY_SECONDS) -> dict:
    """canopy's check of a product's signed request against its site's ``keys``: OUR algorithm
    list, ``typ``, ``aud`` one of ``audiences``, the life capped at 60 s, ``body_sha256`` the
    digest of the ``body`` received, ``method`` and ``query_sha256`` those of the request received
    (when it carries them, or always with ``require_bound``), then the single-use ``jti``. Returns
    the claims or raises ``ProductError``."""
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
    for claim, got in zip(BOUND_CLAIMS, (method.upper(), body_digest(query.encode())), strict=True):
        if claim not in claims:
            if require_bound:
                raise ProductError("incomplete", f"the request is missing {claim!r}")
        elif not constant_time_equal(str(claims[claim]), got):
            what = "method" if claim == "method" else "query"
            raise ProductError(f"wrong_{what}", f"the {what} is not the one that was signed")
    if spend_jti is not None:
        spend_jti(claims)
    return claims


class ProductClient:
    """One product's line to canopy. Give it ``site_name`` and ``signing_key`` (a host site) or
    ``key`` (a product key), never both."""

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
                    unmapped_requests: int | None = None, source: Sequence[str] = (),
                    definitions: Mapping[str, Mapping] | None = None, areas_version: str = "",
                    counted_at: dt.datetime | None = None, complete: bool | None = None) -> dict:
        """One week's counts: ``{area key: {requests, actions, people, sessions, errors,
        error_classes, p95_ms, views, top_share_pct}}``, any of them left out: the area's totals.
        ``week_start`` is a Monday (UTC). Sending a week again replaces ALL of it, so send every
        area each time, with its zeros.

        An area's ``by_actor`` says how much of its totals was people using the product themselves
        and how much was agents: ``{"person": {...}, "agent": {...}}``, of requests, actions,
        people, sessions, errors and views.

        An area that is a list people pick from may give ``items``: ``{item key: {"opened": n,
        "stayed": n, "blocked": n}}``, the times each was opened, the times someone was still there
        three minutes later, and the times someone tried something there that is not allowed. Name
        every item with its zeros: one left out, or a count left out, is not reported, not zero.
        A key is the item's name in your own list (kebab-case, at most 4 digits), never an id.

        ``definitions`` says what each metric counts here, ``{metric: {"version": 1, "means":
        "..."}}``; raise a version when the way that number is counted changes, and canopy does not
        compare weeks across it. ``areas_version`` is ``manifest_version`` of the list of areas
        counted with. ``counted_at`` is when it was counted (now); a week not over by then is held
        as partial, as is one sent with ``complete=False`` because part of it is missing."""
        at = counted_at or dt.datetime.now(dt.timezone.utc)
        if at.tzinfo is None:
            raise ProductError("malformed", "counted_at needs a time zone")
        body = {"product": self.product, "week_start": str(week_start), "generated_at": at.isoformat(),
                "source": list(source), "areas": [_area(k, m) for k, m in areas.items()]}
        if unmapped_requests is not None:
            body["unmapped"] = {"requests": unmapped_requests}
        if definitions:
            body["definitions"] = {k: dict(d) for k, d in definitions.items()}
        if areas_version:
            body["areas_version"] = areas_version
        if complete is not None:
            body["complete"] = complete
        return self._call("POST", AREA_USAGE, body)

    def send_areas(self, manifest: Mapping | str) -> dict:
        """The product's areas (``{product, name, areas: [{key, name, description, …}]}`` or its
        YAML text). Applied at once; what a person changed in canopy stays as they put it
        (``kept`` in the answer)."""
        return self._call("POST", MANIFEST, {"manifest": manifest})

    #: The earlier name of ``send_areas``, kept for products that call it.
    propose_areas = send_areas

    def areas(self) -> dict:
        return self._call("GET", AREAS)

    def usage(self, weeks: int = 8) -> dict:
        """The last ``weeks`` weeks as canopy holds them. ``reports`` says how whole each is and
        how it was counted, ``metrics`` what each number counts and whether it may be added up."""
        return self._call("GET", AREA_USAGE, query=f"weeks={int(weeks)}")

    def report_errors(self, report: Mapping) -> dict:
        """What ``canopy_sdk.errors`` sends: which kinds of error this product had since the last report, or none.
        The shape is ``canopy_sdk.errors.check_report``'s; a report sent twice (same ``report_id``) counts once."""
        return self._call("POST", ERRORS, {**report, "product": self.product})

    def send_mail(self, to: str, subject: str, text: str, *, idempotency_key: str, html: str | None = None) -> dict:
        """Send one message to one person, from the address an admin named in canopy: plain ``text``, and ``html``
        beside it if given (laid-out text and https links only, else ``bad_html``). The same
        ``idempotency_key`` never sends twice, so retry with it. A ``ProductError``'s ``code`` says why not:
        ``not_enabled``, ``suppressed``, ``daily_limit``, ``outcome_unknown`` …"""
        message = {"to": to, "subject": subject, "text": text, "idempotency_key": idempotency_key}
        return self._call("POST", MAIL, message if html is None else {**message, "html": html})

    def mail_ready(self) -> dict:
        """Whether ``send_mail`` would be accepted now, sending nothing: ``{ready, code, reason, from_address, …}``."""
        return self._call("GET", MAIL)

    def _call(self, method: str, call: str, payload=None, *, query: str = "") -> dict:
        from . import fetch

        url = endpoint_url(self._canopy_url, call)
        body = b"" if payload is None else json.dumps(payload, separators=(",", ":")).encode()
        bearer = self._key or request_token(self._site, self._signing_key, url, self.product, body=body,
                                            method=method, query=query, workspace=self._workspace)
        try:
            status, raw = self._send(method, f"{url}?{query}" if query else url, body, {"Authorization": f"Bearer {bearer}"})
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


def _area(key: str, given: Mapping) -> dict:
    metrics = {k: v for k, v in given.items() if k not in ("by_actor", "items")}
    split, items = given.get("by_actor"), given.get("items")
    return {"key": key, "metrics": metrics,
            **({"by_actor": {who: dict(part) for who, part in split.items()}} if split else {}),
            **({"items": [{**counts, "key": item} for item, counts in items.items()]} if items else {})}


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

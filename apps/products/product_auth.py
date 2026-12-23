"""Who a product API call (`/api/product/v1/`) speaks for: ONE product, proven one of two ways.

  a host site   `Authorization: Bearer <JWS>`, signed with the site's own key: the one canopy already checks its
                     visitor assertions with (`tokens.AppCredential`: its JWKS URL or pasted public keys). The product
                     named must be LINKED to that site (`Product.site`, set by an owner or admin of the product's
                     workspace, a site of that same workspace). canopy holds no secret for it. The wire and its checks
                     are the SDK's (`canopy_sdk.products`): bound to this method, URL, query and exact body, 60 s, used once.
  a product key      `Authorization: Bearer cprk_…` (`ProductKey`), for a product that is not a host site.

Both reach the same routes and nothing else, and neither is a person. A site not linked to the product, an unknown
product and another workspace's product get one answer, so a site learns nothing about which products exist."""
from __future__ import annotations

from dataclasses import dataclass

from canopy_sdk import contract
from canopy_sdk import products as wire
from django.conf import settings
from django.core.cache import cache
from django.http import HttpRequest
from django.utils import timezone

from apps.api.errors import TYPE_AUTH, ProblemError
from apps.common.rate_limit import over
from apps.embedding import assertions
from apps.embedding.audit import client_ip
from apps.host_grants import client_identity, site_agents

from .models import Product, ProductKey

SITE, KEY = "site", "key"


@dataclass(frozen=True)
class Caller:
    """The product a call speaks for, and how it proved it (`SITE` or `KEY`)."""

    product: Product
    via: str


def _refused(status: int, code: str, message: str) -> ProblemError:
    return ProblemError(status, "The product was not recognised" if status != 429 else "Too many requests",
                        type_=TYPE_AUTH, detail=f"{code}: {message}")


def _budget(key: str) -> None:
    """Count one request against `key`. A signed one counts against its address before anything is parsed, and against
    its site only once the signature holds: anyone can write a site's name, and must not use up what it may send."""
    limit = int(getattr(settings, "PRODUCT_API_LIMIT", 120))
    if over(f"products:api:{key}", limit, 60):
        raise _refused(429, "rate_limited", f"at most {limit} requests a minute")


def _audiences(request: HttpRequest) -> list[str]:
    """This route's URL under canopy's protocol identity and under the address people visit."""
    call = request.path_info.removeprefix(wire.API_PATH).strip("/")
    bases = [client_identity.public_base(), (getattr(settings, "CANOPY_PUBLIC_BASE_URL", "") or "").rstrip("/")]
    return list(dict.fromkeys(wire.endpoint_url(b, call) for b in bases if b))


def _by_site(request: HttpRequest, token: str) -> Caller:
    _budget(f"ip:{client_ip(request) or 'unknown'}")
    try:
        app = site_agents.site_for_request(token)
        keys = assertions.keys_for_app(app, token)
    except site_agents.SiteAgentsRefused as e:
        raise _refused(e.status, e.code, e.message) from e
    except assertions.AssertionError_ as e:
        raise _refused(401, e.code, e.message) from e

    def spend(claims: dict) -> None:
        ttl = max(1, int(claims["exp"]) - int(claims["iat"]) + contract.LEEWAY_SECONDS)
        # Fails CLOSED: a cache that cannot record the jti reads as a replay.
        if not cache.add(f"products:jti:{app.pk}:{claims['jti']}", 1, timeout=ttl):
            raise wire.ProductError("replayed", "this request has already been used")

    try:
        claims = wire.verify_request(token, keys, audiences=_audiences(request), body=request.body, spend_jti=spend,
                                     method=request.method, query=request.META.get("QUERY_STRING", ""), require_bound=True,
                                     algorithms=assertions.allowed_algorithms())
    except wire.ProductError as e:
        raise _refused(401, e.code, e.message) from e
    _budget(f"site:{app.pk}")
    product = Product.objects.filter(slug=claims["product"], site=app, workspace_id=app.workspace_id).first()
    if claims["iss"] != app.name or product is None:
        raise _refused(403, "not_linked", f"{app.name} is not linked to a product {claims['product']!r}: an owner or "
                                          "admin of the product's workspace links it on the product's card in canopy")
    return Caller(product, SITE)


class ProductAuth:
    """The product API's one credential check; anything else (a person, an agent) is a 401."""

    def __call__(self, request: HttpRequest) -> Caller:
        key: ProductKey | None = getattr(request, "product_key", None)   # verified by the bearer middleware
        if key is not None:
            _budget(f"key:{key.pk}")
            ProductKey.objects.filter(pk=key.pk).update(last_used_at=timezone.now())
            return Caller(key.product, KEY)
        scheme, _, token = request.META.get("HTTP_AUTHORIZATION", "").partition(" ")
        if scheme.lower() == "bearer" and token.count(".") == 2:
            return _by_site(request, token.strip())
        raise ProblemError(401, "A product's own credential is required", type_=TYPE_AUTH,
                           detail="This is a product's own API: sign the request with its host site's key, or "
                                  "send a product key (`Authorization: Bearer cprk_...`).")

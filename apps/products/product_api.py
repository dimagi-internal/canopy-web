"""The product's own API: what a product sends canopy and reads back, with its own key (`ProductKey`, `cprk_`).

    IN   POST /api/product/v1/area-usage   one week of its area numbers (counts only; `usage.ingest` checks it)
         POST /api/product/v1/manifest     its `.canopy/product-areas.yaml`, imported as PROPOSALS its owners decide
    OUT  GET  /api/product/v1/areas        its areas as canopy holds them (proposed, confirmed, retired)
         GET  /api/product/v1/area-usage   its numbers as canopy holds them (`?weeks=1..26`)

A key speaks for ONE product and no person (`request.product_key`, set by the bearer middleware, which also confines it
to this prefix). It can confirm nothing, change nothing confirmed, and read nothing but its own product's areas and
numbers. One contract for every product in the suite: `docs/architecture/products.md` § The product API.
"""
from __future__ import annotations

from django.core.exceptions import ValidationError
from django.http import HttpRequest
from django.utils import timezone
from ninja import Router

from apps.api.errors import TYPE_AUTH, TYPE_VALIDATION, ProblemError, refusals
from apps.api.route_gates import gate

from . import manifest as mf
from . import services, usage
from .models import ProductKey
from .schemas import (
    AreaUsageIn,
    AreaUsageStoredOut,
    ManifestImportIn,
    ManifestImportOut,
    ProductSelfOut,
    ProductUsageOut,
)


class _ProductKeyAuth:
    """The product key the bearer middleware verified; anything else is a 401 (a person uses `/api/products/`)."""

    def __call__(self, request: HttpRequest):
        key = getattr(request, "product_key", None)
        if key is None:
            raise ProblemError(401, "A product key is required", type_=TYPE_AUTH,
                               detail="This is a product's own API: send `Authorization: Bearer cprk_...`.")
        return key


router = Router(auth=_ProductKeyAuth(), tags=["product-api"])


def _key(request: HttpRequest) -> ProductKey:
    key: ProductKey = request.product_key
    ProductKey.objects.filter(pk=key.pk).update(last_used_at=timezone.now())
    return key


class KeyActor:
    """A product key acting: no person, no agent (the change log records `via=product:*`)."""

    user = None
    person = None
    agent = None


@router.post("/v1/area-usage", response={200: AreaUsageStoredOut, **refusals(401, 422)},
             summary="Report one week of this product's area usage (counts only)")
@gate("product-key", kind="telemetry")
def product_post_area_usage(request: HttpRequest, payload: AreaUsageIn) -> dict:
    """The contract's weekly report for the key's own product: counts per area from the closed metrics, and
    `unmapped.requests`. Anything identifying is refused whole. Posting a week again replaces it."""
    p = _key(request).product
    if payload.product != p.slug:
        raise ProblemError(422, "The report was not stored", type_=TYPE_VALIDATION,
                           detail=f"this key reports for {p.slug!r}, not {payload.product!r}")
    try:
        got = usage.ingest(p, payload.model_dump())
    except (usage.UsageError, ValidationError) as e:
        raise ProblemError(422, "The report was not stored", type_=TYPE_VALIDATION,
                           detail=str(getattr(e, "message", e))) from e
    return {"product": p.slug, "week_start": got.week_start, "stored": len(got.rows), "unknown": got.unknown}


@router.post("/v1/manifest", response={200: ManifestImportOut, **refusals(401, 422)},
             summary="Propose this product's areas from its manifest")
@gate("product-key", kind="request")
def product_post_manifest(request: HttpRequest, payload: ManifestImportIn) -> dict:
    """The product's `.canopy/product-areas.yaml`. canopy proposes the difference (new, changed, gone); nothing
    confirmed changes until an owner or admin of the product's workspace decides each. Send it when it changes (the
    same manifest twice proposes nothing new)."""
    p = _key(request).product
    try:
        got = services.import_manifest(p, KeyActor(), payload.manifest, via="product")
    except mf.ManifestError as e:
        raise ProblemError(422, "The manifest was not imported", type_=TYPE_VALIDATION, detail=str(e)) from e

    def brief(specs):
        return [{"key": s.key, "name": s.name} for s in specs]

    return {"product": p.slug, "new": brief(got.new), "changed": brief(spec for _, spec in got.changed),
            "gone": brief(got.gone), "unchanged": got.unchanged, "retired": got.retired}


@router.get("/v1/areas", response={200: ProductSelfOut, **refusals(401)},
            summary="This product's areas as canopy holds them")
@gate("product-key")
def product_get_areas(request: HttpRequest) -> dict:
    """Every area canopy holds for the key's product, with its status and whether a change waits on its owners: what
    the product's analytics should map requests to."""
    p = _key(request).product
    return {"product": p.slug, "name": p.name, "workspace": p.workspace_id,
            "areas": [{"key": a.key, "name": a.name, "description": a.description, "status": a.status,
                       "matchers": a.matchers or {}, "pending": services.has_proposal(a)}
                      for a in p.areas.order_by("key")]}


@router.get("/v1/area-usage", response={200: ProductUsageOut, **refusals(401)},
            summary="This product's area numbers as canopy holds them")
@gate("product-key")
def product_get_area_usage(request: HttpRequest, weeks: int = 8) -> dict:
    """The last `weeks` (1-26) weeks of the key's product's numbers, as its owners see them in Pulse."""
    return usage.product_usage(_key(request).product, weeks)

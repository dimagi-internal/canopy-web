"""The product's own API: what a product sends canopy and reads back, as itself.

    IN   POST /api/product/v1/area-usage   one week of its area numbers (counts only; `usage.ingest` checks it)
         POST /api/product/v1/manifest     its `.canopy/product-areas.yaml`, imported as PROPOSALS its owners decide
         POST /api/product/v1/errors       the kinds of error it had since its last report, or none (`problems.ingest`)
    OUT  GET  /api/product/v1/areas        its areas as canopy holds them (live and retired)
         GET  /api/product/v1/area-usage   its numbers as canopy holds them (`?weeks=1..26`)

The caller speaks for ONE product and no person (`product_auth`): a host site signing with its own key, or a
product key (`cprk_`, `request.product_key`, set by the bearer middleware, which also confines it to this prefix). It
can confirm nothing, change nothing confirmed, and read nothing but its own product's areas and numbers. One contract
for every product: `docs/architecture/products.md` § The product API; how to connect one:
`docs/architecture/connecting-a-product.md`.
"""
from __future__ import annotations

from django.core.exceptions import ValidationError
from django.http import HttpRequest
from django.utils import timezone
from ninja import Router

from apps.api.errors import TYPE_VALIDATION, ProblemError, refusals
from apps.api.route_gates import gate

from . import manifest as mf
from . import problems, services, usage
from .models import Product
from .product_auth import ProductAuth
from .schemas import (
    AreaUsageIn,
    AreaUsageStoredOut,
    ManifestImportIn,
    ManifestImportOut,
    ErrorReportIn,
    ErrorReportOut,
    ProductSelfOut,
    ProductUsageOut,
)


router = Router(auth=ProductAuth(), tags=["product-api"])


def _product(request: HttpRequest) -> Product:
    return request.auth.product


def _reported(request: HttpRequest) -> None:
    """Keep when the product last sent canopy something, and how: what its card shows its owners."""
    Product.objects.filter(pk=request.auth.product.pk).update(last_report_at=timezone.now(),
                                                              last_report_via=request.auth.via)


class ProductActor:
    """A product acting for itself: no person, no agent (the change log records `via=product:*`)."""

    user = None
    person = None
    agent = None


@router.post("/v1/area-usage", response={200: AreaUsageStoredOut, **refusals(401, 403, 409, 422, 429)},
             summary="Report one week of this product's area usage (counts only)")
@gate("product-key", kind="telemetry")
def product_post_area_usage(request: HttpRequest, payload: AreaUsageIn) -> dict:
    """The contract's weekly report for the calling product: counts per area from the closed metrics (split between
    people and agents where it can), `unmapped.requests`, and what the numbers mean. Anything identifying is refused
    whole. Posting a week again replaces all of it."""
    p = _product(request)
    if payload.product != p.slug:
        raise ProblemError(422, "The report was not stored", type_=TYPE_VALIDATION,
                           detail=f"this product is {p.slug!r}, not {payload.product!r}")
    try:
        got = usage.ingest(p, payload.model_dump(), via=request.auth.via)
    except (usage.UsageError, ValidationError) as e:
        raise ProblemError(422, "The report was not stored", type_=TYPE_VALIDATION,
                           detail=str(getattr(e, "message", e))) from e
    _reported(request)
    return {"product": p.slug, "week_start": got.week_start, "stored": len(got.rows), "unknown": got.unknown,
            "complete": got.complete}


@router.post("/v1/manifest", response={200: ManifestImportOut, **refusals(401, 403, 409, 422, 429)},
             summary="Send this product's areas, from its manifest")
@gate("product-key", kind="request")
def product_post_manifest(request: HttpRequest, payload: ManifestImportIn) -> dict:
    """The product's `.canopy/product-areas.yaml`. canopy applies what is different at once: `new`, `changed`, `gone`
    (retired) and `back` (named again). What a person changed, added or retired in canopy is left alone (`kept`,
    `retired`). Send it when it changes; the same manifest twice changes nothing."""
    p = _product(request)
    try:
        got = services.import_manifest(p, ProductActor(), payload.manifest, via="product")
    except mf.ManifestError as e:
        raise ProblemError(422, "The manifest was not imported", type_=TYPE_VALIDATION, detail=str(e)) from e

    _reported(request)

    def brief(specs):
        return [{"key": s.key, "name": s.name} for s in specs]

    return {"product": p.slug, "new": brief(got.new), "changed": brief(spec for _, spec in got.changed),
            "gone": brief(got.gone), "back": brief(got.back), "unchanged": got.unchanged, "retired": got.retired,
            "kept": got.kept}


@router.post("/v1/errors", response={200: ErrorReportOut, **refusals(401, 403, 409, 422, 429)},
             summary="Report which kinds of error this product had (never what they said)")
@gate("product-key", kind="telemetry")
def product_post_errors(request: HttpRequest, payload: ErrorReportIn) -> dict:
    """What `canopy_sdk.errors` sends every few minutes, errors or none: per kind of error, its class, where in the code,
    how often, first and last seen, the code path of the latest time, and a request id. A message, a variable, a
    person or any other field is refused, and the whole report with it. The same `report_id` again counts nothing."""
    p = _product(request)
    try:
        got = problems.ingest(p, payload.model_dump(exclude_unset=True))
    except problems.ReportRefused as e:
        raise ProblemError(422, "The report was not stored", type_=TYPE_VALIDATION, detail=str(e)) from e
    return {"product": p.slug, "stored": got.stored, "test": got.test, "again": got.again}


@router.get("/v1/areas", response={200: ProductSelfOut, **refusals(401, 403, 409, 429)},
            summary="This product's areas as canopy holds them")
@gate("product-key")
def product_get_areas(request: HttpRequest) -> dict:
    """Every area canopy holds for the calling product, live or retired: what
    the product's analytics should map requests to."""
    p = _product(request)
    return {"product": p.slug, "name": p.name, "workspace": p.workspace_id,
            "areas": [{"key": a.key, "name": a.name, "description": a.description, "status": a.status,
                       "kind": a.kind, "matchers": a.matchers or {}, "pending": False}
                      for a in p.areas.order_by("key")]}


@router.get("/v1/area-usage", response={200: ProductUsageOut, **refusals(401, 403, 409, 429)},
            summary="This product's area numbers as canopy holds them")
@gate("product-key")
def product_get_area_usage(request: HttpRequest, weeks: int = 8) -> dict:
    """The last `weeks` (1-26) weeks of the calling product's numbers, as its owners see them in Pulse."""
    return usage.product_usage(_product(request), weeks)

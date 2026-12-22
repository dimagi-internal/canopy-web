"""canopy reports its own errors as the product `canopy`, the way any product does (`canopy_sdk.errors`).

Everything is the SDK's but the last step: canopy does not call itself over HTTP, it hands the report to
`problems.ingest`, which checks it as it checks anyone's. On where `CANOPY_REPORT_ERRORS` says so (production)."""
from __future__ import annotations

from canopy_sdk.django import errors
from canopy_sdk.products import ProductError
from django.conf import settings
from django.db import close_old_connections

from apps.common.request_context import request_id


class InProcess:
    """The one call of `ProductClient` a reporter makes. Runs on the reporter's own thread, so it minds its connection."""

    def report_errors(self, report) -> dict:
        from . import problems  # noqa: PLC0415 — installed while apps are still loading
        from .canopy_usage import CANOPY  # noqa: PLC0415 — as above
        from .models import Product  # noqa: PLC0415 — as above

        close_old_connections()
        try:
            product = Product.objects.filter(slug=CANOPY).first()
            if product is None:
                raise ProductError("no_product", "canopy is not one of its own products here", status=404)
            try:
                got = problems.ingest(product, {**report, "product": product.slug})
            except problems.ReportRefused as e:
                raise ProductError("refused", str(e), status=422) from e
            return {"product": product.slug, "stored": got.stored, "test": got.test, "again": got.again}
        finally:
            close_old_connections()


def install() -> bool:
    if not getattr(settings, "CANOPY_REPORT_ERRORS", False):
        return False
    errors.install("canopy", client=InProcess(), release=settings.CANOPY_RELEASE, request_id=request_id)
    return True

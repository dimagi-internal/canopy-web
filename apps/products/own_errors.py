"""canopy reports its own errors as its own product (`Product.own`), the way any product does (`canopy_sdk.errors`).

Everything is the SDK's but the last step: canopy does not call itself over HTTP, it hands the report to
`problem_work.ingest`, which checks it as it checks anyone's. On where `CANOPY_REPORT_ERRORS` says so (production)."""
from __future__ import annotations

from canopy_sdk.django import errors
from canopy_sdk.products import ProductError
from django.conf import settings
from django.db import close_old_connections

from apps.common.request_context import request_id


class InProcess:
    """The one call of `ProductClient` a reporter makes. Runs on the reporter's own thread, so it minds its connection."""

    def report_errors(self, report) -> dict:
        from . import problem_work, problems  # noqa: PLC0415 — installed while apps are still loading
        from .models import Product  # noqa: PLC0415 — as above

        close_old_connections()
        try:
            product = Product.own()
            if product is None:
                raise ProductError("no_product", "canopy is not one of its own products here", status=404)
            try:
                return problem_work.ingest(product, {**report, "product": product.slug}).out(product.slug)
            except problems.ReportRefused as e:
                raise ProductError("refused", str(e), status=422) from e
        finally:
            close_old_connections()


def install() -> bool:
    if not getattr(settings, "CANOPY_REPORT_ERRORS", False):
        return False
    errors.install("canopy", client=InProcess(), release=settings.CANOPY_RELEASE, request_id=request_id)
    return True

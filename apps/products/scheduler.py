"""The products app's off-request jobs (`apps/common/ticks.py`):

  products.canopy_usage   count canopy's own area weeks (`canopy_usage.refresh`): hourly, so the week still growing
                          stays current and a finished week takes its late facts;
  products.own_manifest   propose canopy's own areas from the manifest this image ships (`.canopy/product-areas.yaml`)
                          when it differs from the last one imported (`own_manifest`), so a deploy that changes the
                          manifest puts its changes in front of canopy's owners to confirm;
  products.problems       open the problem of a product that stopped reporting, start work its brakes held, and pass on
                          what an agent left (`problems.note_silence`, `problem_work.drain`);
  products.old_problems   forget problems fixed long ago.
"""
from __future__ import annotations

import logging
from pathlib import Path

from django.conf import settings

from apps.common import ticks

from . import canopy_usage as cu
from . import problem_work, problems, services
from .canopy_usage import CANOPY
from .manifest import ManifestError
from .models import Product

logger = logging.getLogger(__name__)

MINUTE, HOUR = 60, 3600
#: canopy's own manifest, in the image beside the code.
OWN_MANIFEST = Path(settings.BASE_DIR) / ".canopy" / "product-areas.yaml"


def own_manifest() -> str:
    """Import canopy's own manifest as proposals if it changed since the last import: "imported", "same" or why
    not."""
    product = Product.objects.filter(slug=CANOPY).first()
    if product is None or not OWN_MANIFEST.exists():
        return "no product or manifest"
    raw = OWN_MANIFEST.read_text()
    if services.sha_of(raw) == product.manifest_sha:
        return "same"
    try:
        services.import_manifest(product, services.SystemActor(), raw)
    except ManifestError:
        logger.exception("canopy's own product-areas manifest does not import")
        return "invalid"
    return "imported"


def canopy_usage() -> int:
    return cu.refresh()


def watch_problems() -> None:
    problems.note_silence()
    problem_work.drain()


def register() -> None:
    ticks.register("products.problems", watch_problems, 5 * MINUTE)
    ticks.register("products.old_problems", problems.forget_old, 24 * HOUR)
    ticks.register("products.own_manifest", own_manifest, HOUR)
    ticks.register("products.canopy_usage", canopy_usage, HOUR)

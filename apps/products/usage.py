"""Area weeks: storing a product's weekly area numbers (CONTRACT §2) and canopy's own, and reading them back.

One writer, `store`: it checks every row (`models.check_week`) before any is written and replaces, for the product,
week and source, the rows of the areas it is given, so posting the same week twice leaves one set of numbers
(idempotent per product, area, week, metric). A product's report is checked first by `check_report`: the closed
metrics only, ints only, error classes that look like class names, and nothing else; `unmapped` keeps only its
request count (its prefixes are the product's to read, never stored here)."""
from __future__ import annotations

import datetime as dt
from collections import defaultdict
from dataclasses import dataclass, field

from django.core.exceptions import ValidationError
from django.db import transaction
from django.utils import timezone

from . import vocabulary as v
from .models import AreaWeek, Product, ProductArea, check_week


#: Weeks a usage read returns at most.
MAX_WEEKS = 26


class UsageError(ValueError):
    """A report canopy will not store: the message says what is wrong."""


def monday_of(day: dt.date) -> dt.date:
    return day - dt.timedelta(days=day.weekday())


def last_complete_week(now=None) -> dt.date:
    today = (now or timezone.now()).astimezone(dt.UTC).date()
    return monday_of(today) - dt.timedelta(weeks=1)


Row = tuple[str, str, str, int]    # (area key, metric, dim, value)


@transaction.atomic
def store(product: Product, week_start: dt.date, source: str, rows: list[Row], *, areas: set[str]) -> int:
    """Replace the `source` numbers of `areas` for `product` and `week_start` with `rows`. Every row is checked
    before anything is written; returns how many were stored."""
    for key, metric, dim, value in rows:
        if key not in areas:
            raise ValidationError(f"row for {key!r} outside the areas being stored")
        check_week(key, week_start, metric, dim, value)
    AreaWeek.objects.filter(product=product, week_start=week_start, source=source,
                            area_key__in=sorted(areas)).delete()
    AreaWeek.objects.bulk_create([AreaWeek(product=product, area_key=k, week_start=week_start, metric=m, dim=d,
                                           value=n, source=source) for k, m, d, n in rows])
    return len(rows)


@dataclass
class Checked:
    week_start: dt.date
    rows: list[Row] = field(default_factory=list)
    areas: set[str] = field(default_factory=set)
    #: Keys the report named that the product has no area for (not stored: import the manifest first).
    unknown: list[str] = field(default_factory=list)


def check_report(product: Product, report: dict, *, now=None) -> Checked:
    """A product's weekly report (already shaped by its schema) as rows to store. UsageError on anything canopy does
    not take: another product, a week that is not a Monday or has not begun, a key that is not kebab-case, a negative
    or non-int value, an error class that is not a class name."""
    if report.get("product") != product.slug:
        raise UsageError(f"this report is for {report.get('product')!r}, not {product.slug!r}")
    week = report.get("week_start")
    if not v.is_monday(week):
        raise UsageError("week_start is a Monday (UTC)")
    if week > monday_of((now or timezone.now()).astimezone(dt.UTC).date()):
        raise UsageError("week_start has not begun")
    known = set(ProductArea.objects.filter(product=product).exclude(status=ProductArea.RETIRED)
                .values_list("key", flat=True))
    out = Checked(week_start=week)
    seen: set[str] = set()
    for i, area in enumerate(report.get("areas") or []):
        key = area.get("key")
        if not v.is_key(key or ""):
            raise UsageError(f"areas[{i}].key is kebab-case")
        if key in seen:
            raise UsageError(f"areas[{i}].key {key!r} is named twice")
        seen.add(key)
        if key not in known:
            out.unknown.append(key)
            continue
        out.areas.add(key)
        metrics = area.get("metrics") or {}
        for metric in v.PAYLOAD_METRICS:
            value = metrics.get(metric)
            if value is not None:
                out.rows.append((key, metric, "", _count(value, f"areas[{i}].metrics.{metric}")))
        classes = metrics.get("error_classes") or {}
        if len(classes) > 200:
            raise UsageError(f"areas[{i}].metrics.error_classes names at most 200")
        for name, value in sorted(classes.items(), key=lambda kv: -int(kv[1] or 0))[:v.MOST_ERROR_CLASSES]:
            if not v.is_error_class(name):
                raise UsageError(f"areas[{i}].metrics.error_classes: {str(name)[:60]!r} is not a class name")
            out.rows.append((key, v.ERROR_CLASS_METRIC, name, _count(value, f"areas[{i}].error_classes")))
    unmapped = report.get("unmapped") or {}
    if unmapped.get("requests") is not None:
        out.areas.add(v.UNMAPPED)
        out.rows.append((v.UNMAPPED, v.REQUESTS, "", _count(unmapped["requests"], "unmapped.requests")))
    return out


def _count(value, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= v.MAX_VALUE:
        raise UsageError(f"{where} is a non-negative int")
    return value


def ingest(product: Product, report: dict, *, now=None) -> Checked:
    got = check_report(product, report, now=now)
    store(product, got.week_start, AreaWeek.PRODUCT, got.rows, areas=got.areas)
    return got


# ---- reading -------------------------------------------------------------------------------------------------

@dataclass
class AreaSeries:
    """One area's numbers, per week (oldest first) and metric; error classes per week by name."""

    values: dict[str, list[int | None]] = field(default_factory=dict)
    error_classes: list[dict[str, int]] = field(default_factory=list)
    sources: set[str] = field(default_factory=set)


def series(products: list[Product], mondays: list[dt.date]) -> dict[tuple[str, str], AreaSeries]:
    """{(product slug, area key): AreaSeries} over `mondays`, one read. A metric a week did not report is None. Where
    canopy and the product both report one, the product's own number wins (it measures itself)."""
    out: dict[tuple[str, str], AreaSeries] = {}
    if not products or not mondays:
        return out
    index = {m: i for i, m in enumerate(mondays)}
    slugs = {p.pk: p.slug for p in products}
    got: dict = defaultdict(dict)
    rows = (AreaWeek.objects.filter(product_id__in=list(slugs), week_start__in=mondays)
            .values_list("product_id", "area_key", "week_start", "metric", "dim", "value", "source"))
    for pid, key, week, metric, dim, value, source in rows:
        cell = (slugs[pid], key, week, metric, dim)
        if source == AreaWeek.PRODUCT or cell not in got:
            got[cell] = (value, source)
    for (slug, key, week, metric, dim), (value, source) in got.items():
        s = out.setdefault((slug, key), AreaSeries(error_classes=[{} for _ in mondays]))
        s.sources.add(source)
        i = index[week]
        if metric == v.ERROR_CLASS_METRIC:
            s.error_classes[i][dim] = value
        else:
            s.values.setdefault(metric, [None] * len(mondays))[i] = value
    return out


def product_usage(p: Product, weeks: int, *, now=None) -> dict:
    """The last `weeks` (1-`MAX_WEEKS`) Monday weeks of `p`'s area numbers, oldest first, the shape of
    `ProductUsageOut`: every live area (and any area or `_unmapped` row a week holds), each week's metrics and error
    classes."""
    n = max(1, min(int(weeks), MAX_WEEKS))
    this = last_complete_week(now) + dt.timedelta(weeks=1)
    mondays = [this - dt.timedelta(weeks=i) for i in range(n - 1, -1, -1)]
    got = series([p], mondays)
    areas = {a.key: a for a in p.areas.all()}
    out = []
    for key in sorted({k for (_, k) in got} | {k for k, a in areas.items() if a.status != ProductArea.RETIRED}):
        s = got.get((p.slug, key))
        a = areas.get(key)
        out.append({"key": key, "name": a.name if a else ("Unmapped" if key == v.UNMAPPED else key),
                    "status": a.status if a else ("unmapped" if key == v.UNMAPPED else "unknown"),
                    "weeks": [{"week_start": m,
                               "metrics": {k: vals[i] for k, vals in (s.values.items() if s else ()) if
                                           vals[i] is not None},
                               "error_classes": s.error_classes[i] if s else {}} for i, m in enumerate(mondays)]})
    return {"product": p.slug, "workspace": p.workspace_id, "weeks": mondays, "areas": out}

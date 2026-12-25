"""Area weeks: storing a product's weekly area numbers and canopy's own, and reading them back.

One writer, `store`: it checks every row (`models.check_week`) before any is written, REPLACES the source's whole week
(an area or metric the new count leaves out is gone; only a retired area keeps what it had) and records the count
(`models.AreaReport`), so posting the same week twice leaves one set of numbers. A product's report is checked first by
`check_week_report`: the closed metrics only, ints only, error classes that look like class names, a split between people
and agents that is no more than its total, items by key with whole counts, and nothing else; `unmapped` keeps only its request count (its prefixes are
the product's to read, never stored here)."""
from __future__ import annotations

import datetime as dt
import hashlib
import json
from collections import defaultdict
from dataclasses import dataclass, field, replace
from typing import NamedTuple

from django.db import transaction
from django.utils import timezone

from . import vocabulary as v
from .models import AreaReport, AreaWeek, Product, ProductArea, check_week

#: Weeks a usage read returns at most.
MAX_WEEKS = 26
WEEK = dt.timedelta(weeks=1)
#: What canopy knows of a week: counted whole, counted before it was over, or never counted.
COMPLETE, PARTIAL, NONE = "complete", "partial", "none"


class UsageError(ValueError):
    """A report canopy will not store: the message says what is wrong."""


def monday_of(day: dt.date) -> dt.date:
    return day - dt.timedelta(days=day.weekday())


def last_complete_week(now=None) -> dt.date:
    today = (now or timezone.now()).astimezone(dt.UTC).date()
    return monday_of(today) - dt.timedelta(weeks=1)


def week_ends(week_start: dt.date) -> dt.datetime:
    """The moment the week is over (the next Monday, 00:00 UTC)."""
    return dt.datetime.combine(week_start + WEEK, dt.time.min, tzinfo=dt.UTC)


class Row(NamedTuple):
    area: str
    metric: str
    value: int
    #: The class name of an error class, or the item an item's count is of; "" otherwise.
    dim: str = ""
    #: "" for the area's total, or whose part of it this is (`vocabulary.ACTORS`).
    actor: str = v.EVERYONE


@dataclass(frozen=True)
class Counted:
    """What a report says about its own numbers (`models.AreaReport`). Without `at`, they were counted now."""

    at: dt.datetime | None = None
    whole: bool = True
    counted_from: tuple[str, ...] = ()
    definitions: dict = field(default_factory=dict)
    areas_version: str = ""
    via: str = ""


@transaction.atomic
def store(product: Product, week_start: dt.date, source: str, rows: list[Row], *, counted: Counted | None = None,
          now=None) -> AreaReport | None:
    """Make `rows` the `source`'s numbers for `product`'s week, and record the count. Every row is checked before
    anything is written. None, and nothing changed, when there are no rows; UsageError when canopy holds a later count
    of the week."""
    for row in rows:
        check_week(row.area, week_start, row.metric, row.dim, row.value, row.actor)
    if not rows:
        return None
    counted = counted or Counted()
    now = now or timezone.now()
    at = min(counted.at or now, now)
    # One writer at a time per product: two reports of one week never interleave.
    product = Product.objects.select_for_update().get(pk=product.pk)
    held = AreaReport.objects.filter(product=product, week_start=week_start, source=source).first()
    if held is not None and at < held.counted_at:
        raise UsageError(f"these numbers were counted at {at.isoformat()}; canopy holds a later count of this week "
                         f"({held.counted_at.isoformat()})")
    said = {"complete": counted.whole and at >= week_ends(week_start), "counted_from": list(counted.counted_from),
            "definitions": counted.definitions, "areas_version": counted.areas_version or product.manifest_sha,
            "areas": len({r.area for r in rows} - {v.UNMAPPED})}
    digest = hashlib.sha256(json.dumps([said, sorted(rows)], sort_keys=True).encode()).hexdigest()
    seen = {"counted_at": at, "received_at": now, "via": counted.via}
    if held is not None and (held.digest == digest or not held.complete):
        AreaReport.objects.filter(pk=held.pk).update(**seen, **said, digest=digest)
        report = AreaReport.objects.get(pk=held.pk)
        if held.digest == digest:
            return report
    else:
        report = AreaReport.objects.create(product=product, week_start=week_start, source=source, digest=digest,
                                           **seen, **said)
    retired = ProductArea.objects.filter(product=product, status=ProductArea.RETIRED).values_list("key", flat=True)
    AreaWeek.objects.filter(product=product, week_start=week_start, source=source).exclude(
        area_key__in=sorted(set(retired) - {r.area for r in rows})).delete()
    AreaWeek.objects.bulk_create([AreaWeek(product=product, area_key=r.area, week_start=week_start, metric=r.metric,
                                           dim=r.dim, actor=r.actor, value=r.value, source=source) for r in rows])
    return report


@dataclass
class Checked:
    week_start: dt.date
    rows: list[Row] = field(default_factory=list)
    counted: Counted = field(default_factory=Counted)
    #: Whether the week was over when it was counted (`AreaReport.complete`); None when nothing was stored.
    complete: bool | None = None
    #: Keys the report named that the product has no area for (not stored: import the manifest first).
    unknown: list[str] = field(default_factory=list)

    def out(self, product_slug: str) -> dict:
        """As the routes answer (`schemas.AreaUsageStoredOut`)."""
        return {"product": product_slug, "week_start": self.week_start, "stored": len(self.rows),
                "unknown": self.unknown, "complete": self.complete}


def check_week_report(product: Product, report: dict, *, now=None) -> Checked:
    """A product's weekly report (already shaped by its schema) as rows to store. UsageError on anything canopy does
    not take: another product, a week that is not a Monday or has not begun, a key that is not kebab-case, a negative
    or non-int value, an error class that is not a class name, a split that is more than its total, a count made
    before its week."""
    if report.get("product") != product.slug:
        raise UsageError(f"this report is for {report.get('product')!r}, not {product.slug!r}")
    week = report.get("week_start")
    if not v.is_monday(week):
        raise UsageError("week_start is a Monday (UTC)")
    if week > monday_of((now or timezone.now()).astimezone(dt.UTC).date()):
        raise UsageError("week_start has not begun")
    at = report.get("generated_at")
    if at is not None:
        at = at.replace(tzinfo=dt.UTC) if at.tzinfo is None else at
        if at < week_ends(week) - WEEK:
            raise UsageError("generated_at is before the week began")
    known = set(ProductArea.objects.filter(product=product).exclude(status=ProductArea.RETIRED)
                .values_list("key", flat=True))
    out = Checked(week_start=week)
    seen: set[str] = set()
    if sum(len(area.get("items") or []) for area in report.get("areas") or []) > v.MOST_REPORT_ITEMS:
        raise UsageError(f"a report names at most {v.MOST_REPORT_ITEMS} items")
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
        metrics = area.get("metrics") or {}
        for metric in v.PAYLOAD_METRICS:
            value = metrics.get(metric)
            if value is not None:
                out.rows.append(Row(key, metric, _count(value, f"areas[{i}].metrics.{metric}")))
        out.rows += _split(key, metrics, area.get("by_actor") or {}, f"areas[{i}].by_actor")
        out.rows += _items(key, area.get("items") or [], f"areas[{i}].items")
        classes = metrics.get("error_classes") or {}
        if len(classes) > 200:
            raise UsageError(f"areas[{i}].metrics.error_classes names at most 200")
        for name, value in sorted(classes.items(), key=lambda kv: -int(kv[1] or 0))[:v.MOST_ERROR_CLASSES]:
            if not v.is_error_class(name):
                raise UsageError(f"areas[{i}].metrics.error_classes: {str(name)[:60]!r} is not a class name")
            out.rows.append(Row(key, v.ERROR_CLASS_METRIC, _count(value, f"areas[{i}].error_classes"), dim=name))
    unmapped = report.get("unmapped") or {}
    if unmapped.get("requests") is not None:
        out.rows.append(Row(v.UNMAPPED, v.REQUESTS, _count(unmapped["requests"], "unmapped.requests")))
    out.counted = Counted(
        at=at, whole=report.get("complete") is not False, definitions=_definitions(report.get("definitions") or {}),
        counted_from=tuple(sorted({s for s in report.get("source") or [] if v.COUNTED_FROM.fullmatch(s)})),
        areas_version=report.get("areas_version") or "")
    return out


def _split(key: str, totals: dict, by_actor: dict, where: str) -> list[Row]:
    """The parts of `totals` that are people's and agents'. What the two leave over is nobody's in particular; more
    than the total is a mistake."""
    out = []
    for metric in v.SPLIT_METRICS:
        parts = {a: n for a in v.ACTORS if (n := (by_actor.get(a) or {}).get(metric)) is not None}
        if not parts:
            continue
        total = totals.get(metric)
        if total is None:
            raise UsageError(f"{where} splits {metric}, so metrics.{metric} is needed too: the total")
        # A person counted on both sides is one person in the total, so only a sum's parts add up.
        if (sum(parts.values()) if v.adds_up(metric) else max(parts.values())) > total:
            raise UsageError(f"{where}: {metric} is more than the area's total")
        out += [Row(key, metric, _count(n, f"{where}.{a}.{metric}"), actor=a) for a, n in parts.items()]
    return out


def _items(key: str, items: list[dict], where: str) -> list[Row]:
    """The counts of each item of area `key`. A count left out is not reported, never zero."""
    if len(items) > v.MOST_ITEMS:
        raise UsageError(f"{where} names at most {v.MOST_ITEMS}")
    out, seen = [], set()
    for i, item in enumerate(items):
        name = item.get("key")
        if not v.is_item_key(name):
            raise UsageError(f"{where}[{i}].key is kebab-case, at most {v.KEY_MAX} characters and "
                             f"{v.ITEM_KEY_DIGITS} digits: a name from the product's own list, never an id")
        if name in seen:
            raise UsageError(f"{where}[{i}].key {name!r} is named twice")
        seen.add(name)
        rows = [Row(key, metric, _count(item[c], f"{where}[{i}].{c}"), dim=name)
                for metric, c in v.ITEM_METRICS.items() if item.get(c) is not None]
        if not rows:
            raise UsageError(f"{where}[{i}] has no count: give {', '.join(v.ITEM_COUNTS)}, or leave the item out")
        out += rows
    return out


def _definitions(raw: dict) -> dict:
    """What the product says each metric counts: {metric: {version, means}}."""
    out = {}
    for metric, said in raw.items():
        if metric not in v.PAYLOAD_METRICS:
            raise UsageError(f"definitions names only {', '.join(v.PAYLOAD_METRICS)}")
        if not v.MEANING.fullmatch(said["means"]):
            raise UsageError(f"definitions.{metric}.means is one line of at most 300 characters, with no address")
        out[metric] = {"version": said["version"], "means": said["means"].strip()}
    return out


def _count(value, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= v.MAX_VALUE:
        raise UsageError(f"{where} is a non-negative int")
    return value


def ingest(product: Product, report: dict, *, via: str = "", now=None) -> Checked:
    """Check a product's report and store it. One with no number for an area canopy holds changes nothing: it would
    empty the week."""
    got = check_week_report(product, report, now=now)
    if all(r.area == v.UNMAPPED for r in got.rows):
        got.rows = []
    stored = store(product, got.week_start, AreaWeek.PRODUCT, got.rows, counted=replace(got.counted, via=via), now=now)
    got.complete = stored.complete if stored is not None else None
    return got


# ---- reading -------------------------------------------------------------------------------------------------

@dataclass
class AreaSeries:
    """One area's numbers, per week (oldest first) and metric; error classes per week by name; items per week by key,
    each with the counts reported of it; `by_actor` the parts of the numbers that are people's and agents', where split."""

    values: dict[str, list[int | None]] = field(default_factory=dict)
    by_actor: dict[str, dict[str, list[int | None]]] = field(default_factory=dict)
    error_classes: list[dict[str, int]] = field(default_factory=list)
    items: list[dict[str, dict[str, int]]] = field(default_factory=list)
    sources: set[str] = field(default_factory=set)


def series(products: list[Product], mondays: list[dt.date]) -> dict[tuple[str, str], AreaSeries]:
    """{(product slug, area key): AreaSeries} over `mondays`, one read. A metric a week did not report is None. Where
    canopy and the product both report one, the product's own number wins (it measures itself), with its own split."""
    out: dict[tuple[str, str], AreaSeries] = {}
    if not products or not mondays:
        return out
    index = {m: i for i, m in enumerate(mondays)}
    slugs = {p.pk: p.slug for p in products}
    got: dict = defaultdict(dict)
    rows = (AreaWeek.objects.filter(product_id__in=list(slugs), week_start__in=mondays)
            .values_list("product_id", "area_key", "week_start", "metric", "dim", "actor", "value", "source"))
    for pid, key, week, metric, dim, actor, value, source in rows:
        got[(slugs[pid], key, week, metric, dim)].setdefault(source, {})[actor] = value
    for (slug, key, week, metric, dim), by_source in got.items():
        source = AreaWeek.PRODUCT if AreaWeek.PRODUCT in by_source else AreaWeek.CANOPY
        parts = by_source[source]
        value = parts.pop(v.EVERYONE)
        s = out.setdefault((slug, key), AreaSeries(error_classes=[{} for _ in mondays],
                                                 items=[{} for _ in mondays]))
        s.sources.add(source)
        i = index[week]
        if metric == v.ERROR_CLASS_METRIC:
            s.error_classes[i][dim] = value
        elif metric in v.ITEM_METRICS:
            s.items[i].setdefault(dim, {})[v.ITEM_METRICS[metric]] = value
        else:
            s.values.setdefault(metric, [None] * len(mondays))[i] = value
            for actor, n in parts.items():
                s.by_actor.setdefault(actor, {}).setdefault(metric, [None] * len(mondays))[i] = n
    return out


def reports(slugs, mondays) -> dict[tuple[str, dt.date], AreaReport]:
    """{(product slug, Monday): the newest record of that week being counted}, the product's own before canopy's."""
    out: dict[tuple[str, dt.date], AreaReport] = {}
    for r in (AreaReport.objects.filter(product__slug__in=sorted(slugs), week_start__in=sorted(mondays))
              .select_related("product").order_by("pk")):
        held = out.get((r.product.slug, r.week_start))
        if held is None or held.source == r.source or r.source == AreaWeek.PRODUCT:
            out[(r.product.slug, r.week_start)] = r
    return out


def report_out(week: dt.date, report: AreaReport | None, *, counted: bool, now=None) -> dict:
    """One week as `AreaReportOut`: how whole it is, when and from what it was counted. `counted`: whether canopy holds
    any number of it (one with no record is whole once it is over)."""
    if report is None:
        over = week_ends(week) <= (now or timezone.now())
        return {"week_start": week, "state": NONE if not counted else COMPLETE if over else PARTIAL}
    return {"week_start": week, "state": COMPLETE if report.complete else PARTIAL, "source": report.source,
            "counted_at": report.counted_at, "received_at": report.received_at, "counted_from": report.counted_from,
            "areas_version": report.areas_version,
            "versions": {m: report.version(m) for m in sorted(report.definitions)}}


def metrics_out(newest: AreaReport | None) -> list[dict]:
    """Every metric as `AreaMetricOut`: what it counts (the product's own words in its `newest` report, or the general
    meaning), and whether its numbers may be added up."""
    said = newest.definitions if newest is not None else {}
    return [{"metric": m, "kind": v.KIND[m], "adds_up": v.adds_up(m), "better": v.BETTER[m],
             "means": (said.get(m) or {}).get("means") or v.MEANS[m],
             "version": newest.version(m) if newest is not None else 0} for m in v.PAYLOAD_METRICS]


def _split_of_week(s: AreaSeries | None, i: int) -> dict[str, dict[str, int]]:
    """Week `i`'s numbers by whose they are, leaving out an actor with none."""
    out = {}
    for actor, by_metric in (s.by_actor if s is not None else {}).items():
        numbers = {metric: vals[i] for metric, vals in by_metric.items() if vals[i] is not None}
        if numbers:
            out[actor] = numbers
    return out


def product_usage(p: Product, weeks: int, *, now=None) -> dict:
    """The last `weeks` (1-`MAX_WEEKS`) Monday weeks of `p`'s area numbers, oldest first, the shape of
    `ProductUsageOut`: every live area (and any area or `_unmapped` row a week holds), each week's metrics, their split,
    error classes and items; what each metric counts; and how each week was counted."""
    n = max(1, min(int(weeks), MAX_WEEKS))
    this = last_complete_week(now) + dt.timedelta(weeks=1)
    mondays = [this - dt.timedelta(weeks=i) for i in range(n - 1, -1, -1)]
    got = series([p], mondays)
    held = reports({p.slug}, mondays)
    counted = {m for s in got.values() for vals in s.values.values() for m, x in zip(mondays, vals, strict=True)
               if x is not None}
    areas = {a.key: a for a in p.areas.all()}
    out = []
    for key in sorted({k for (_, k) in got} | {k for k, a in areas.items() if a.status != ProductArea.RETIRED}):
        s = got.get((p.slug, key))
        a = areas.get(key)
        out.append({"key": key, "name": a.name if a else ("Unmapped" if key == v.UNMAPPED else key),
                    "status": a.status if a else ("unmapped" if key == v.UNMAPPED else "unknown"),
                    "kind": a.kind if a else "",
                    "weeks": [{"week_start": m,
                               "metrics": {k: vals[i] for k, vals in (s.values.items() if s else ()) if
                                           vals[i] is not None},
                               "by_actor": _split_of_week(s, i),
                               "error_classes": s.error_classes[i] if s else {},
                               "items": s.items[i] if s else {}} for i, m in enumerate(mondays)]})
    return {"product": p.slug, "workspace": p.workspace_id, "weeks": mondays, "areas": out,
            "metrics": metrics_out(next((held[(p.slug, m)] for m in reversed(mondays) if (p.slug, m) in held), None)),
            "reports": [report_out(m, held.get((p.slug, m)), counted=m in counted, now=now) for m in mondays]}

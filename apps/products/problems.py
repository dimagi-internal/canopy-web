"""A product's problems, as canopy keeps them: what its error reports become. `docs/architecture/product-problems.md`.

A product (canopy's own code included) groups its errors and sends a summary every few minutes
(`canopy_sdk.errors`). canopy keeps ONE ROW PER PROBLEM (`ProductProblem`): the class of the error and the product's own
file and function it happened in, counted. No error is stored on its own, and nothing an error said ever arrives:
`canopy_sdk.errors.check_report` is the closed list of fields, refused whole otherwise.

This module only stores and reads. What a new, returned or silent problem leads to is `problem_work`'s, the way in for
everyone else; nothing here imports it.

SILENCE IS A STATE. A product that reported and then stops is `stopped`, shown so and kept as a problem of its own
(`SILENCE`). One that never reported is `never`, not healthy either. So is a part of it (`parts_of`: its website, its
background worker) that stops while the rest still reports. An installed copy (`wire.INSTALLED`) is not a part: people
close their laptops, so what it says never makes the product alive, and its silence says nothing.

LOCKS. `record`, `open_silence` and `set_status` lock the product's feed, then its problems, so reports of one product are counted one
at a time and never undo a decision made in between. Neither touches an investigation: `problem_work` locks the
investigation first and the problem after it, so the two orders cannot meet.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import logging
import time
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field

from canopy_sdk import errors as wire
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from . import vocabulary as v
from .models import ErrorFeed, Product, ProductArea, ProductProblem

logger = logging.getLogger(__name__)

NEVER, REPORTING, STOPPED = "never", "reporting", "stopped"
#: Without a report for this long, a product has stopped. The client never waits as long between two tries.
SILENT_AFTER = dt.timedelta(seconds=wire.SILENT_AFTER_SECONDS)
#: Daily counts kept: the longest stretch of weeks Pulse shows, with the weeks before it they are judged by.
DAYS_KEPT = 30 * 7
#: Of those, the ones the problems page is given.
DAYS_SHOWN = 30
#: An ignored problem is work again past this many in a day, and this many times its usual day.
JUMP_LEAST, JUMP_TIMES = 100, 10
JUMP_LOOKBACK = 14
#: How long after a problem is ignored its rate is not judged: the day it was ignored on may be the bad one.
JUMP_QUIET = dt.timedelta(days=1)
#: How long a fix that is not live yet is waited for. After it, the error counts as having come back: either the fix
#: was never released, or it was already live and did not hold.
RELEASE_WAIT = dt.timedelta(days=7)
#: Problems kept per product. Past it, room for a new one is made by forgetting the oldest fixed ones.
MOST_PROBLEMS = 2000
FORGET_FIXED_AFTER = dt.timedelta(days=DAYS_KEPT)
#: A report's times are clamped to this: a product's clock is its own.
OLDEST = dt.timedelta(days=2)
#: Remembered per feed: the latest reports (one sent again is not counted again) and releases.
RECENT_REPORTS, RECENT_RELEASES = 200, 100
SILENCE_FINGERPRINT = "silence"

_started = time.monotonic()


class ReportRefused(ValueError):
    """The report cannot be stored; the message says why and quotes nothing from it."""


@dataclass
class Taken:
    """What a report did."""

    stored: int = 0
    test: bool = False
    again: bool = False                                   # this report was already counted
    not_kept: int = 0                                     # new problems there was no room for
    work: list[ProductProblem] = field(default_factory=list)
    #: The silences this report ends.
    heard: list[ProductProblem] = field(default_factory=list)

    def out(self, product_slug: str) -> dict:
        """As the routes answer (`schemas.ErrorReportOut`)."""
        return {"product": product_slug, "stored": self.stored, "test": self.test, "again": self.again,
                "not_kept": self.not_kept}


def fingerprint(kind: str, file: str, function: str) -> str:
    return hashlib.sha256(f"{kind}|{file}|{function}".encode()).hexdigest()


# ---- whether it is reporting -----------------------------------------------------


def state_of(feed: ErrorFeed | None, now: dt.datetime | None = None) -> str:
    if feed is None or feed.last_report_at is None:
        return NEVER
    return STOPPED if (now or timezone.now()) - feed.last_report_at > SILENT_AFTER else REPORTING


def parts_of(feed: ErrorFeed | None, now: dt.datetime | None = None) -> list[dict]:
    """Each part of the product that has said which it is, whether it still reports, and when it last did. After the
    whole product was away, a part has as long as anyone to be heard from again."""
    if feed is None:
        return []
    now = now or timezone.now()
    all_stopped = state_of(feed, now) == STOPPED
    out = []
    for source, at in sorted(feed.parts.items()):
        last = dt.datetime.fromisoformat(at)
        waited_since = max(last, feed.resumed_at or last)
        stopped = all_stopped or now - waited_since > SILENT_AFTER
        out.append({"source": source, "state": STOPPED if stopped else REPORTING, "last_report_at": last})
    return out


def _utc_day(at: dt.datetime) -> dt.date:
    return at.astimezone(dt.UTC).date()


def _latest_days(days, now: dt.datetime, most: int) -> list[str]:
    """Of `days` (ISO dates), those of the last `most`, oldest first."""
    oldest = (_utc_day(now) - dt.timedelta(days=most)).isoformat()
    return sorted(d for d in days if d > oldest)


def shown_quiet_days(feed: ErrorFeed | None, now: dt.datetime | None = None) -> list[str]:
    return _latest_days(feed.quiet_days, now or timezone.now(), DAYS_SHOWN) if feed is not None else []


def shown_days(row: ProductProblem, now: dt.datetime | None = None) -> dict[str, int]:
    return {d: row.days[d] for d in _latest_days(row.days, now or timezone.now(), DAYS_SHOWN)}


# ---- since a release ---------------------------------------------------------------


#: The shortest start of a release's name that is taken for it: a short commit id.
SHORTEST_RELEASE = 7


def release_heard(feed: ErrorFeed | None, named: str) -> tuple[str, dt.datetime] | None:
    """The release `named` (whole, or the start of exactly one), and when it was first heard from; None when canopy has
    not heard from it."""
    known = feed.releases if feed is not None else {}
    fits = [named] if named in known else [r for r in known if len(named) >= SHORTEST_RELEASE and r.startswith(named)]
    return (fits[0], dt.datetime.fromisoformat(known[fits[0]])) if len(fits) == 1 else None


def is_new_since(row: ProductProblem, feed: ErrorFeed, release: str, heard: dt.datetime) -> bool:
    """A problem `release` or a later one brought. The release it was first seen in says so where the product names it: two
    run side by side while one replaces the other, and a report comes minutes after what it tells, so an old release's
    error may arrive late and a new one's have happened before canopy heard from it. Else its time does."""
    if not row.first_release:
        return row.first_seen_at >= heard
    first = feed.releases.get(row.first_release)              # forgotten: older than all those kept
    return row.first_release == release or first is not None and dt.datetime.fromisoformat(first) > heard


def seen_since(product: Product, feed: ErrorFeed, release: str, heard: dt.datetime) -> list[ProductProblem]:
    """Every problem that happened since `release` was first heard from, whatever its status: the new ones first."""
    rows = list(ProductProblem.objects.filter(product=product).filter(Q(last_seen_at__gte=heard) | Q(last_release=release))
                .select_related("investigation__agent"))
    return sorted(rows, key=lambda row: not is_new_since(row, feed, release, heard))


# ---- counting a report -----------------------------------------------------------


def record(product: Product, raw, *, outdated: bool = False, now: dt.datetime | None = None) -> Taken:
    """Count one report. ReportRefused when it is not one. `outdated`: it comes from an installed copy known not to run
    the current release, so a fixed problem in it is only counted: the fix has not reached that copy."""
    now = now or timezone.now()
    try:
        report = wire.check_report(raw)
    except ValueError as e:
        raise ReportRefused(str(e)) from e
    if report["product"] != product.slug:
        raise ReportRefused("the report names another product")
    with transaction.atomic():
        ErrorFeed.objects.get_or_create(product=product)
        feed = ErrorFeed.objects.select_for_update().get(product=product)
        taken = _record(feed, product, report, outdated, now)
        feed.save()
    if taken.not_kept:
        logger.warning("product %s holds %s problems: %s new ones were not kept", product.slug, MOST_PROBLEMS,
                       taken.not_kept)
    return taken


def _record(feed: ErrorFeed, product: Product, report: dict, outdated: bool, now: dt.datetime) -> Taken:
    if report["report_id"] in feed.recent_reports:
        return Taken(again=True)
    feed.recent_reports = [*feed.recent_reports, report["report_id"]][-RECENT_REPORTS:]
    found = [p for p in report["problems"] if p["type"] != wire.TEST_ERROR]
    taken = Taken(test=len(found) < len(report["problems"]))
    if taken.test:
        feed.last_test_at = now
        if not found:
            return taken                                  # trying the connection is not the product running
    _know(feed, [report["release"]], now)
    if report["source"] != wire.INSTALLED:
        _hear(feed, report, now)
        taken.heard = list(ProductProblem.objects.filter(
            product=product, kind=ProductProblem.SILENCE, status=ProductProblem.OPEN,
            fingerprint__in={_silence_key(""), _silence_key(report["source"])}))
    if found:
        _count(product, found, _Report(report, feed, _area_code(product), outdated, now), taken)
    return taken


def _hear(feed: ErrorFeed, report: dict, now: dt.datetime) -> None:
    """The product, and the part of it that sent this, is alive and runs this release."""
    source, release = report["source"], report["release"]
    feed.quiet_days = _quiet_days(feed, source, now)
    if state_of(feed, now) == STOPPED:
        feed.resumed_at = now
    feed.first_report_at = feed.first_report_at or now
    feed.last_report_at = now
    if source:
        feed.parts = {**feed.parts, source: now.isoformat()}
    if release:
        feed.release = release


def _know(feed: ErrorFeed, releases: Iterable[str], now: dt.datetime) -> None:
    """These releases exist by now (`ErrorFeed.releases`)."""
    new = {release: now.isoformat() for release in releases if release and release not in feed.releases}
    if new:
        newest = sorted({**feed.releases, **new}.items(), key=lambda known: known[1])
        feed.releases = dict(newest[-RECENT_RELEASES:])


def _quiet_days(feed: ErrorFeed, source: str, now: dt.datetime) -> list[str]:
    """The feed's quiet days, with those between its last report and this one when it, or the part of it reporting now,
    had stopped in between."""
    days = set(feed.quiet_days)
    before = dt.datetime.fromisoformat(feed.parts[source]) if source in feed.parts else feed.last_report_at
    if before and now - before > SILENT_AFTER:
        today = _utc_day(now)
        span = min((today - _utc_day(before)).days, DAYS_KEPT)
        days |= {(today - dt.timedelta(days=i)).isoformat() for i in range(span + 1)}
    return _latest_days(days, now, DAYS_KEPT)


@dataclass(frozen=True)
class _Report:
    """What every problem of one report is counted with."""

    said: dict
    feed: ErrorFeed
    area_code: dict[str, list[str]]
    outdated: bool
    now: dt.datetime

    @property
    def release(self) -> str:
        return self.said["release"]


def _count(product: Product, found: list[dict], report: _Report, taken: Taken) -> None:
    by_key = {fingerprint(p["type"], p["file"], p["function"]): p for p in found}
    held = {row.fingerprint: row for row in ProductProblem.objects.select_for_update().filter(
        product=product, fingerprint__in=by_key).order_by("pk")}
    room = _room_for(product, len(by_key.keys() - held.keys()))
    for given in found:
        key = fingerprint(given["type"], given["file"], given["function"])
        row, is_new = held.get(key), key not in held
        if is_new:
            if room <= 0:
                taken.not_kept += 1
                continue
            room -= 1
            row = held[key] = ProductProblem(product=product, fingerprint=key, type=given["type"], file=given["file"],
                                             function=given["function"], first_release=report.release)
        last = _add(row, given, report)
        if (is_new or _is_work_again(row, last, report)) and row not in taken.work:
            taken.work.append(row)
        row.save()
        taken.stored += 1


def _room_for(product: Product, new: int) -> int:
    """How many new problems may be kept, after forgetting the oldest fixed ones to make room for `new`."""
    if not new:
        return 0
    rows = ProductProblem.objects.filter(product=product)
    room = MOST_PROBLEMS - rows.count()
    if room < new:
        oldest = rows.filter(status=ProductProblem.FIXED, kind=ProductProblem.ERROR).order_by("last_seen_at")
        room += rows.filter(pk__in=list(oldest.values_list("pk", flat=True)[:new - room])).delete()[1].get(
            ProductProblem._meta.label, 0)
    return room


def _add(row: ProductProblem, given: dict, report: _Report) -> dt.datetime:
    """Add one line of the report to its problem (the counts always, the details when it is the latest time); when it
    last happened, by canopy's clock."""
    now = report.now
    last = max(min(given["last_at"], now), now - OLDEST)
    first = max(min(given["first_at"], last), now - OLDEST)
    row.first_seen_at = row.first_seen_at or first
    row.count += given["count"]
    day = _utc_day(last).isoformat()
    days = {**row.days, day: row.days.get(day, 0) + given["count"]}
    row.days = {d: days[d] for d in _latest_days(days, now, DAYS_KEPT)}
    if row.last_seen_at is None or last >= row.last_seen_at:
        row.last_seen_at, row.line, row.frames = last, given["line"], given["frames"]
        row.request_id, row.source = given["request_id"], report.said["source"]
        row.last_release = report.release or row.last_release
    row.area_key = given["area"] if given["area"] in report.area_code else _area_of(report.area_code, given)
    return last


def _is_work_again(row: ProductProblem, last: dt.datetime, report: _Report) -> bool:
    """Open `row` again if this report shows its fix did not hold, or that it is no longer the thing that was ignored."""
    if row.status == ProductProblem.FIXED and _fix_did_not_hold(row, last, report):
        row.why, row.returns = ProductProblem.RETURNED, row.returns + 1
    elif row.status == ProductProblem.IGNORED and _jumped(row, report.now):
        row.why = ProductProblem.JUMPED
    else:
        return False
    row.status, row.fixed_after_release = ProductProblem.OPEN, ""
    return True


def _fix_did_not_hold(row: ProductProblem, last: dt.datetime, report: _Report) -> bool:
    if report.outdated or (row.decided_at and last <= row.decided_at):
        return False                                      # the fix is not there, or it happened before the fix
    if not row.fixed_after_release or report.now - row.decided_at > RELEASE_WAIT:
        return True
    if report.release == row.fixed_after_release:
        return False
    # Several releases run at once while one replaces another: any already heard from when the fix was made lacks it.
    first_heard = report.feed.releases.get(report.release)
    return first_heard is None or dt.datetime.fromisoformat(first_heard) > row.decided_at


def _jumped(row: ProductProblem, now: dt.datetime) -> bool:
    if row.decided_at and now - row.decided_at < JUMP_QUIET:
        return False
    today = _utc_day(now)
    since = max(today - dt.timedelta(days=JUMP_LOOKBACK), _utc_day(row.first_seen_at))
    before = [row.days.get((since + dt.timedelta(days=i)).isoformat(), 0) for i in range((today - since).days)]
    usual = sum(before) / len(before) if before else 0
    return row.days.get(today.isoformat(), 0) > max(JUMP_LEAST, JUMP_TIMES * usual)


def _area_code(product: Product) -> dict[str, list[str]]:
    """{each live area of the product: what its `code` claims}."""
    return {a.key: list((a.matchers or {}).get("code") or [])
            for a in ProductArea.objects.filter(product=product).exclude(status=ProductArea.RETIRED)}


def _area_of(area_code: dict[str, list[str]], given: dict) -> str:
    """The area whose `code` names the file most closely; when none does, the nearest caller's."""
    nearest_first = [given["file"], *(f["file"] for f in reversed(given["frames"]))]
    for file in dict.fromkeys(nearest_first):
        claims = [(len(p), key) for key, patterns in area_code.items() for p in patterns if v.path_matches(p, file)]
        if claims:
            return max(claims)[1]
    return ""


# ---- silence ---------------------------------------------------------------------


def _silence_key(source: str) -> str:
    return f"{SILENCE_FINGERPRINT}:{source}" if source else SILENCE_FINGERPRINT


def silences(now: dt.datetime | None = None) -> Iterator[tuple[Product, str]]:
    """Every product that has stopped reporting (and ""), and every part that has while the rest of its product reports.
    None until canopy itself has been up as long: while canopy was away, nobody's reports arrived."""
    if time.monotonic() - _started < SILENT_AFTER.total_seconds():
        return
    now = now or timezone.now()
    for feed in ErrorFeed.objects.filter(last_report_at__isnull=False).select_related("product"):
        for source in _silent_sources(feed, now):
            yield feed.product, source


def _silent_sources(feed: ErrorFeed, now: dt.datetime) -> list[str]:
    if state_of(feed, now) == STOPPED:
        return [""]
    return [part["source"] for part in parts_of(feed, now) if part["state"] == STOPPED]


def open_silence(product: Product, source: str, now: dt.datetime | None = None) -> ProductProblem | None:
    """The problem that says `product` (or its part `source`) stopped, opened; None when it is open or ignored already,
    or a report arrived meanwhile."""
    now = now or timezone.now()
    with transaction.atomic():
        feed = ErrorFeed.objects.select_for_update().get(product=product)
        if source not in _silent_sources(feed, now):
            return None
        last = dt.datetime.fromisoformat(feed.parts[source]) if source else feed.last_report_at
        row = ProductProblem.objects.select_for_update().filter(product=product, fingerprint=_silence_key(source)).first()
        if row is None:
            row = ProductProblem(product=product, kind=ProductProblem.SILENCE, fingerprint=_silence_key(source),
                                 source=source, first_seen_at=last)
        elif row.status != ProductProblem.FIXED:
            return None
        else:
            row.why, row.returns = ProductProblem.RETURNED, row.returns + 1
        row.status, row.last_seen_at, row.last_release = ProductProblem.OPEN, last, feed.release
        row.count += 1
        row.save()
    return row


# ---- deciding, forgetting --------------------------------------------------------


def set_status(row: ProductProblem, status: str, *, by=None, note: str = "", next_release: bool = False,
               running: Iterable[str] = (), now: dt.datetime | None = None) -> tuple[ProductProblem, str]:
    """The problem as `status`, and the status it had. `next_release`: it is fixed in code no release out there has yet
    (those canopy has heard from, and `running`), so they are only counted. ValueError when the product does not say
    which release it runs."""
    now = now or timezone.now()
    with transaction.atomic():
        release = ""
        if status == ProductProblem.FIXED and next_release:
            feed, _ = ErrorFeed.objects.select_for_update().get_or_create(product_id=row.product_id)
            release = row.last_release if row.source == wire.INSTALLED else feed.release or row.last_release
            if not release:
                raise ValueError("the product does not say which release it runs, so canopy cannot wait for the next "
                                 "one: mark it fixed once the fix is live")
            _know(feed, running, now)
            feed.save(update_fields=["releases"])
        row = (ProductProblem.objects.select_for_update(of=("self",)).select_related("product", "investigation")
               .get(pk=row.pk))
        was = row.status
        row.status, row.fixed_after_release = status, release
        row.decided_at, row.decided_note = now, (note or "")[:2000]
        row.decided_by = by if getattr(by, "is_authenticated", False) else None
        row.save(update_fields=["status", "fixed_after_release", "decided_at", "decided_note", "decided_by"])
    return row, was


def forget_old(now: dt.datetime | None = None) -> int:
    now = now or timezone.now()
    gone, _ = ProductProblem.objects.filter(status=ProductProblem.FIXED,
                                            last_seen_at__lt=now - FORGET_FIXED_AFTER).delete()
    return gone

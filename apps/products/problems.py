"""A product's problems: what its error reports become. `docs/architecture/product-problems.md`.

A product (canopy's own code included) groups its errors and sends a summary every few minutes
(`canopy_sdk.errors`). canopy keeps ONE ROW PER PROBLEM (`ProductProblem`): the class of the error and the product's own
file and function it happened in, counted. No error is stored on its own, and nothing an error said ever arrives:
`canopy_sdk.errors.check_report` is the closed list of fields, refused whole otherwise.

What makes work, once each (`problem_work.start`):
  new       a problem canopy has not seen;
  returned  one marked fixed that happened again, unless it was fixed in code the reporting release does not run yet;
  jumped    an ignored one that happens far more often than its usual day.
Everything else only counts.

SILENCE IS A STATE. A product that reported and then stops is `stopped`, shown so and given to its agent as a problem of
its own (`SILENCE`), closed by its next report. One that never reported is `never`, not healthy either. So is a part of
it (`parts_of`: its website, its background worker) that stops while the rest still reports.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import logging
import time
from dataclasses import dataclass, field

from canopy_sdk import errors as wire
from django.db import transaction
from django.utils import timezone

from . import vocabulary as v
from .models import ErrorFeed, Product, ProductArea, ProductProblem

logger = logging.getLogger(__name__)

NEVER, REPORTING, STOPPED = "never", "reporting", "stopped"
#: Without a report for this long, a product has stopped: six of the client's intervals, so a deploy is not silence.
SILENT_AFTER = dt.timedelta(seconds=6 * wire.INTERVAL_SECONDS)
#: Daily counts kept: the longest stretch of weeks Pulse shows, with the weeks before it they are judged by.
DAYS_KEPT = 30 * 7
#: Of those, the ones the problems page is given.
DAYS_SHOWN = 30
#: An ignored problem is work again past this many in a day, and this many times its usual day.
JUMP_LEAST, JUMP_TIMES = 100, 10
JUMP_LOOKBACK = 14
#: How long after a problem is ignored its rate is not judged: the day it was ignored on may be the bad one.
JUMP_QUIET = dt.timedelta(days=1)
#: Problems kept per product: past this a new one is refused (and said so), and fixed ones are forgotten first.
MOST_PROBLEMS = 2000
FORGET_FIXED_AFTER = dt.timedelta(days=DAYS_KEPT)
#: A report's times are clamped to this: a product's clock is its own.
OLDEST = dt.timedelta(days=2)
RECENT_REPORTS = 200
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
    full: int = 0                                         # problems not kept: the product has too many
    work: list[ProductProblem] = field(default_factory=list)


def fingerprint(kind: str, file: str, function: str) -> str:
    return hashlib.sha256(f"{kind}|{file}|{function}".encode()).hexdigest()


def state_of(feed: ErrorFeed | None, now: dt.datetime | None = None) -> str:
    if feed is None or feed.last_report_at is None:
        return NEVER
    return STOPPED if (now or timezone.now()) - feed.last_report_at > SILENT_AFTER else REPORTING


def parts_of(feed: ErrorFeed | None, now: dt.datetime | None = None) -> list[dict]:
    """Each part of the product that has said which it is, whether it still reports, and when it last did. After the
    whole product was away, a part has as long as anyone to be heard from again."""
    now, out = now or timezone.now(), []
    for source, at in sorted((feed.parts if feed is not None else {}).items()):
        last = dt.datetime.fromisoformat(at)
        gone = now - max(last, feed.resumed_at or last) > SILENT_AFTER or state_of(feed, now) == STOPPED
        out.append({"source": source, "state": STOPPED if gone else REPORTING, "last_report_at": last})
    return out


# ---- in --------------------------------------------------------------------------


def ingest(product: Product, raw, *, now: dt.datetime | None = None) -> Taken:
    """Count one report and start whatever work it makes. ReportRefused when it is not one."""
    from . import problem_work  # noqa: PLC0415 — it reads this module's states

    now = now or timezone.now()
    try:
        report = wire.check_report(raw)
    except ValueError as e:
        raise ReportRefused(str(e)) from e
    if report["product"] != product.slug:
        raise ReportRefused("the report names another product")
    with transaction.atomic():
        got = _count(product, report, now)
    if got.full:
        logger.warning("product %s has %s problems: %s new ones were not kept", product.slug, MOST_PROBLEMS, got.full)
    if got.work:
        problem_work.start(product, got.work, now=now)
    return got


def _count(product: Product, report: dict, now: dt.datetime) -> Taken:
    ErrorFeed.objects.get_or_create(product=product)
    feed = ErrorFeed.objects.select_for_update().get(product=product)   # one report of a product at a time
    got = Taken()
    if report["report_id"] in feed.recent_reports:
        got.again = True
        return got
    feed.recent_reports = [*feed.recent_reports, report["report_id"]][-RECENT_REPORTS:]
    real = [p for p in report["problems"] if p["type"] != wire.TEST_ERROR]
    if len(real) < len(report["problems"]):
        got.test, feed.last_test_at = True, now
    if real or not got.test:
        feed.first_report_at = feed.first_report_at or now
        source = report["source"]
        feed.quiet_days = _quiet_days(feed, source, now)
        if state_of(feed, now) == STOPPED:
            feed.resumed_at = now
        feed.last_report_at = now
        if source:
            feed.parts = {**feed.parts, source: now.isoformat()}
        feed.release = report["release"] or feed.release
        _speaks_again(product, source, now)
    feed.save()
    if not real:
        return got
    areas = _areas(product)
    held = {p.fingerprint: p for p in ProductProblem.objects.filter(
        product=product, fingerprint__in=[fingerprint(p["type"], p["file"], p["function"]) for p in real])}
    room = MOST_PROBLEMS - ProductProblem.objects.filter(product=product).count()
    for given in real:
        fp = fingerprint(given["type"], given["file"], given["function"])
        row = held.get(fp)
        if row is None and room <= 0:
            got.full += 1
            continue
        if row is None:
            room -= 1
        row, work = _add(product, row, fp, given, report, areas, now)
        held[fp] = row
        got.stored += 1
        if work and row not in got.work:
            got.work.append(row)
    return got


def _quiet_days(feed: ErrorFeed, source: str, now: dt.datetime) -> list[str]:
    """The feed's quiet days, with those between its last report and this one when it, or the part of it reporting now,
    had stopped in between."""
    oldest, days = (now - dt.timedelta(days=DAYS_KEPT)).date().isoformat(), set(feed.quiet_days)
    before = dt.datetime.fromisoformat(feed.parts[source]) if source in feed.parts else feed.last_report_at
    if before and now - before > SILENT_AFTER:
        first, last = (at.astimezone(dt.timezone.utc).date() for at in (before, now))
        span = min((last - first).days, DAYS_KEPT)
        days |= {(last - dt.timedelta(days=i)).isoformat() for i in range(span + 1)}
    return sorted(d for d in days if d > oldest)


def shown_quiet_days(feed: ErrorFeed | None, now: dt.datetime | None = None) -> list[str]:
    oldest = ((now or timezone.now()) - dt.timedelta(days=DAYS_SHOWN)).date().isoformat()
    return [d for d in feed.quiet_days if d > oldest] if feed is not None else []


def shown_days(row: ProductProblem, now: dt.datetime | None = None) -> dict[str, int]:
    return _trimmed(row.days, now or timezone.now(), DAYS_SHOWN)


def _add(product, row, fp, given, report, areas, now) -> tuple[ProductProblem, bool]:
    release = report["release"]
    last = max(min(given["last_at"], now), now - OLDEST)
    first = max(min(given["first_at"], last), now - OLDEST)
    new = row is None
    if new:
        row = ProductProblem(product=product, fingerprint=fp, type=given["type"], file=given["file"],
                             function=given["function"], first_seen_at=first, last_seen_at=last, first_release=release)
    row.count += given["count"]
    day = last.astimezone(dt.timezone.utc).date().isoformat()
    row.days = _trimmed({**row.days, day: row.days.get(day, 0) + given["count"]}, now)
    if new or last >= row.last_seen_at:
        row.last_seen_at, row.line, row.frames = last, given["line"], given["frames"]
        row.request_id, row.last_release = given["request_id"], release or row.last_release
        row.source = report["source"]
    row.area_key = given["area"] if given["area"] in areas else _area_of(areas, given)
    work = new or _is_work_again(row, last, release, now)
    row.save()
    return row, work


def _is_work_again(row: ProductProblem, last: dt.datetime, release: str, now: dt.datetime) -> bool:
    if row.status == ProductProblem.FIXED:
        if row.decided_at and last <= row.decided_at:
            return False                                  # it happened before it was fixed, and was reported after
        if row.fixed_after_release and release == row.fixed_after_release:
            return False                                  # the fix is not in this release
        row.returns += 1
        row.why = ProductProblem.RETURNED
    elif row.status == ProductProblem.IGNORED and _jumped(row, now):
        row.why = ProductProblem.JUMPED
    else:
        return False
    row.status, row.fixed_after_release = ProductProblem.OPEN, ""
    return True


def _jumped(row: ProductProblem, now: dt.datetime) -> bool:
    if row.decided_at and now - row.decided_at < JUMP_QUIET:
        return False
    today = now.astimezone(dt.timezone.utc).date()
    since = max(today - dt.timedelta(days=JUMP_LOOKBACK), row.first_seen_at.date())
    before = [row.days.get((since + dt.timedelta(days=i)).isoformat(), 0) for i in range((today - since).days)]
    usual = sum(before) / len(before) if before else 0
    return row.days.get(today.isoformat(), 0) > max(JUMP_LEAST, JUMP_TIMES * usual)


def _trimmed(days: dict, now: dt.datetime, kept: int = DAYS_KEPT) -> dict:
    oldest = (now - dt.timedelta(days=kept)).date().isoformat()
    return {d: n for d, n in sorted(days.items()) if d > oldest}


def _areas(product: Product) -> dict[str, list[str]]:
    return {a.key: list((a.matchers or {}).get("code") or [])
            for a in ProductArea.objects.filter(product=product).exclude(status=ProductArea.RETIRED)}


def _area_of(areas: dict[str, list[str]], given: dict) -> str:
    """The area whose `code` names the file most closely; when none does, the nearest caller's."""
    for file in dict.fromkeys([given["file"], *(f["file"] for f in reversed(given["frames"]))]):
        claims = [(len(p), key) for key, patterns in areas.items() for p in patterns if v.matches(p, file)]
        if claims:
            return max(claims)[1]
    return ""


# ---- silence ---------------------------------------------------------------------


def _silence_key(source: str) -> str:
    return f"{SILENCE_FINGERPRINT}:{source}" if source else SILENCE_FINGERPRINT


def _speaks_again(product: Product, source: str, now: dt.datetime) -> None:
    for row in ProductProblem.objects.filter(product=product, kind=ProductProblem.SILENCE, status=ProductProblem.OPEN,
                                             fingerprint__in={_silence_key(""), _silence_key(source)}):
        decide(row, ProductProblem.FIXED, note="It is reporting again.", now=now)


def note_silence(now: dt.datetime | None = None) -> int:
    """Open the silence problem of every product that has stopped reporting, and of every part that has while the rest of
    its product reports. Not before canopy itself has been up as long: while canopy was away, nobody's reports arrived."""
    if time.monotonic() - _started < SILENT_AFTER.total_seconds():
        return 0
    now, opened = now or timezone.now(), 0
    for feed in ErrorFeed.objects.filter(last_report_at__isnull=False).select_related("product"):
        if state_of(feed, now) == STOPPED:
            opened += _note_silent(feed, "", feed.last_report_at, now)
            continue
        for part in parts_of(feed, now):
            if part["state"] == STOPPED:
                opened += _note_silent(feed, part["source"], part["last_report_at"], now)
    return opened


def _note_silent(feed: ErrorFeed, source: str, last: dt.datetime, now: dt.datetime) -> bool:
    from . import problem_work  # noqa: PLC0415 — it reads this module's states

    with transaction.atomic():
        row = (ProductProblem.objects.select_for_update()
               .filter(product=feed.product, fingerprint=_silence_key(source)).first())
        if row is not None and row.status != ProductProblem.FIXED:
            return False
        if row is None:
            row = ProductProblem(product=feed.product, kind=ProductProblem.SILENCE, fingerprint=_silence_key(source),
                                 source=source, first_seen_at=last)
        else:
            row.why, row.returns = ProductProblem.RETURNED, row.returns + 1
        row.status, row.last_seen_at, row.last_release = ProductProblem.OPEN, last, feed.release
        row.count += 1
        row.save()
    problem_work.start(feed.product, [row], now=now)
    return True


def forget_old(now: dt.datetime | None = None) -> int:
    now = now or timezone.now()
    gone, _ = ProductProblem.objects.filter(status=ProductProblem.FIXED,
                                            last_seen_at__lt=now - FORGET_FIXED_AFTER).delete()
    return gone


# ---- what people and agents decide -------------------------------------------------


def decide(row: ProductProblem, status: str, *, by=None, note: str = "", next_release: bool = False,
           now: dt.datetime | None = None) -> ProductProblem:
    """Mark `row` fixed, ignored or open again, and close or start its investigation to match. `next_release`: it is
    fixed in code the running release does not have, so that release is only counted. ValueError when it cannot be."""
    from . import problem_work  # noqa: PLC0415 — it reads this module's states

    now = now or timezone.now()
    release = ""
    if status == ProductProblem.FIXED and next_release:
        feed = ErrorFeed.objects.filter(product_id=row.product_id).first()
        release = (feed.release if feed is not None else "") or row.last_release
        if not release:
            raise ValueError("the product does not say which release it runs, so canopy cannot wait for the next one: "
                             "mark it fixed once the fix is live")
    with transaction.atomic():
        row = ProductProblem.objects.select_for_update(of=("self",)).select_related("product", "investigation").get(pk=row.pk)
        was = row.status
        row.status, row.fixed_after_release = status, release
        row.decided_at, row.decided_note = now, (note or "")[:2000]
        row.decided_by = by if getattr(by, "is_authenticated", False) else None
        row.save()
    if status == ProductProblem.OPEN:
        if was != ProductProblem.OPEN:
            problem_work.start(row.product, [row], now=now)
    else:
        problem_work.close(row, by=by, note=note)
    row.refresh_from_db()
    return row

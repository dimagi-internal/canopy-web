"""How many errors a product's areas had each week, counted from its problems (`ProductProblem.days`).

What Pulse shows and what Brain checks a fix by. A week canopy did not hear all of is not a week with few errors: it is
None (`weeks`), whether the product had not started reporting, stopped for part of it, or the days are no longer kept."""
from __future__ import annotations

import datetime as dt
from collections import Counter, defaultdict
from collections.abc import Collection

from django.utils import timezone

from . import problems
from .models import ErrorFeed, ProductProblem

#: What `vocabulary.ERRORS` counts when it is counted here.
MEANS = "Errors its code had, whether or not a person saw one: what it reports to canopy as problems."
WEEK = dt.timedelta(weeks=1)


def _midnight(day: dt.date) -> dt.datetime:
    return dt.datetime.combine(day, dt.time.min, tzinfo=dt.UTC)


def _heard(feed: ErrorFeed, monday: dt.date, now: dt.datetime) -> bool:
    """Did canopy hear all of this week, so far as it has gone?"""
    if feed.first_report_at is None or feed.first_report_at > _midnight(monday):
        return False
    if monday <= (now - dt.timedelta(days=problems.DAYS_KEPT)).date():
        return False
    until = min(_midnight(monday + WEEK), now)
    if until - feed.last_report_at > problems.SILENT_AFTER:
        return False
    return not any(monday.isoformat() <= day < (monday + WEEK).isoformat() for day in feed.quiet_days)


def weeks(slugs: Collection[str], mondays: Collection[dt.date], *, now: dt.datetime | None = None
          ) -> dict[tuple[str, dt.date], dict[str, Counter]]:
    """{(product, Monday): {area key: how often each class of error happened}} for the weeks canopy heard all of. An
    area missing from a week that is there had no errors in it."""
    now = now or timezone.now()
    feeds = ErrorFeed.objects.filter(product__slug__in=sorted(slugs)).select_related("product")
    out: dict = {(f.product.slug, m): defaultdict(Counter) for f in feeds for m in mondays if _heard(f, m, now)}
    if not out:
        return {}
    rows = (ProductProblem.objects.filter(product__slug__in=sorted({slug for slug, _ in out}),
                                          kind=ProductProblem.ERROR)
            .values_list("product__slug", "area_key", "type", "days"))
    for slug, area, kind, days in rows.iterator():
        for day, n in days.items():
            on = dt.date.fromisoformat(day)
            week = out.get((slug, on - dt.timedelta(days=on.weekday())))
            if week is not None:
                week[area][kind.rpartition(".")[2]] += n
    return out

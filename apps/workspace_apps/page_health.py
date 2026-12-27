"""How an app's live pages are doing: how often each is opened, and where it stops with an error.

* **What is kept** (`AppPageTotal`): for a page, a version and a day, how many times it was opened, and in how many of
  those openings each error happened: the error's type and its line in the page's code. Never who, the error's
  message, its stack, or anything from a record; those can hold what people wrote.
* **What a page says is not believed.** The page is sandboxed code reporting on itself, through the canopy page that
  draws it. Only a type on `TYPES` is kept (any other is "Error"), only a page the app has, only a version it has had,
  only a line the page's code has, and past `MAX_KINDS` different errors a day the rest count together. An app with
  encrypted collections keeps no line either: a page that can read them could spell something out in numbers.
* **Live use only.** A test copy (a draft's or practice), a preview as a visitor and a private link's page report nothing.
* `failing` decides when a release is worth an alert (`alerts_failing.py`), once for each version.
"""
from __future__ import annotations

import datetime as dt
from collections import defaultdict

from django.db import IntegrityError, transaction
from django.db.models import F, Max, Sum
from django.utils import timezone

from apps.common import rate_limit

from . import encrypted_records
from .models import AppInstallation, AppPageTotal, AppVersion

OTHER = "Error"
#: The same list is in `frontend/src/workspaceApps/pageReport.ts`, so that nothing else leaves the browser.
TYPES = frozenset({
    OTHER, "TypeError", "ReferenceError", "RangeError", "SyntaxError", "URIError", "EvalError", "AggregateError",
    "AbortError", "DataCloneError", "InvalidStateError", "NetworkError", "NotAllowedError", "NotFoundError",
    "NotSupportedError", "QuotaExceededError", "SecurityError", "TimeoutError",
})
#: Different errors kept for one version of an app in one day. Past it they count as `OTHER`, with no line.
MAX_KINDS = 40
MAX_LINE = 1_000_000
#: Reports taken from one person, or one visitor's address, an hour.
PER_HOUR, PER_HOUR_VISITOR = 600, 120
KEEP = dt.timedelta(days=90)
SHOWN_DAYS = 30

#: A release is failing when one error stopped at least this many openings of a page, and this share of them,
#: and the share is at least twice what it was before the release. Watched this long after it went live.
MIN_FAILED, MIN_SHARE, WORSE = 3, 0.2, 2.0
WATCHED = dt.timedelta(days=14)


def _page(inst: AppInstallation, slug: str, *, public: bool) -> dict | None:
    return next((p for p in inst.manifest.get("pages", []) if p["slug"] == slug
                 and (not public or p["audience"] == "public")), None)


def _line(inst: AppInstallation, page: dict, number: int, line: int) -> int:
    """`line`, or 0 when it can't be one of this page's, or says too much."""
    if encrypted_records.collections(inst.manifest) or not 0 < line <= MAX_LINE:
        return 0
    if page.get("kind") != "bundle" and inst.live and number == inst.live.number \
            and line > page.get("code", "").count("\n") + 1:
        return 0
    return line


def record(inst: AppInstallation, *, page: str, version: int | None, opened: bool, error: str, line: int,
           who: str, public: bool = False) -> bool:
    """Count one opening of a page, or one error in one. `version` is the one the browser drew (None: the live one).
    False when it was not counted: nothing to tell the page, which could do nothing about it."""
    if rate_limit.over(f"app-page:{inst.pk}:{who}", PER_HOUR_VISITOR if public else PER_HOUR, 3600):
        return False
    shown = _page(inst, page, public=public)
    if shown is None or inst.live is None:
        return False
    number = version or inst.live.number
    if number != inst.live.number and not inst.versions.filter(number=number, published_at__isnull=False).exists():
        return False
    if opened:
        _add(inst, number, page, "", 0)
    if error:
        kind, at = (error if error in TYPES else OTHER), _line(inst, shown, number, line)
        today = AppPageTotal.objects.filter(installation=inst, version=number, day=_today()).exclude(error="")
        if not today.filter(page=page, error=kind, line=at).exists() and today.count() >= MAX_KINDS:
            kind, at = OTHER, 0
        _add(inst, number, page, kind, at)
    return True


def _today() -> dt.date:
    return timezone.now().date()


def _add(inst: AppInstallation, number: int, page: str, error: str, line: int) -> None:
    key = dict(installation=inst, version=number, page=page, day=_today(), error=error, line=line)
    if AppPageTotal.objects.filter(**key).update(count=F("count") + 1):
        return
    try:
        with transaction.atomic():
            AppPageTotal.objects.create(**key, count=1)
    except IntegrityError:  # another opening made the row meanwhile
        AppPageTotal.objects.filter(**key).update(count=F("count") + 1)


def summary(inst: AppInstallation) -> dict:
    """The last `SHOWN_DAYS` days, for the app's settings screen: each page's openings, and each error."""
    since = _today() - dt.timedelta(days=SHOWN_DAYS - 1)
    rows = AppPageTotal.objects.filter(installation=inst, day__gte=since)
    opens = dict(rows.filter(error="").values_list("page").annotate(Sum("count")))
    errors = list(rows.exclude(error="").values("page", "error", "line", "version")
                  .annotate(times=Sum("count"), last_day=Max("day")).order_by("-last_day", "-times")[:100])
    titles = {p["slug"]: p["title"] for p in inst.manifest.get("pages", [])}
    seen = [s for s in titles] + sorted({*opens, *(e["page"] for e in errors)} - set(titles))
    return {
        "days": SHOWN_DAYS,
        "pages": [{"page": s, "title": titles.get(s, s), "opened": opens.get(s, 0),
                   "errors": sum(e["times"] for e in errors if e["page"] == s)} for s in seen],
        "errors": [{**e, "title": titles.get(e["page"], e["page"])} for e in errors],
    }


def _shares(inst: AppInstallation, versions) -> dict[str, tuple[int, int]]:
    """page -> (openings its commonest error stopped, openings) over `versions`."""
    opened: dict[str, int] = defaultdict(int)
    failed: dict[str, int] = defaultdict(int)
    for page, error, _line_no, n in (AppPageTotal.objects.filter(installation=inst, version__in=versions)
                                     .values_list("page", "error", "line").annotate(Sum("count"))):
        if error:
            failed[page] = max(failed[page], n)
        else:
            opened[page] += n
    return {p: (failed[p], max(opened[p], failed[p])) for p in {*opened, *failed}}


def failing(inst: AppInstallation) -> list[str]:
    """The live version's pages that began to fail with it."""
    v = inst.live
    now = _shares(inst, [v.number])
    earlier = list(AppPageTotal.objects.filter(installation=inst, version__lt=v.number)
                   .order_by("-version").values_list("version", flat=True)[:1])
    if not earlier and inst.versions.filter(number__lt=v.number, published_at__isnull=False).exists():
        return []  # nothing was counted before this release, so nobody can say it began here
    before = _shares(inst, earlier)
    out = []
    for page, (bad, total) in now.items():
        was, of = before.get(page, (0, 0))
        if bad >= MIN_FAILED and bad / total >= MIN_SHARE and bad / total >= WORSE * (was / of if of else 0):
            out.append(page)
    return sorted(out)


def stopped(inst: AppInstallation) -> list[str]:
    """The live version's pages an error has stopped at least `MIN_FAILED` times, whatever their share is by now."""
    return sorted(p for p, (bad, _) in _shares(inst, [inst.live.number]).items() if bad >= MIN_FAILED)


def watch(now=None) -> None:
    """Mark each live version that began to fail (`AppVersion.failing_at`), once. It is never unmarked: the alert ends
    with the next version, not when a quiet day brings the share down."""
    now = now or timezone.now()
    for inst in (AppInstallation.objects.filter(enabled=True, live__failing_at__isnull=True,
                                                live__published_at__gte=now - WATCHED)
                 .filter(pk__in=AppPageTotal.objects.exclude(error="").values("installation"))
                 .select_related("live")):
        if failing(inst):
            AppVersion.objects.filter(pk=inst.live_id, failing_at__isnull=True).update(failing_at=now)


def forget(now=None) -> int:
    """Delete totals older than `KEEP` (the retention clock)."""
    return AppPageTotal.objects.filter(day__lt=(now or timezone.now()).date() - KEEP).delete()[0]

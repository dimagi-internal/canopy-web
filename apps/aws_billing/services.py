"""Turning an uploaded `ada-aws-spend --json` report into the monthly trend.

See `models.py` for what is kept and the rule for replacing a month.
"""
from __future__ import annotations

import datetime as dt
import re
from decimal import Decimal

from django.db import transaction

from .models import AwsBillingMonth, AwsBillingUpload

#: "2026-11", or "2026-12 (MTD)" for the month the report was generated in.
MONTH_LABEL = re.compile(r"^(\d{4}-(0[1-9]|1[0-2]))( \(MTD\))?$")
#: What the trend shows per app; the rest of an upload is kept but not read back.
SHARED = "shared"


class ReportError(ValueError):
    pass


def _money(x) -> float:
    try:
        return round(float(x), 2)
    except (TypeError, ValueError):
        raise ReportError(f"not an amount: {x!r}") from None


def _apps(raw) -> dict:
    if not isinstance(raw, dict):
        raise ReportError("a window's `apps` must be an object of app -> {direct, shared_est}")
    return {str(app): {"direct": _money((v or {}).get("direct", 0)),
                       "shared_est": _money((v or {}).get("shared_est", 0))}
            for app, v in raw.items()}


def _by_pool(raw) -> dict:
    if not isinstance(raw, dict):
        raise ReportError("a window's `by_pool` must be an object of app -> {pool: $}")
    return {str(app): {str(p): _money(c) for p, c in (pools or {}).items()} for app, pools in raw.items()}


def _top_lines(raw) -> list:
    out = []
    for line in raw or []:
        if not (isinstance(line, (list, tuple)) and len(line) == 3):
            raise ReportError("each of a window's `top_lines` is [service, usage_type, $]")
        out.append([str(line[0]), str(line[1]), _money(line[2])])
    return out


def ingest(report: dict, user) -> tuple[AwsBillingUpload, list[str], list[str]]:
    """Keep the report and fold its months into the trend.

    Returns (upload, months written, months skipped because a newer upload already holds them)."""
    account = str(report.get("account") or "").strip()
    if not account:
        raise ReportError("the report names no `account`")
    try:
        generated = dt.date.fromisoformat(str(report.get("generated") or ""))
    except ValueError:
        raise ReportError("`generated` must be an ISO date (YYYY-MM-DD)") from None
    windows = report.get("windows")
    if not isinstance(windows, list) or not windows:
        raise ReportError("the report has no `windows` (one per month)")

    rows = []
    for w in windows:
        m = MONTH_LABEL.match(str((w or {}).get("month", "")))
        if not m:
            raise ReportError(f"a window's month must be YYYY-MM or 'YYYY-MM (MTD)', not {w.get('month')!r}")
        rows.append({"month": m.group(1), "partial": bool(m.group(3)), "total": _money(w.get("total")),
                     "apps": _apps(w.get("apps", {})), "by_pool": _by_pool(w.get("by_pool", {})),
                     "top_lines": _top_lines(w.get("top_lines"))})

    written, skipped = [], []
    with transaction.atomic():
        upload = AwsBillingUpload.objects.create(account=account, generated=generated, report=report,
                                                 uploaded_by=user if getattr(user, "pk", None) else None)
        held = {r.month: r for r in AwsBillingMonth.objects.select_for_update().filter(
            account=account, month__in=[r["month"] for r in rows])}
        for r in rows:
            old = held.get(r["month"])
            # An older report never replaces a newer one; a complete month is never replaced by a partial one.
            if old is not None and (old.as_of > generated or (r["partial"] and not old.partial)):
                skipped.append(r["month"])
                continue
            AwsBillingMonth.objects.update_or_create(
                account=account, month=r["month"],
                defaults={"partial": r["partial"], "as_of": generated, "total": Decimal(str(r["total"])),
                          "apps": r["apps"], "by_pool": r["by_pool"], "top_lines": r["top_lines"],
                          "upload": upload})
            written.append(r["month"])
    return upload, written, skipped


def _who(user) -> str:
    return getattr(user, "email", "") or ""


def trend(account: str | None = None) -> dict:
    """Every month held for the account (the latest upload's by default), oldest first, plus the
    latest upload's inventory and attribution-health findings."""
    latest = AwsBillingUpload.objects.select_related("uploaded_by")
    if account:
        latest = latest.filter(account=account)
    latest = latest.order_by("-generated", "-uploaded_at").first()
    if latest is None:
        return {"account": account or "", "apps": [], "months": [], "latest": None, "uploads": []}
    months = list(AwsBillingMonth.objects.filter(account=latest.account).order_by("month"))
    report = latest.report or {}
    order = [a for a in report.get("apps", []) if isinstance(a, str)]
    seen = {a for m in months for a in m.apps}
    apps = [a for a in order if a in seen] + sorted(seen - set(order) - {SHARED}) + ([SHARED] if SHARED in seen else [])
    uploads = AwsBillingUpload.objects.filter(account=latest.account).select_related("uploaded_by")[:10]
    return {
        "account": latest.account,
        "apps": apps,
        "months": [{"month": m.month, "partial": m.partial, "as_of": m.as_of, "total": float(m.total),
                    "apps": m.apps, "by_pool": m.by_pool, "top_lines": m.top_lines} for m in months],
        "latest": {
            "generated": latest.generated, "uploaded_at": latest.uploaded_at,
            "uploaded_by": _who(latest.uploaded_by), "tag_key": str(report.get("tag_key") or "app"),
            "services": report.get("services") or [], "repos": report.get("repos") or [],
            "untagged": report.get("untagged") or [], "stopped": report.get("stopped") or [],
            "rds": report.get("rds") or [],
        },
        "uploads": [{"id": u.pk, "generated": u.generated, "uploaded_at": u.uploaded_at,
                     "uploaded_by": _who(u.uploaded_by),
                     "months": [w.get("month", "") for w in (u.report or {}).get("windows", [])]}
                    for u in uploads],
    }

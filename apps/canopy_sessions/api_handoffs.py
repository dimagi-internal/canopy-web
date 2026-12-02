"""How transfers went across many sessions: `GET /handoff-report` (`handoff_report.py`).

Registered on the session router before `api_read`, so the one-segment
`handoff-report` is not read as a session id.
"""
from __future__ import annotations

import datetime as dt
import uuid

from django.http import HttpRequest
from django.utils import timezone
from ninja.errors import HttpError

from apps.api.errors import refusals as declared_refusals
from apps.api.route_gates import gate

from . import access
from . import handoff_report as report
from .api import _aware, _site_scoped, _visible_slugs, router
from .models import SessionHandoff
from .schemas import HandoffReportOut

DEFAULT_WINDOW = dt.timedelta(days=7)
MAX_WINDOW = dt.timedelta(days=92)


#: The most problem rows one report lists (`problems_truncated` says when there were more).
MAX_PROBLEMS = 500


def _runner_q(prefix: str, value: str) -> dict:
    try:
        return {f"{prefix}_id": uuid.UUID(value)}
    except ValueError:
        return {f"{prefix}__name": value}


@router.get("/handoff-report", response={200: HandoffReportOut, **declared_refusals(422)},
            summary="How session transfers went, over a window")
@gate("session-acl")  # read: only transfers of sessions you may read
def handoff_report(request: HttpRequest, since: dt.datetime | None = None,
                   until: dt.datetime | None = None, source_runner: str = "",
                   target_runner: str = "", problem_limit: int = 100):
    """Every transfer of a session you may read, started in [`since`, `until`)
    (default the last 7 days; at most 92), optionally only those off
    `source_runner` and/or onto `target_runner` (an id or a name): counts by what
    the source packed (or why there was NO SNAPSHOT), whether the target restored
    it and `git status` matched, and whether the source's task was closed; the
    median and p90 time from the ask to the transfer turn being queued and to a
    verified restore; and the transfers that lost or risked their work, newest
    first (at most `problem_limit`, ≤ 500), each with the rows' own reason.

    The same sessions the session list shows you, and no others: a runner's admin
    sees the runner-discovered sessions still bound to their box, not one that has
    moved off it. A window that ends before it starts, or is longer than 92 days,
    is 422."""
    now = timezone.now()
    until = _aware(until) or now
    since = _aware(since) or (until - DEFAULT_WINDOW)
    if since >= until:
        raise HttpError(422, "since must be before until")
    if until - since > MAX_WINDOW:
        raise HttpError(422, f"the window is at most {MAX_WINDOW.days} days")
    if not 0 <= problem_limit <= MAX_PROBLEMS:
        raise HttpError(422, f"problem_limit is 0 to {MAX_PROBLEMS}")

    readable = _site_scoped(request, access.readable_sessions(
        request.user, workspace_slugs=_visible_slugs(request, listing=True)))
    rows = SessionHandoff.objects.filter(session_id__in=readable.values("pk"),
                                         created_at__gte=since, created_at__lt=until)
    if source_runner:
        rows = rows.filter(**_runner_q("source_runner", source_runner))
    if target_runner:
        rows = rows.filter(**_runner_q("target_runner", target_runner))
    out = report.build(rows, now=now, problem_limit=problem_limit)
    return {"since": since, "until": until, "source_runner": source_runner,
            "target_runner": target_runner, **out}

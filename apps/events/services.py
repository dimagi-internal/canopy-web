"""Request-free service layer, so REST and (later) MCP share one implementation.

Mirrors ``apps/feedback/services.py`` and ``apps/harness/schedule_services.py`` —
the pattern that keeps two surfaces from drifting.
"""
from __future__ import annotations

import datetime as dt
import hashlib

from django.db import IntegrityError, transaction
from django.db.models import F
from django.utils import timezone

from apps.events.models import Event
from apps.workspaces import teams

_FIELDS = ("source", "kind", "level", "key", "summary", "payload")
_KEY_MAX = Event._meta.get_field("key").max_length
_SUMMARY_MAX = Event._meta.get_field("summary").max_length


def _fit_key(key: str) -> str:
    """`key` as its column can hold it. Cut alone, two long keys with one start would coalesce into one event, so
    the cut end is replaced by a digest of the whole key: the same key still coalesces, a different one does not."""
    if len(key) <= _KEY_MAX:
        return key
    digest = hashlib.sha256(key.encode()).hexdigest()
    return f"{key[:_KEY_MAX - len(digest) - 1]}:{digest}"


def _fit_summary(summary: str) -> str:
    return summary if len(summary) <= _SUMMARY_MAX else f"{summary[:_SUMMARY_MAX - 1]}…"


def _bump(workspace, data: dict) -> bool:
    """Count one more of the event `data` repeats, if its row is there. F() so two runners reporting the same streak
    in the same instant both count, rather than one clobbering the other with a read-modify-write."""
    return bool(Event.objects.filter(workspace=workspace, source=data["source"], key=data["key"]).update(
        count=F("count") + 1,
        last_seen_at=timezone.now(),
        level=data.get("level") or Event.INFO,
        kind=data.get("kind") or "",
        summary=data.get("summary") or "",
        payload=data.get("payload") or {},
    ))


def record(items: list[dict], *, workspace, first_today: list[int] | None = None) -> dict:
    """Write events, coalescing repeats of ``(workspace, source, key)``.

    The whole batch commits in one transaction, so a runner reporting six
    failure streaks in one tick lands atomically rather than half-writing.

    Coalescing is what makes this survivable as a log: a permanently-stuck
    transcript flush would otherwise write a row every tick forever. One row
    with ``count=400`` says "still broken after 400 attempts" better than 400
    rows do, and it is the same signal ``failure_log`` already computes on the
    runner — just made durable and fleet-visible.

    A blank ``key`` never coalesces. Two independent actions are two events.

    ``first_today``, when given, collects the index of each item that is news
    today (UTC): it made a row, or touched one last seen on an earlier day. A
    caller that tells a person about an event uses it to tell them once a day,
    not once a row and not once a repeat.
    """
    created = 0
    coalesced = 0
    today = timezone.now().astimezone(dt.UTC).date()
    home = getattr(workspace, "slug", workspace) or ""

    with transaction.atomic():
        for index, raw in enumerate(items):
            data = teams.conceal({k: raw.get(k) for k in _FIELDS if raw.get(k) is not None}, home=home)
            source = (data.get("source") or "").strip()
            if not source:
                # A row nobody can attribute is noise in a pool someone has to
                # read. Reject it here rather than storing an orphan.
                continue
            data["source"] = source
            # PostgreSQL refuses a value longer than its column, and one refused item rolls the
            # whole batch back: a long event is stored short, never lost.
            key = _fit_key((data.get("key") or "").strip())
            data["key"] = key
            if "summary" in data:
                data["summary"] = _fit_summary(str(data["summary"]))

            if key:
                if first_today is not None:
                    # Locked, so two boxes posting the same alert at once cannot
                    # both read yesterday's last_seen_at and both notify.
                    last = (Event.objects.select_for_update()
                            .filter(workspace=workspace, source=source, key=key)
                            .values_list("last_seen_at", flat=True).first())
                    if last is not None and last.astimezone(dt.UTC).date() < today:
                        first_today.append(index)
                if _bump(workspace, data):
                    coalesced += 1
                    continue
                # The first two reports of one key, made at once, both find no row. The unique
                # constraint lets one insert it; the other waits for that commit, then counts on it.
                # The savepoint keeps the rest of the batch.
                try:
                    with transaction.atomic():
                        Event.objects.create(workspace=workspace, **data)
                except IntegrityError:
                    if not _bump(workspace, data):
                        raise
                    coalesced += 1
                    continue
            else:
                Event.objects.create(workspace=workspace, **data)
            created += 1
            if first_today is not None and index not in first_today:
                first_today.append(index)

    return {"created": created, "coalesced": coalesced}


def list_events(
    *,
    workspace_slugs,
    source: str | None = None,
    kind: str | None = None,
    level: str | None = None,
    since: dt.datetime | None = None,
    limit: int = 100,
):
    """The pool, scoped to workspaces the caller belongs to.

    ``workspace_slugs`` is required and never defaulted — the whole point of the
    NOT NULL tenant FK is that there is no "no workspace" case to fall open on.
    """
    qs = Event.objects.filter(workspace_id__in=workspace_slugs)
    if source:
        # Prefix match so `?source=runner` returns every runner subsystem
        # without the caller knowing the full dotted name.
        qs = qs.filter(source__startswith=source)
    if kind:
        qs = qs.filter(kind__startswith=kind)
    if level:
        qs = qs.filter(level=level)
    if since:
        qs = qs.filter(last_seen_at__gte=since)
    return qs[: max(1, min(limit, 500))]


#: The sources canopy-web itself records under, each with everything below it (`agents` covers
#: `agents.credentials`): a client may not post one (`server_owned`), so a row under one is
#: always the server's word. `tests/test_event_sources_are_reserved.py` fails a server source
#: missing here.
SERVER_SOURCES = frozenset({
    "admission", "agents", "alert", "brain", "canopy_sessions", "capabilities", "connections", "harness",
    "huddles", "inbound", "legacy_address", "retention", "reviews", "slack", "tokens", "workspace_apps",
    "workspaces",
})
#: Sources below a server one that a client does post: the browser's report of a connect attempt
#: (`frontend/src/vault/connectReport.ts`).
CLIENT_SOURCES = frozenset({"connections.connect"})


def server_owned(source: str) -> bool:
    """Whether `source` is canopy-web's own to record under."""
    name = (source or "").strip().lower()
    return name not in CLIENT_SOURCES and name.split(".")[0].strip() in SERVER_SOURCES


#: Event sources `prune` never drops: a record a person is owed for as long as it applies (registered by the app
#: that writes it, `keep`), not a log.
_KEPT: dict[str, str] = {}


def keep(source: str, why: str) -> None:
    """`prune` never drops events of `source` (`why` says whose record it is)."""
    _KEPT[source] = why


def kept() -> dict[str, str]:
    return dict(_KEPT)


def prune(*, older_than: dt.timedelta) -> int:
    """Drop events untouched for longer than ``older_than``, less the sources an app keeps (`keep`). Returns the
    count.

    Anchored on ``last_seen_at``, not ``first_seen_at``: a fault that started
    three weeks ago and is STILL happening is the most interesting row in the
    table, and pruning by when it began would delete exactly that one.
    """
    cutoff = timezone.now() - older_than
    deleted, _ = Event.objects.filter(last_seen_at__lt=cutoff).exclude(source__in=list(_KEPT)).delete()
    return deleted

"""Reading a collection a page at a time: the cursor, ranges, and how an answer says it was cut.

* **A page never ends in silence.** Every read of app records or tasks answers a `Page`: its rows, whether
  more match (`more`), where the next page starts (`next`), and the total when it was asked for (`count`).
  Over REST the rows stay a plain list and the rest travels beside them (`answer_headers`), so a caller that
  reads only the list is unchanged; an app page finds them on the array, an MCP tool beside its result.
* **The cursor is a place, not a number of rows to skip**: the last row's sort value and id. So records added
  or deleted while someone reads never shift the next page. By `created_at` (which never changes) every
  record that was there from the start is seen exactly once. By a value that is edited meanwhile, a record
  may move across the place and be seen twice or missed.
* **It is the caller's to hold and proves nothing**: every page is checked and narrowed like the first.
"""
from __future__ import annotations

import base64
import binascii
import datetime as dt
import json
import math
from dataclasses import dataclass, field

from django.db.models import F, Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

#: Values one filter list may name. Above it the read is refused, never cut.
MAX_LIST = 200
#: What an answer says beside its rows. `apps/mcp/api_tools.py` puts them in a tool's answer.
MORE, NEXT, COUNT = "X-Canopy-More", "X-Canopy-Next", "X-Canopy-Count"
OWN_TIMES = ("created_at", "updated_at")
_OPS = ("gt", "gte", "lt", "lte")
_MAX_CURSOR = 8_000


@dataclass
class Page:
    rows: list[dict] = field(default_factory=list)
    more: bool = False
    next: str | None = None
    count: int | None = None


def answer_headers(response, page: Page) -> None:
    response[MORE] = "true" if page.more else "false"
    if page.next:
        response[NEXT] = page.next
    if page.count is not None:
        response[COUNT] = str(page.count)


# --- the cursor -----------------------------------------------------------------------------


def _pack(order: str, value, pk: int) -> str:
    return base64.urlsafe_b64encode(json.dumps([order, value, pk], separators=(",", ":")).encode()).decode().rstrip("=")


def _unpack(cursor: str, order: str) -> tuple[object, int]:
    bad = ValueError("after must be the `next` of the page before, unchanged")
    if not isinstance(cursor, str) or len(cursor) > _MAX_CURSOR:
        raise bad
    try:
        was, value, pk = json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))
    except (ValueError, TypeError, binascii.Error, RecursionError):
        raise bad from None
    if (type(pk) is not int or not isinstance(was, str) or not isinstance(value, (str, int, float, bool, type(None)))
            or (isinstance(value, float) and not math.isfinite(value))):
        raise bad
    if was != order:
        raise ValueError(f"after is from a read ordered by '{was}': keep the same order, or start again without it")
    return value, pk


def page(qs, *, column: str, order: str, limit: int, after: str, count: bool, row, value_of) -> Page:
    """`limit` rows of `qs` by `column` (a model field or an alias), newest id first among equals. Records with no
    value sort above every other, as PostgreSQL has it: first when descending, last when ascending."""
    total = qs.count() if count else None
    desc = order.startswith("-")
    if after:
        value, pk = _unpack(after, order)
        if column in OWN_TIMES:
            value = parse_datetime(value) if isinstance(value, str) else None
            if value is None or timezone.is_naive(value):
                raise ValueError("after must be the `next` of the page before, unchanged")
        same = Q(**{f"{column}__isnull": True}) if value is None else Q(**{column: value})
        beyond = same & Q(pk__lt=pk)
        if value is None:
            beyond |= Q(**{f"{column}__isnull": False}) if desc else Q()
        else:
            beyond |= Q(**{f"{column}__{'lt' if desc else 'gt'}": value})
            if not desc and column not in OWN_TIMES:
                beyond |= Q(**{f"{column}__isnull": True})
        if column in OWN_TIMES:
            # Implied by `beyond`, and what lets the index on created_at start at the place instead of walking to it.
            qs = qs.filter(**{f"{column}__{'lte' if desc else 'gte'}": value})
        qs = qs.filter(beyond)
    if column in OWN_TIMES:
        by = order
    else:
        by = F(column).desc(nulls_first=True) if desc else F(column).asc(nulls_last=True)
    recs = list(qs.order_by(by, "-id")[:limit + 1])
    more = len(recs) > limit
    recs = recs[:limit]
    return Page(rows=[row(r) for r in recs], more=more, count=total,
                next=_pack(order, value_of(recs[-1]), recs[-1].pk) if more else None)


_DUE = "due,rank"


def by_due(qs, *, limit: int, after: str) -> tuple[list, str | None]:
    """`limit` tasks of `qs` by due date (those with none last), then their place on the board, then id, and where
    the next page starts (None: nothing more). Every part is in the cursor, so any number may share one day."""
    if after:
        value, pk = _unpack(after, _DUE)
        try:
            day, _, rank = value.partition(" ")
            due, rank = dt.date.fromisoformat(day) if day else None, float(rank)
            if not math.isfinite(rank):
                raise ValueError
        except (AttributeError, ValueError):
            raise ValueError("after must be the `next` of the page before, unchanged") from None
        same = Q(due__isnull=True) if due is None else Q(due=due)
        beyond = same & (Q(rank__gt=rank) | Q(rank=rank, pk__gt=pk))
        if due is not None:
            beyond |= Q(due__gt=due) | Q(due__isnull=True)
        qs = qs.filter(beyond)
    recs = list(qs.order_by(F("due").asc(nulls_last=True), "rank", "id")[:limit + 1])
    more, recs = len(recs) > limit, recs[:limit]
    last = recs[-1] if more else None
    return recs, _pack(_DUE, f"{last.due or ''} {last.rank!r}", last.pk) if last else None


# --- matching -------------------------------------------------------------------------------


def check_list(name: str, values: list) -> None:
    if len(values) > MAX_LIST:
        raise ValueError(f"'{name}' lists {len(values)} values and a filter takes at most {MAX_LIST}: "
                         "split the read, or match on something else")


def any_of(column: str, values: list) -> Q:
    """Records whose value is one of `values` (None: has no value). An empty list matches nothing."""
    q = Q(**{f"{column}__in": [v for v in values if v is not None]})
    return q | Q(**{f"{column}__isnull": True}) if None in values else q


def in_range(name: str, kind: str, column: str, bounds: dict) -> Q:
    """`{"gte": …, "lt": …}` on a number, a date, or a record's own times. A record with no value is in no range."""
    if kind not in ("number", "date", "time"):
        raise ValueError(f"'{name}' is not a number or a date: it can't be matched on a range")
    unknown = sorted(set(bounds) - set(_OPS))
    if unknown or not bounds:
        raise ValueError(f"a range on '{name}' takes {', '.join(_OPS)}, not {', '.join(unknown) or 'nothing'}")
    return Q(**{f"{column}__{op}": _bound(name, kind, op, v) for op, v in bounds.items()})


def _bound(name: str, kind: str, op: str, value):
    if kind == "number":
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            raise ValueError(f"{name}.{op} must be a number")
        return value
    try:
        if kind == "date":
            if dt.date.fromisoformat(value).isoformat() != value:
                raise ValueError
            return value
        at = dt.datetime.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValueError(f"{name}.{op} must be a date (YYYY-MM-DD)"
                         + ("" if kind == "date" else " or a time (2026-01-31T09:00:00Z)")) from None
    return timezone.make_aware(at, dt.UTC) if timezone.is_naive(at) else at

"""Metering: who spent which tokens, for the Usage page and for whoever charges people for them.

One `UsageRecord` per turn, model and UTC day: the tokens, the list price (`pricing.py`), and
whose they are: a member, a host site's visitor, or an agent, on which site and in which
conversation. It works the same on a subscription, because the counts come from the boxes'
own reports (`apps/harness/usage.py`), never from a bill. A host site's direct Claude calls
write a record too (`site_call`).

A record keeps its id. It may grow while its turn runs and is corrected by a later report;
one that no longer holds goes to zero instead of vanishing. So a consumer reads `records`
in the order they changed, keeps the newest copy of each id, and is always right.
"""
from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal

from canopy_transcript import record_usage
from canopy_transcript.usage_scan import LONG_PROMPT_TOKENS
from django.db.models import Case, Count, Max, Q, Sum, Value, When
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .models import UsageRecord
from .pricing import list_price

TOKENS = ("input_tokens", "output_tokens", "cache_read_tokens", "cache_creation_tokens")
COUNTS = (*TOKENS, "cache_1h_tokens", "web_searches", "messages")
#: A change is offered to `records` readers once it is this old, so one still being written by another
#: process, with an earlier time, is never skipped.
SETTLE = dt.timedelta(seconds=10)
MAX_DAYS = 400
MAX_ROWS = 500
GROUPS = ("person", "agent", "site", "model", "day", "conversation")


class BadQuery(ValueError):
    pass


# ---- writing ------------------------------------------------------------------


def when(value) -> dt.datetime | None:
    """A time a box sent, or None when it cannot be one."""
    try:
        at = parse_datetime(str(value or ""))
    except ValueError:
        return None
    if at is None or not 2020 <= at.year <= 2100:
        return None
    return at if at.tzinfo else at.replace(tzinfo=dt.UTC)


def _day(value: dt.datetime) -> tuple[dt.datetime, dt.datetime]:
    start = value.astimezone(dt.UTC).replace(hour=0, minute=0, second=0, microsecond=0)
    return start, start + dt.timedelta(days=1) - dt.timedelta(microseconds=1)


def _segments(report: dict) -> list[dict]:
    """The report's spend with times on each part. A part that names no usable time, or comes from a box that
    sends only days, is placed at a day's end: right in total, but it cannot say whose a shared day was."""
    ends = [(d, _day(dt.datetime.combine(dt.date.fromisoformat(str(d["day"])[:10]), dt.time(), tzinfo=dt.UTC))[1])
            for d in report.get("days") or [] if d.get("day")]
    out = []
    for s in report.get("segments") or []:
        at = when(s.get("at"))
        if at is None and not ends:
            continue
        out.append({**s, "when": at or ends[-1][1], "asked": when(s.get("asked_at")) or at,
                    "precise": at is not None and not s.get("merged")})
    return out or [{**d, "when": end, "asked": None, "precise": False} for d, end in ends]


def _asker(turn) -> tuple:
    return turn.initiator_contact_id, turn.initiator_user_id, turn.initiator_agent


def _turn_for(s: dict, turns: list):
    """The turn a part of the spend belongs to: the last one claimed before it was asked. For spend whose
    moment is not known, the day's, and only when one asker had the whole day: a day two people share is
    charged to neither."""
    if s["precise"]:
        return next((t for t in reversed(turns) if t.claimed_at <= s["asked"]), None)
    start, end = _day(s["when"])
    before = [t for t in turns if t.claimed_at <= end]
    that_day = [t for t in before if t.claimed_at >= start] or before[-1:]
    return that_day[-1] if len({_asker(t) for t in that_day}) == 1 else None


def _owner(turn, base: dict) -> dict:
    """Whose a turn's spend is. A visitor's turn is the visitor's and one an agent asked for is that agent's:
    never the member who runs the site, or the box."""
    from . import activity  # noqa: PLC0415 — as the harness calls it

    if turn is None:
        return {**base, "turn": None, "contact": None, "app": None, "app_name": "", "external_id": ""}
    contact = turn.initiator_contact
    app = contact.app if contact is not None else None
    if contact is not None or turn.initiator_kind == "contact":  # the second: one erased since
        user = None
    elif turn.initiator_agent:
        user = turn.initiator_user
    else:
        user = activity.turn_actor(turn) or base["user"]
    return {
        **base, "turn": turn, "session": turn.home_session or base["session"],
        "contact": contact, "app": app, "app_name": app.name if app else "",
        "external_id": contact.external_id if app else "", "asked_by_agent": turn.initiator_agent, "user": user,
    }


#: Whose a turn's spend is, once written: a later part of the same turn is the same person's.
_OWNER = ("workspace_id", "user_id", "contact_id", "app_id", "app_name", "external_id", "asked_by_agent")


def write_session(claude_session: str, report: dict, *, turns: list, base: dict) -> None:
    """Replace one Claude session's records with what its box reports. `turns` ran in it, by when they were
    claimed; `base` is the session's own attribution, for a session no turn ran in."""
    was = {r.ref: r for r in UsageRecord.objects.select_for_update().filter(claude_session=claude_session)}
    segments = _segments(report)
    if not report.get("segments") and any(r.precise and r.messages for r in was.values()):
        return  # an older runner reporting what a newer one already said better
    owners = {r.turn_id: {k: getattr(r, k) for k in _OWNER} for r in was.values() if r.turn_id}
    if turns:
        base = {**base, "user": None, "asked_by_agent": ""}  # what came before the first of them (a fork's copied history) is nobody's
    rows: dict[str, dict] = {}
    for s in segments:
        turn = _turn_for(s, turns)
        day, model = s["when"].astimezone(dt.UTC).date(), str(s.get("model") or "")[:100]
        ref = f"{claude_session}:{turn.pk if turn else '-'}:{day}:{model}"
        owner = _owner(turn, base)
        if turn is not None and turn.pk in owners:
            owner = {k: v for k, v in owner.items() if f"{k}_id" not in _OWNER} | owners[turn.pk]
        row = rows.setdefault(ref, {**owner,
                                    "claude_session": claude_session, "day": day, "model": model,
                                    "started_at": s["when"], "precise": s["precise"], "price": Decimal(0),
                                    **dict.fromkeys(COUNTS, 0)})
        counts = {k: int(s.get(k) or 0) for k in COUNTS}
        for k, n in counts.items():
            row[k] += n
        counts.pop("messages")
        cost = list_price(model, day, **counts, fast=bool(s.get("fast")), long_prompt=bool(s.get("long_prompt")))
        row["price"] = None if cost is None or row["price"] is None else row["price"] + cost
    for ref, row in rows.items():
        _save(ref, row, was.pop(ref, None))
    for gone in was.values():
        if any(getattr(gone, k) for k in COUNTS):
            for k in COUNTS:
                setattr(gone, k, 0)
            gone.list_price_microusd = 0
            gone.save()


def _save(ref: str, row: dict, record: UsageRecord | None) -> None:
    """Write only what changed: `updated_at` is the order `records` is read in. Whose a record is, and the
    workspace it counts in, stay as first written: a person erased since, or an agent that moved, does not
    hand old spend to somebody else."""
    price = row.pop("price")
    row["list_price_microusd"] = None if price is None else round(price)
    if record is None:
        UsageRecord.objects.create(ref=ref, **row)
        return
    changed = {k: row[k] for k in (*COUNTS, "list_price_microusd", "started_at", "precise") if getattr(record, k) != row[k]}
    if changed:
        for k, v in changed.items():
            setattr(record, k, v)
        record.save()


def write_site_call(app, message: dict) -> None:
    """One answer Claude gave a host site itself (`site_claude`): the site's own spend, nobody's in particular."""
    used = record_usage({"type": "assistant", "message": message})
    counts = {k: used[k] for k in COUNTS if k != "messages"} if used else {}
    if not any(counts.values()):
        return
    now = timezone.now()
    long = used["input_tokens"] + used["cache_read_tokens"] + used["cache_creation_tokens"] > LONG_PROMPT_TOKENS
    price = list_price(used["model"], now.date(), **counts, fast=used["fast"], long_prompt=long)
    UsageRecord.objects.create(
        ref=f"site:{uuid.uuid4().hex}", source=UsageRecord.SITE_CALL, workspace_id=app.workspace_id, app=app,
        app_name=app.name, model=used["model"][:100], day=now.date(), started_at=now, messages=1,
        list_price_microusd=None if price is None else round(price), **counts)


# ---- reading ------------------------------------------------------------------


def span(since: dt.date | None, until: dt.date | None) -> tuple[dt.date, dt.date]:
    """The UTC days asked for, both included; the last 30 when none are named."""
    until = until or timezone.now().date()
    since = since or until - dt.timedelta(days=29)
    if since > until:
        raise BadQuery("since is after until")
    if (until - since).days >= MAX_DAYS:
        raise BadQuery(f"ask for at most {MAX_DAYS} days at once")
    return since, until


def _totals() -> dict:
    # The unpriced first: the sums after it take the names of the columns it reads.
    return {"unpriced_messages": Coalesce(Sum("messages", filter=Q(list_price_microusd=None)), 0),
            **{k: Coalesce(Sum(k), 0) for k in (*COUNTS, "list_price_microusd")}}


def _groups(rows, group_by: str) -> list[dict]:
    fields = {"person": ("person_kind", "contact_id", "app_name", "external_id", "contact__display_name", "user_id",
                         "user__email", "asked_by"),
              "agent": ("agent_slug",), "site": ("app_name",), "model": ("model",), "day": ("day",),
              "conversation": ("session_id",)}[group_by]
    if group_by == "person":
        # A visitor by their site's id, so the ones a site had erased are one line and nobody.
        visitor, by_agent = ~Q(app=None) & Q(source=UsageRecord.SESSION), ~Q(asked_by_agent="") & Q(user=None)
        rows = rows.annotate(
            person_kind=Case(When(visitor | ~Q(contact=None), then=Value("visitor")), When(by_agent, then=Value("agent")),
                             When(user=None, then=Value("none")), default=Value("member")),
            asked_by=Case(When(by_agent & Q(contact=None), then="asked_by_agent"), default=Value("")))
    if group_by == "conversation":
        rows = rows.exclude(session=None)
    found = rows.values(*fields).annotate(**_totals(), last_day=Max("day")).order_by(
        *(["-day"] if group_by == "day" else ["-list_price_microusd", "-output_tokens", *fields]))
    return [_group(group_by, g) for g in found[:MAX_ROWS]]


def _group(group_by: str, g: dict) -> dict:
    out = {k: g[k] for k in (*COUNTS, "list_price_microusd", "unpriced_messages", "last_day")}
    if group_by != "person":
        key = str(g[{"agent": "agent_slug", "site": "app_name", "conversation": "session_id"}.get(group_by, group_by)])
        return {"key": key, "label": key, "kind": group_by, "site": "", **out}
    kind = g["person_kind"]
    if kind == "visitor":
        key, label = g["external_id"] or str(g["contact_id"] or ""), g["contact__display_name"] or g["external_id"]
    elif kind == "agent":
        key = label = g["asked_by"]
    else:
        key, label = str(g["user_id"] or ""), g["user__email"] or ""
    return {"key": key, "label": label or "", "kind": kind, "site": g["app_name"], **out}


def summary(rows, *, since: dt.date | None, until: dt.date | None, group_by: str) -> dict:
    """Totals, one row per day, and the spend by `group_by`, the most first (at most `MAX_ROWS`)."""
    if group_by not in GROUPS:
        raise BadQuery(f"group_by is one of {', '.join(GROUPS)}")
    since, until = span(since, until)
    rows = rows.filter(day__gte=since, day__lte=until).order_by()
    days = {r["day"]: r for r in rows.values("day").annotate(**_totals())}
    blank = {**dict.fromkeys(COUNTS, 0), "list_price_microusd": 0, "unpriced_messages": 0}
    every = [since + dt.timedelta(days=n) for n in range((until - since).days + 1)]
    return {"since": since, "until": until, "group_by": group_by,
            "totals": {**rows.aggregate(**_totals()),
                       **rows.aggregate(turns=Count("turn", distinct=True), updated_at=Max("updated_at"))},
            "days": [{**blank, **days.get(d, {}), "day": d} for d in every], "groups": _groups(rows, group_by)}


def records(rows, *, after: str = "", limit: int = 200, since: dt.date | None = None, until: dt.date | None = None) -> dict:
    """The records in the order they last changed, from just past `after` (an earlier answer's `next_cursor`)."""
    limit = max(1, min(limit, 1000))
    rows = rows.filter(updated_at__lte=timezone.now() - SETTLE).select_related("contact", "user")
    if since:
        rows = rows.filter(day__gte=since)
    if until:
        rows = rows.filter(day__lte=until)
    if after:
        stamp, _, pk = after.partition("_")
        try:
            at, pk = dt.datetime.fromtimestamp(0, dt.UTC) + dt.timedelta(microseconds=int(stamp)), int(pk)
        except (ValueError, OverflowError):
            raise BadQuery("after is not a `next_cursor` canopy gave") from None
        rows = rows.filter(Q(updated_at__gt=at) | Q(updated_at=at, pk__gt=pk))
    page = list(rows.order_by("updated_at", "pk")[:limit + 1])
    more, page = len(page) > limit, page[:limit]
    return {"records": [as_record(r) for r in page], "next_cursor": _cursor(page[-1]) if page else after, "more": more}


def _cursor(r: UsageRecord) -> str:
    return f"{(r.updated_at - dt.datetime.fromtimestamp(0, dt.UTC)) // dt.timedelta(microseconds=1)}_{r.pk}"


def as_record(r: UsageRecord) -> dict:
    return {
        "id": r.pk, "source": r.source, "workspace": r.workspace_id, "day": r.day, "started_at": r.started_at,
        "updated_at": r.updated_at, "agent": r.agent_slug, "model": r.model, "site": r.app_name, "sub": r.external_id,
        "person": (r.contact.display_name if r.contact_id else r.user.email if r.user_id else ""),
        "asked_by_agent": r.asked_by_agent, "conversation": str(r.session_id or ""), "turn": str(r.turn_id or ""),
        **{k: getattr(r, k) for k in COUNTS}, "list_price_microusd": r.list_price_microusd, "precise": r.precise,
    }


def forget_contact(contact) -> None:
    """A host site had a person erased: their spend stays, and stops saying whose it was."""
    UsageRecord.objects.filter(contact=contact).update(external_id="", contact=None, updated_at=timezone.now())

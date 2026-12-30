"""`POST /api/sites/usage` and `/records`: a host site reads what its own visitors spent.

The wire is the SDK's (`canopy_sdk.usage`); the site is resolved and its key checked as for
its contact updates (`contact_records.py`). Everything read is filtered to the site that
signed, so a site can name any `sub` and see only its own.
"""
from __future__ import annotations

import datetime as dt

from canopy_sdk import usage as wire
from django.conf import settings
from django.core.cache import cache
from django.http import HttpRequest
from ninja import Router, Schema
from ninja.errors import HttpError

from apps.api.route_gates import gate
from apps.common.rate_limit import over
from apps.embedding import assertions
from apps.embedding.audit import client_ip
from apps.events import metering
from apps.events.models import UsageRecord
from apps.events.schemas import UsageCountsOut, UsageSummaryOut

from . import client_identity, contact_records_api, site_agents

router = Router(tags=["host sites"])

#: What a site may group by: nothing that names another site.
_GROUPS = ("person", "agent", "model", "day", "conversation")
_LIMIT, _WINDOW_SECONDS = 600, 60


class SiteUsageSummaryOut(UsageSummaryOut):
    # Whose it is, as asked; null for every visitor of the site.
    sub: str | None


class SiteUsageRecordOut(UsageCountsOut):
    id: int
    day: dt.date
    started_at: dt.datetime
    updated_at: dt.datetime
    sub: str
    agent: str
    model: str
    conversation: str
    turn: str
    precise: bool


class SiteUsageRecordsOut(Schema):
    records: list[SiteUsageRecordOut]
    next_cursor: str
    more: bool


def _budget(key: str) -> None:
    if over(f"tokens:site-usage:{key}", _LIMIT, _WINDOW_SECONDS):
        raise HttpError(429, f"rate_limited: too many usage reads ({_LIMIT} per {_WINDOW_SECONDS}s)")


def _verified(request: HttpRequest, path: str):
    """`(site, query)` of a read signed by a registered site's own key."""
    _budget(f"ip:{client_ip(request) or 'unknown'}")
    token = contact_records_api._token(request)
    try:
        app = site_agents.site_for_request(token)
        keys = assertions.keys_for_app(app, token)
    except site_agents.SiteAgentsRefused as exc:
        raise HttpError(exc.status, f"{exc.code}: {exc.message}") from exc
    except assertions.AssertionError_ as exc:
        raise HttpError(401, f"{exc.code}: {exc.message}") from exc

    def spend(claims: dict) -> None:
        ttl = max(1, int(claims["exp"]) - int(claims["iat"]) + 60)
        if not cache.add(f"site-usage:jti:{app.pk}:{claims['jti']}", 1, timeout=ttl):  # a cache that is down refuses
            raise wire.UsageError("replayed", "this request has already been used")

    bases = (client_identity.public_base(), getattr(settings, "CANOPY_PUBLIC_BASE_URL", "") or "")
    try:
        claims = wire.verify_read(token, keys, audiences=[wire.normalize_url(b) + path for b in bases if b],
                                  spend_jti=spend, algorithms=assertions.allowed_algorithms())
    except wire.UsageError as exc:
        raise HttpError(400 if exc.code in ("malformed", "bad_alg", "bad_sub") else 401, f"{exc.code}: {exc.message}") from exc
    if claims.get("iss") != app.name:
        raise HttpError(401, f"unknown_issuer: no host site named {claims.get('iss')!r}")
    # The site's own budget is charged once its signature holds: before that, anybody who knows
    # its name could spend it and shut the real site out.
    _budget(f"site:{app.pk}")
    query = claims["query"]
    try:
        for key in ("since", "until"):
            query[key] = dt.date.fromisoformat(query[key]) if key in query else None
    except ValueError:
        raise HttpError(400, "malformed: since and until are days, YYYY-MM-DD") from None
    return app, query


def _rows(app, query: dict):
    rows = UsageRecord.objects.filter(app=app, workspace_id=app.workspace_id, source=UsageRecord.SESSION)
    if "sub" in query:
        rows = rows.filter(external_id=query["sub"])
    if "agent" in query:
        rows = rows.filter(agent_slug=query["agent"])
    return rows


@router.post("", auth=None, response=SiteUsageSummaryOut, openapi_extra=contact_records_api._JWT_BODY,
             summary="A host site reads what its visitors spent, signed")
@gate("host", kind="action")  # auth=None; a request signed by the site's own registered key IS the credential
def site_usage(request: HttpRequest):
    """What the site's own visitors spent with agents: totals, one row per UTC day, and the
    spend by `group_by` (`person`, `agent`, `model`, `day` or `conversation`), the most first.

    The body is a compact JWS signed by the site's own key (`Content-Type: application/jwt`):
    `typ` `canopy-usage-read+jwt`, `iss` = its host-site name, `aud` = this URL, at most 60 s,
    single-use `jti`, optional `canopy_workspace`, and `query`: `{since?, until?, sub?, agent?,
    group_by?}`, days as `YYYY-MM-DD`, both included, the last 30 when left out. Send it with
    `canopy_sdk.host.usage.usage_summary`. Without `sub` it is every visitor's, and an empty one is
    refused; the answer repeats it. `list_price_microusd` is millionths of a dollar at
    Anthropic's list price, whatever canopy itself pays."""
    app, query = _verified(request, wire.SUMMARY_PATH)
    group_by = query.get("group_by") or "person"
    if group_by not in _GROUPS:
        raise HttpError(400, f"malformed: group_by is one of {', '.join(_GROUPS)}")
    try:
        body = metering.summary(_rows(app, query), since=query["since"], until=query["until"], group_by=group_by)
        return {**body, "sub": query.get("sub")}
    except metering.BadQuery as exc:
        raise HttpError(400, f"malformed: {exc}") from None


@router.post("/records", auth=None, response=SiteUsageRecordsOut, openapi_extra=contact_records_api._JWT_BODY,
             summary="A host site reads its visitors' usage records as they change, signed")
@gate("host", kind="action")  # auth=None; a request signed by the site's own registered key IS the credential
def site_usage_records(request: HttpRequest):
    """Every usage record of the site's own visitors (one per turn, model and UTC day), in the
    order it last changed. Signed as `POST /api/sites/usage`, `aud` = this URL, `query`:
    `{after?, limit?, since?, until?, sub?, agent?}`. Pass `next_cursor` back as `after`, and keep the
    newest copy of each `id`: a record grows while its turn runs, and one that no longer holds
    comes back with zeros. Send it with `canopy_sdk.host.usage.usage_records`."""
    app, query = _verified(request, wire.RECORDS_PATH)
    try:
        page = metering.records(_rows(app, query), after=query.get("after", ""), limit=query.get("limit", 200),
                                since=query["since"], until=query["until"])
    except metering.BadQuery as exc:
        raise HttpError(400, f"malformed: {exc}") from None
    shown = SiteUsageRecordOut.model_fields
    return {**page, "records": [{k: v for k, v in r.items() if k in shown} for r in page["records"]]}

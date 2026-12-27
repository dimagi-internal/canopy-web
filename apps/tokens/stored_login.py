"""An agent's STORED canopy login: recording every use, and (once switched on) refusing it
without a machine's signature.

An agent's stored login is its long-lived `PersonalToken` for `Agent.user` (the vault's
`CANOPY_WEB_PAT`). A runner turn should act with the login canopy-web issues for that turn
(and a laptop session with one for its session: a `TurnAgentToken` row either way); clients
fall back to the stored one when they cannot get it, and scripts, cron and an admin running
an agent from their own machine use it outright. Before that fallback is removed its owner
reviews which uses are legitimate, so each one is recorded here as an `AgentStoredLoginUse`
(`GET /api/agents/stored-login-uses`).

* **Which tokens.** A `PersonalToken` whose user is some `Agent.user` and that has no
  `TurnAgentToken` or `MachineAgentToken` row. The answer per token is cached (`_CLASS_TTL`):
  an issued token gets its row when it is minted, before its first use, so it never changes.
* **What is kept.** One row per (agent, token, day, method, route template, via, client,
  address, `X-Canopy-Login-Fallback` reason, `X-Canopy-Turn-Id`): first and last seen, a
  count and the last status. Never a token value, never a raw path.
* **The switch.** `CANOPY_STORED_LOGIN_NEEDS_MACHINE` names the agents (or `*`) whose stored
  login opens nothing but `POST /api/agents/{slug}/machine-login`, where a machine's device
  key signs for a short-lived one (`must_trade`; asked by `principal.resolve_bearer`, so
  every entry point refuses). That trade is not recorded as a use, so the uses recorded are
  exactly what the switch would refuse. Off by default.
* **Never in the way.** Called after the response is built; any error is logged and
  swallowed. A busy caller writes at most once a `FLUSH_S` per row: uses in between are
  counted in the cache and added at the next write, so a count is exact up to the last
  minute of a day's last burst.
"""
from __future__ import annotations

import datetime as dt
import hashlib
import logging
import re

from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import F, Sum
from django.urls import Resolver404, resolve
from django.utils import timezone

logger = logging.getLogger(__name__)

#: How long a token's "is it an agent's stored login?" answer is cached.
_CLASS_TTL = 600
#: A row is written at most once in this many seconds; uses in between wait in the cache.
FLUSH_S = 60
_PENDING_TTL = 6 * 3600

_REASON = re.compile(r"[^a-z0-9._:-]")
_TURN = re.compile(r"^[0-9A-Za-z-]{1,64}$")
_PAT_TYPES = ("pat", "oauth")


def clean_reason(value: str) -> str:
    """The client's `X-Canopy-Login-Fallback`, as a short code ("" when absent)."""
    return _REASON.sub("", (value or "").strip().lower())[:64]


def is_pat(cred) -> bool:
    """Whether a request's credential is a `PersonalToken`, the only kind a stored login is."""
    return isinstance(cred, dict) and cred.get("type") in _PAT_TYPES


#: The one route a stored login opens once its agent needs a machine's signature.
_TRADE = re.compile(r"^/api/agents/[^/]+/machine-login/?$")
REFUSED = ("this agent's long-lived login works only with a machine's signature: trade it at "
           "POST /api/agents/{slug}/machine-login with a device proof (the canopy CLI does this)")


def is_trade(request) -> bool:
    return request.method == "POST" and bool(_TRADE.match(request.path_info))


def needs_machine(slug: str) -> bool:
    """Whether agent `slug` is switched to needing a machine's signature. Its stored login is
    then no good to whoever copies it, so it is not renewed on a schedule either
    (`credentials/pat_rotation.due_at`) and its expiry stops nothing (`alerts_agent_token`)."""
    slugs = settings.CANOPY_STORED_LOGIN_NEEDS_MACHINE
    return "*" in slugs or slug in slugs


def must_trade(token_id) -> bool:
    """Whether this token is the stored login of an agent switched to needing a machine's
    signature, and so opens nothing but the trade."""
    if not settings.CANOPY_STORED_LOGIN_NEEDS_MACHINE:
        return False
    agent_id = agent_for_token(token_id)
    if agent_id is None:
        return False
    from apps.agents.models import Agent  # noqa: PLC0415 — only a switched-on deployment pays for it

    slug = Agent.objects.filter(pk=agent_id).values_list("slug", flat=True).first()
    return slug is not None and needs_machine(slug)


def agent_for_token(token_id) -> int | None:
    """The agent whose STORED login `PersonalToken` `token_id` is, or None (not an
    agent's login, or one issued to a machine: a turn's, a session's or a signed-for one)."""
    if not token_id:
        return None
    key = f"stored-login:token:{token_id}"
    hit = cache.get(key)
    if hit is not None:
        return hit or None
    from apps.agents.models import Agent  # noqa: PLC0415 — only a PAT request pays for it
    from apps.harness.models import MachineAgentToken, TurnAgentToken  # noqa: PLC0415 — only a PAT request pays for it

    agent_id = (Agent.objects.filter(user__isnull=False, user__personal_tokens__pk=token_id)
                .values_list("pk", flat=True).first())
    if agent_id is not None and (TurnAgentToken.objects.filter(token_id=token_id).exists()
                                 or MachineAgentToken.objects.filter(token_id=token_id).exists()):
        agent_id = None
    cache.set(key, agent_id or 0, _CLASS_TTL)
    return agent_id


def _route(request) -> str:
    match = getattr(request, "resolver_match", None)
    path = getattr(request, "path_info", "")
    if match is None and path:  # refused before Django matched a view
        try:
            match = resolve(path)
        except Resolver404:
            pass
    route = getattr(match, "route", "") if match is not None else ""
    return (route or "(unmatched)")[:300]


def note_refusal(request, found, response) -> None:
    """Record and log a use `must_trade` refused: whatever still needs moving to the trade
    shows up as one of these. Never raises."""
    request.auth_credential = found.credential
    note_request(request, response)
    try:
        meta = request.META
        logger.warning("stored-login refused: agent=%s %s %s reason=%s turn=%s",
                       getattr(found.user, "email", ""), request.method, _route(request),
                       clean_reason(meta.get("HTTP_X_CANOPY_LOGIN_FALLBACK", "")) or "-",
                       (meta.get("HTTP_X_CANOPY_TURN_ID") or "").strip()[:64] if _TURN.match(
                           (meta.get("HTTP_X_CANOPY_TURN_ID") or "").strip()) else "-")
    except Exception:  # noqa: BLE001 — a log line must never change the answer
        logger.exception("stored-login: could not log a refusal")


def note_request(request, response) -> None:
    """Record `request` if it signed in with an agent's stored login. Never raises."""
    try:
        cred = getattr(request, "auth_credential", None)
        if not is_pat(cred) or is_trade(request):
            return
        if getattr(request, "runner_token", None) is not None:
            return
        agent_id = agent_for_token(cred.get("id"))
        if agent_id is None:
            return
        from apps.common.client_ip import client_ip  # noqa: PLC0415 — only a stored-login use pays for it
        from apps.tokens.models import client_label  # noqa: PLC0415 — models imports nothing from here

        meta = request.META
        turn = (meta.get("HTTP_X_CANOPY_TURN_ID") or "").strip()
        record(
            agent_id=agent_id, token_id=cred.get("id"),
            method=(request.method or "")[:10], route=_route(request),
            via="mcp" if getattr(request, "via_mcp", False) else "rest",
            client=client_label(meta.get("HTTP_USER_AGENT", ""), meta.get("HTTP_X_CANOPY_CLIENT", "")),
            ip=client_ip(request)[:64],
            reason=clean_reason(meta.get("HTTP_X_CANOPY_LOGIN_FALLBACK", "")),
            turn_id=turn if _TURN.match(turn) else "",
            status=int(getattr(response, "status_code", 0) or 0),
        )
    except Exception:  # noqa: BLE001 — recording must never fail or change the request
        logger.exception("stored-login: could not record a use")


def held_by(user_ids: set[int]) -> set[int]:
    """Which of these agent logins hold a live stored token (none issued to a turn or machine)."""
    if not user_ids:
        return set()
    from apps.tokens.models import PersonalToken  # noqa: PLC0415 — models imports nothing from here

    return set(PersonalToken.objects.filter(user_id__in=user_ids, revoked_at__isnull=True,
                                            turn_grant__isnull=True, machine_grant__isnull=True)
               .exclude(expires_at__lte=timezone.now()).values_list("user_id", flat=True))


def uses_since(agent_ids: list[int], *, days: int) -> dict[int, int]:
    """{agent id: how many times its stored login was used in the last `days`}."""
    if not agent_ids:
        return {}
    from apps.tokens.models import AgentStoredLoginUse  # noqa: PLC0415 — models imports nothing from here

    since = timezone.localdate() - dt.timedelta(days=days)
    return dict(AgentStoredLoginUse.objects.filter(agent_id__in=agent_ids, day__gte=since)
                .order_by().values("agent_id").annotate(n=Sum("count")).values_list("agent_id", "n"))


def record(*, agent_id, token_id, method: str, route: str, via: str, client: str, ip: str,
           reason: str, turn_id: str, status: int, now=None) -> None:
    """Count one use, writing the day's row at most once a `FLUSH_S`."""
    now = now or timezone.now()
    day = timezone.localdate(now)
    fields = {"agent_id": agent_id, "token_id": token_id, "day": day, "method": method,
              "route": route, "via": via, "client": client, "ip": ip, "reason": reason,
              "turn_id": turn_id}
    key = hashlib.sha256("\x1f".join(str(fields[k]) for k in sorted(fields)).encode()).hexdigest()
    pending = f"stored-login:n:{key}"
    try:
        cache.add(pending, 0, _PENDING_TTL)
        cache.incr(pending)
    except ValueError:  # expired between add and incr
        cache.set(pending, 1, _PENDING_TTL)
    if not cache.add(f"stored-login:flush:{key}", 1, FLUSH_S):
        return  # written within the minute: this use waits in `pending`
    n = int(cache.get(pending) or 1)
    _write(key, fields, n, now, status)
    try:
        cache.decr(pending, n)
    except ValueError:
        pass


def _write(key: str, fields: dict, n: int, now, status: int) -> None:
    from apps.tokens.models import AgentStoredLoginUse  # noqa: PLC0415 — models imports nothing from here

    bump = {"count": F("count") + n, "last_seen": now, "last_status": status}
    if AgentStoredLoginUse.objects.filter(key=key).update(**bump):
        return
    try:
        with transaction.atomic():
            AgentStoredLoginUse.objects.create(key=key, first_seen=now, last_seen=now, count=n,
                                               last_status=status, **fields)
    except IntegrityError:  # another request created it first
        AgentStoredLoginUse.objects.filter(key=key).update(**bump)

"""The host reads what its visitors spent with canopy's agents, to meter or charge them.

    from canopy_sdk.host.usage import usage_records, usage_summary

    usage_summary(config, sub="acct:7f3a", since="2026-12-01")["totals"]["list_price_microusd"]
    # 412000: $0.41 at Anthropic's list price

    page = usage_records(config, after=saved_cursor)
    # upsert page["records"] by id, save page["next_cursor"], and read again while page["more"]

``sub`` is your own id for the person, the visitor assertion's; left out (None), the answer is
about all your visitors, and an empty one is refused. Only your own site's visitors are ever returned. ``config`` is your ``HostConfig``, as for ``host.contacts``.
Raises ``canopy_sdk.usage.UsageError``.
"""
from __future__ import annotations

from collections.abc import Callable

from .. import usage as wire
from .config import HostConfig

__all__ = ["usage_records", "usage_summary"]


def _read(config: HostConfig, url_of: Callable[[str], str], sub: str | None, query: dict, post) -> dict:
    if not (config.canopy_base_url and config.app_name):
        raise wire.UsageError("not_configured", "the host config needs canopy_base_url and app_name")
    if sub is not None:
        query["sub"] = sub
    url = url_of(config.canopy_base_url)
    token = wire.read_token(config.app_name, config.signing_key, url, query, workspace=config.workspace)
    return wire.post(url, token, sender=post)


def usage_summary(config: HostConfig, *, since: str = "", until: str = "", sub: str | None = None, agent: str = "",
                  group_by: str = "person", post: Callable[..., tuple] | None = None) -> dict:
    """``{sub, since, until, group_by, totals, days, groups}`` over UTC days ``since`` to ``until`` (the last 30
    when left out). ``group_by``: ``person``, ``agent``, ``model``, ``day`` or ``conversation``."""
    return _read(config, wire.summary_url, sub,
                 {"since": since, "until": until, "agent": agent, "group_by": group_by}, post)


def usage_records(config: HostConfig, *, after: str = "", limit: int = 200, since: str = "", until: str = "",
                  sub: str | None = None, agent: str = "", post: Callable[..., tuple] | None = None) -> dict:
    """``{records, next_cursor, more}``: the records changed since ``after`` (an earlier ``next_cursor``)."""
    return _read(config, wire.records_url, sub, {"after": after, "limit": limit, "since": since, "until": until,
                                                 "agent": agent}, post)

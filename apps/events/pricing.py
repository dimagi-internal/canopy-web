"""Anthropic's list prices, to say what tokens would have cost on the API.

A subscription has no price per token, so this is what the same calls cost at the public
API's rates (global routing, no batch or volume discount): a basis for charging, never what
canopy was billed. Prices: https://platform.claude.com/docs/en/about-claude/pricing.

A price change ADDS an entry to `_LISTS` dated the day it takes effect and never edits one:
usage is priced by the day it happened, and a box may report an old session again.
"""
from __future__ import annotations

import datetime as dt
import re
from decimal import Decimal
from typing import NamedTuple


class Price(NamedTuple):
    """US dollars per million tokens, which is also micro-dollars per token."""

    input: Decimal
    output: Decimal
    cache_read: Decimal


def _p(input_: str, output: str, cache_read: str) -> Price:
    return Price(Decimal(input_), Decimal(output), Decimal(cache_read))


#: A cache write costs this many times the input price: kept 5 minutes, or an hour.
_WRITE_5M, _WRITE_1H = Decimal("1.25"), Decimal(2)
#: Fast mode costs twice the price on every model that has it.
_FAST = 2
#: Micro-dollars per web search ($10 per 1,000).
_WEB_SEARCH = 10_000

_FABLE_5_2, _FABLE_5_1, _FABLE_5 = _p("8", "40", "0.20"), _p("10", "50", "0.25"), _p("10", "50", "1")
_OPUS_5_5, _OPUS_5 = _p("4", "20", "0.20"), _p("5", "25", "0.50")
_SONNET_5_5, _SONNET_5, _SONNET_4 = _p("2", "10", "0.10"), _p("2", "10", "0.20"), _p("3", "15", "0.30")

#: (the first day it holds, {model: price}), oldest first. As Anthropic publishes them.
_LISTS: tuple[tuple[dt.date, dict[str, Price]], ...] = (
    (dt.date(2026, 1, 1), {
        "claude-fable-5-2": _FABLE_5_2, "claude-mythos-5-2": _FABLE_5_2,
        "claude-fable-5-1": _FABLE_5_1, "claude-mythos-5-1": _FABLE_5_1,
        "claude-fable-5": _FABLE_5, "claude-mythos-5": _FABLE_5,
        "claude-opus-5-6": _OPUS_5_5, "claude-opus-5-5": _OPUS_5_5,
        "claude-opus-5": _OPUS_5, "claude-opus-4-8": _OPUS_5, "claude-opus-4-7": _OPUS_5,
        "claude-opus-4-6": _OPUS_5, "claude-opus-4-5": _OPUS_5,
        "claude-sonnet-5-6": _SONNET_5_5, "claude-sonnet-5-5": _SONNET_5_5, "claude-sonnet-5": _SONNET_5,
        "claude-sonnet-4-6": _SONNET_4, "claude-sonnet-4-5": _SONNET_4, "claude-sonnet-4": _SONNET_4,
        "claude-haiku-5-5": _p("0.10", "0.50", "0.01"), "claude-haiku-4-5": _p("1", "5", "0.10"),
    }),
)
#: Models that cost more when one call's prompt is over 100,000 tokens.
_LONG_PROMPT = {"claude-haiku-5-5": _p("0.50", "2.50", "0.05")}

_SUFFIX = re.compile(r"(\[1m\]|-\d{8}|@\d{8})+$")


def model_id(model: str) -> str:
    """A model's plain id: without a release date or a context-window mark."""
    return _SUFFIX.sub("", (model or "").strip().lower())


def price_of(model: str, day: dt.date, *, long_prompt: bool = False) -> Price | None:
    """The list price of `model` on `day`, or None when canopy has none for it."""
    model = model_id(model)
    if long_prompt and model in _LONG_PROMPT:
        return _LONG_PROMPT[model]
    found = None
    for since, prices in _LISTS:
        if since <= day and model in prices:
            found = prices[model]
    return found


def list_price(model: str, day: dt.date, *, input_tokens: int = 0, output_tokens: int = 0, cache_read_tokens: int = 0,
               cache_creation_tokens: int = 0, cache_1h_tokens: int = 0, web_searches: int = 0,
               fast: bool = False, long_prompt: bool = False) -> Decimal | None:
    """What calls cost at list price, in micro-dollars (unrounded), or None for a model without one.
    `cache_1h_tokens` is the part of `cache_creation_tokens` kept an hour; the rest is priced as 5 minutes."""
    p = price_of(model, day, long_prompt=long_prompt)
    if p is None:
        return None
    hour = min(cache_1h_tokens, cache_creation_tokens)
    tokens = (p.input * input_tokens + p.output * output_tokens + p.cache_read * cache_read_tokens
              + p.input * _WRITE_5M * (cache_creation_tokens - hour) + p.input * _WRITE_1H * hour)
    return tokens * (_FAST if fast else 1) + _WEB_SEARCH * web_searches

"""The API routes closest to an address no route matches, so the 404 says where to go instead.

It names route TEMPLATES only, the ones `/api/openapi.json` already lists to anyone: never the
caller's own words, never whether a thing exists, and never a route kept out of the schema.
"""
from __future__ import annotations

import re
from collections.abc import Callable
from difflib import SequenceMatcher
from functools import lru_cache

from django.urls import Resolver404, resolve
from django.urls.converters import get_converters
from ninja import NinjaAPI
from ninja.utils import normalize_path, replace_path_param_notation

#: How many routes are named, and the longest address looked at (the work is bounded by both).
MOST = 3
_MAX_SEGMENTS, _MAX_SEGMENT = 12, 80
#: A segment left out, one too many, or another word altogether.
_GAP, _OTHER = 1.0, 1.5
#: The value does not fit the parameter's own type (`{uuid:…}`): the right route, the wrong id.
_MISFIT = 0.5
#: A parameter takes any word, so a route that spells the word itself comes first.
_ANY = 0.05
#: Two words this alike are one word mistyped.
_ALIKE = 0.7

_PARAM = re.compile(r"\{(?:([a-z]+):)?([^}]+)\}")
#: A route this much further off than the best one is not named beside it.
_NEAR = 0.6


#: The API whose routes are named; `apps/api/api.py` sets it (this module is below that one).
_api: NinjaAPI | None = None


def names_routes_of(api: NinjaAPI) -> None:
    global _api
    _api = api
    _routes.cache_clear()
    _views.cache_clear()


@lru_cache(maxsize=1)
def _routes() -> tuple[tuple[tuple[str, ...], str, frozenset[str]], ...]:
    """Every documented route as (segments, template, methods). Routes are registered once, at import."""
    found: dict[str, set[str]] = {}
    for bound in (_api._get_bound_routers() if _api is not None else ()):
        for path, view in bound.path_operations.items():
            methods = {m for op in view.operations if op.include_in_schema for m in op.methods}
            if methods:
                template = re.sub("/+", "/", "/" + "/".join(p for p in (bound.prefix, path) if p))
                found.setdefault(template, set()).update(methods)
    return tuple((_segments(t), t, frozenset(m)) for t, m in sorted(found.items()))


@lru_cache(maxsize=1)
def _views() -> dict[tuple[str, str], Callable]:
    """(method, Django route) -> the view behind it."""
    found: dict[tuple[str, str], Callable] = {}
    for bound in (_api._get_bound_routers() if _api is not None else ()):
        for path, view in bound.path_operations.items():
            route = "/".join(p for p in map(replace_path_param_notation, (bound.prefix, path)) if p)
            for op in view.operations:
                for method in op.methods:
                    found.setdefault((method, normalize_path(route).lstrip("/")), op.view_func)
    return found


def view_at(method: str, path: str) -> Callable | None:
    """The view that answers `method path` (`/api/…`, no workspace prefix), or None."""
    try:
        route = resolve(path).route
    except Resolver404:
        return None
    return _views().get((method.upper(), route.removeprefix("api/")))


def _segments(path: str) -> tuple[str, ...]:
    return tuple(s for s in path.split("/") if s)


def _cost(word: str, part: str, alike: dict[tuple[str, str], float]) -> float:
    if word == part:
        return 0.0
    param = _PARAM.fullmatch(part)
    if param:
        kind = get_converters().get(param.group(1) or "str")
        return _ANY if kind is None or re.fullmatch(kind.regex, word) else _MISFIT
    if (word, part) not in alike:
        match = SequenceMatcher(None, word, part, autojunk=False)
        same = match.ratio() if min(match.real_quick_ratio(), match.quick_ratio()) >= _ALIKE else 0.0
        alike[word, part] = 1 - same if same >= _ALIKE else _OTHER
    return alike[word, part]


def _distance(words: tuple[str, ...], parts: tuple[str, ...], alike: dict) -> float:
    """Edit distance between the two, a segment at a time."""
    row = [i * _GAP for i in range(len(parts) + 1)]
    for n, word in enumerate(words, 1):
        above, row = row, [n * _GAP]
        for i, part in enumerate(parts, 1):
            row.append(min(above[i] + _GAP, row[-1] + _GAP, above[i - 1] + _cost(word, part, alike)))
    return row[-1]


def _readings(words: tuple[str, ...]) -> list[tuple[tuple[str, ...], float]]:
    """The address as written, and with a workspace written in the wrong place taken out (at a small
    cost, so an address right as it stands wins): `…/w/<slug>/…`, or `workspaces/<slug>/…` in front."""
    read = [(words, 0.0)]
    if "w" in words:
        at = words.index("w")
        read.append((words[:at] + words[at + 2:], _ANY))
    if words[0] in ("workspace", "workspaces") and len(words) > 2:
        read.append((words[2:], _ANY))
    return [(w, cost) for w, cost in read if w]


def closest(path: str, method: str = "") -> list[str]:
    """Up to MOST routes like `path` (`/api/…`), nearest first, as `GET, PATCH /api/agents/{slug}/`."""
    words = _segments(path)[1:]
    if not words or len(words) > _MAX_SEGMENTS or any(len(w) > _MAX_SEGMENT for w in words):
        return []
    alike: dict[tuple[str, str], float] = {}
    ranked: dict[str, tuple[float, int, bool, str, frozenset[str]]] = {}
    for read, start in _readings(words):
        for parts, template, methods in _routes():
            if abs(len(parts) - len(read)) > 2:
                continue
            cost = start + _distance(read, parts, alike)
            shared = sum(p in read or any(alike.get((w, p), _OTHER) < _GAP for w in read) for p in parts)
            # No guess when more is wrong than right, or no word of the route was written at all.
            if shared and cost <= max(_GAP, len(read) / 2) + 2 * _ANY:
                this = (cost, -shared, method not in methods, template, methods)
                ranked[template] = min(this, ranked.get(template, this), key=lambda r: r[:4])
    best = sorted(ranked.values(), key=lambda r: r[:4])[:MOST]
    return [f"{', '.join(sorted(m))} /api{t}" for cost, _, _, t, m in best if cost <= best[0][0] + _NEAR]


def said(path: str, method: str = "", *, pinned: bool = False) -> str:
    """What the 404 for `path` says. `pinned`: the address named a workspace in the right place."""
    near = closest(path, method)
    where = "/api/w/{workspace}" if pinned else "/api"
    text = "no API route matches this address"
    if near:
        text += ". Closest: " + "; ".join(n.replace(" /api", f" {where}", 1) for n in near)
    return (text + ". A workspace goes right after /api, as /api/w/{workspace}/…, and "
            "/api/openapi.json lists every route.")

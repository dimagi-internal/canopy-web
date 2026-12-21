"""The closed words of products and their areas: what a slug, an area key, a metric and an error class may look like.

Closed on purpose. An area's weekly numbers are counts a product sends canopy and Brain's learners read, so the shapes
below are what make storing an id, an email or a sentence impossible: a metric is one of `METRICS`, a value is a
non-negative int, an area key is kebab-case, and the only free-standing word ever stored, an error class, must look
like a class name (`ERROR_CLASS`). Every writer checks with these, and `AreaWeek.save` checks again."""
from __future__ import annotations

import datetime as dt
import fnmatch
import re

#: A product slug or an area key: kebab-case, a letter first, at most 64.
KEY = re.compile(r"^[a-z][a-z0-9]*(?:-[a-z0-9]+)*$")
KEY_MAX = 64
#: The area the requests no area claims are counted in (the contract's `unmapped`). Never a manifest key.
UNMAPPED = "_unmapped"
#: An exception or class name, optionally dotted by its module: `PermissionDenied`, `requests.Timeout`. Never a
#: message: no space, no `@`, no digit run, and a word that is not CamelCase must end like a failure.
ERROR_CLASS = re.compile(r"^(?:[a-z_][a-z0-9_]{0,40}\.){0,5}[A-Z][A-Za-z0-9]{1,63}$")
_FAILURE_ENDINGS = ("Error", "Exception", "Timeout", "Denied", "Refused", "NotFound", "Failure", "Failed",
                    "Unavailable", "Invalid", "Exceeded", "Conflict", "Forbidden", "Unauthorized", "Interrupt")
#: Error classes kept per area and week at most, the biggest first.
MOST_ERROR_CLASSES = 20

#: The metrics an area's week may carry (CONTRACT §2), and the one canopy adds for itself:
#:   requests       requests (web and API) or, for canopy, MCP calls to the area's tools
#:   actions        the things people did there that change something
#:   people         distinct people (a count, never who)
#:   sessions       distinct sessions or conversations
#:   errors         requests that failed
#:   error_class    errors of one class (`dim` is the class name, `ERROR_CLASS`)
#:   p95_ms         the 95th percentile response time
#:   views          page views
#:   top_share_pct  the share (0-100) of the area's use that came from its busiest person: the power-user signal, no name
REQUESTS, ACTIONS, PEOPLE, SESSIONS, ERRORS, ERROR_CLASS_METRIC, P95_MS, VIEWS, TOP_SHARE_PCT = (
    "requests", "actions", "people", "sessions", "errors", "error_class", "p95_ms", "views", "top_share_pct")
METRICS = (REQUESTS, ACTIONS, PEOPLE, SESSIONS, ERRORS, ERROR_CLASS_METRIC, P95_MS, VIEWS, TOP_SHARE_PCT)
#: The metrics a payload's `metrics` object may name (`error_classes` is its own object).
PAYLOAD_METRICS = (REQUESTS, ACTIONS, PEOPLE, SESSIONS, ERRORS, P95_MS, VIEWS, TOP_SHARE_PCT)
#: Which way is better, for an outcome signal (`brain.outcomes`) and a screen: errors and slowness down, use up.
BETTER = {REQUESTS: "up", ACTIONS: "up", PEOPLE: "up", SESSIONS: "up", VIEWS: "up", ERRORS: "down",
          ERROR_CLASS_METRIC: "down", P95_MS: "down", TOP_SHARE_PCT: "down"}
#: The largest value a metric may carry: a count past this is a bug, not a week.
MAX_VALUE = 10**12

#: What an area's matchers may name (CONTRACT §1, plus `agents`: canopy agent slugs whose runs are the area's).
MATCHER_KINDS = ("code", "docs", "routes", "mcp_tools", "events", "agents")
MATCHER_MAX = 50
#: A matcher: a glob, a path prefix, a tool pattern or an event key. Printable, no space, no `@`, no query string.
MATCHER = re.compile(r"^[A-Za-z0-9_./:*\-{}\[\]?]{1,200}$")


def is_key(value: str) -> bool:
    return isinstance(value, str) and len(value) <= KEY_MAX and bool(KEY.match(value))


def is_area_key(value: str) -> bool:
    return value == UNMAPPED or is_key(value)


def is_error_class(value: str) -> bool:
    if not isinstance(value, str) or not ERROR_CLASS.match(value):
        return False
    name = value.rsplit(".", 1)[-1]
    return sum(c.isupper() for c in name) >= 2 or name.endswith(_FAILURE_ENDINGS)


def is_monday(day: dt.date) -> bool:
    return isinstance(day, dt.date) and day.weekday() == 0


def check_matchers(raw) -> dict[str, list[str]]:
    """`raw` as stored matchers: only `MATCHER_KINDS`, each a list of at most `MATCHER_MAX` matchers. ValueError
    naming what is wrong otherwise."""
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ValueError("matchers is an object of lists")
    extra = set(raw) - set(MATCHER_KINDS)
    if extra:
        raise ValueError(f"matchers name only {', '.join(MATCHER_KINDS)}, not {', '.join(sorted(extra))}")
    out: dict[str, list[str]] = {}
    for kind in MATCHER_KINDS:
        items = raw.get(kind) or []
        if not isinstance(items, list) or len(items) > MATCHER_MAX:
            raise ValueError(f"{kind} is a list of at most {MATCHER_MAX}")
        clean = []
        for item in items:
            if not isinstance(item, str) or not MATCHER.match(item.strip()):
                raise ValueError(f"{kind}: {str(item)[:60]!r} is not a glob, path prefix or name")
            if item.strip() not in clean:
                clean.append(item.strip())
        if clean:
            out[kind] = clean
    return out


def matches(pattern: str, name: str) -> bool:
    """A tool, agent or event `name` against a manifest pattern: exact, or `prefix*` / any fnmatch glob."""
    if not pattern or not name:
        return False
    if any(c in pattern for c in "*?["):
        return fnmatch.fnmatchcase(name, pattern)
    return name == pattern


def route_matches(prefix: str, route: str) -> bool:
    """A route (a URL pattern such as `/w/:workspace/brain`) against a manifest `routes` prefix: a prefix that ends a
    segment, so `/w/:workspace/brain` claims `/w/:workspace/brain/x` but not `/w/:workspace/brainstorm`."""
    if not prefix or not route:
        return False
    p = prefix.rstrip("/")
    return route == p or route.startswith(p + "/") or (prefix.endswith("/") and route.startswith(prefix))

"""The closed words of products and their areas: what a slug, an area key, a metric and an error class may look like.

Closed on purpose. An area's weekly numbers are counts a product sends canopy and Brain's learners read, so the shapes
below are what make storing an id, an email or a sentence impossible: a metric is one of `METRICS`, a value is a
non-negative int, an area key is kebab-case, and the only free-standing words ever stored are an error class, which
must look like a class name (`ERROR_CLASS`), and an item of an area, a kebab-case key too short of digits to be an id
(`is_item_key`). Every writer checks with these, and `AreaWeek.save` checks again. The patterns say
what the WHOLE word looks like: they are used with `fullmatch`, because `$` lets a final newline through."""
from __future__ import annotations

import datetime as dt
import fnmatch
import re

#: A product slug or an area key: kebab-case, a letter first, at most 64.
KEY = re.compile(r"[a-z][a-z0-9]*(?:-[a-z0-9]+)*")
KEY_MAX = 64
#: The area the requests no area claims are counted in (a report's `unmapped`). Never a manifest key.
UNMAPPED = "_unmapped"
#: The longest name and description of a product or an area.
NAME_MAX, DESCRIPTION_MAX = 100, 500
#: An exception or class name, optionally dotted by its module: `PermissionDenied`, `requests.Timeout`. Never a
#: message: no space, no `@`, no digit run, and a word that is not CamelCase must end like a failure.
ERROR_CLASS = re.compile(r"(?:[a-z_][a-z0-9_]{0,40}\.){0,5}[A-Z][A-Za-z0-9]{1,63}")
_FAILURE_ENDINGS = ("Error", "Exception", "Timeout", "Denied", "Refused", "NotFound", "Failure", "Failed",
                    "Unavailable", "Invalid", "Exceeded", "Conflict", "Forbidden", "Unauthorized", "Interrupt")
#: Error classes kept per area and week at most, the biggest first.
MOST_ERROR_CLASSES = 20

#: The metrics an area's week may carry:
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
#: What is counted of each ITEM of an area, one of the things people pick from there (a template, a report, a lesson):
#: how many times it was opened, how many times someone was still there three minutes later, and how many times someone
#: tried something there that is not allowed. Times, never people, so each may be added up.
OPENED, STAYED, BLOCKED = "opened", "stayed", "blocked"
ITEM_COUNTS = (OPENED, STAYED, BLOCKED)
#: The stored metric of each item count (`dim` is the item's key).
ITEM_METRICS = {f"item_{c}": c for c in ITEM_COUNTS}
#: Items an area may report, and a whole report.
MOST_ITEMS, MOST_REPORT_ITEMS = 200, 1000
#: The digits an item's key may hold: enough for `covid-19` or `plan-2026`, too few for a uuid or a record number.
ITEM_KEY_DIGITS = 4
METRICS = (REQUESTS, ACTIONS, PEOPLE, SESSIONS, ERRORS, ERROR_CLASS_METRIC, P95_MS, VIEWS, TOP_SHARE_PCT, *ITEM_METRICS)
#: The metrics whose rows carry a word (`AreaWeek.dim`).
DIM_METRICS = (ERROR_CLASS_METRIC, *ITEM_METRICS)
#: The metrics a payload's `metrics` object may name (`error_classes` is its own object, an area's `items` their own list).
PAYLOAD_METRICS = (REQUESTS, ACTIONS, PEOPLE, SESSIONS, ERRORS, P95_MS, VIEWS, TOP_SHARE_PCT)
#: Which way is better, for an outcome signal (`brain.outcomes`) and a screen: errors and slowness down, use up.
BETTER = {REQUESTS: "up", ACTIONS: "up", PEOPLE: "up", SESSIONS: "up", VIEWS: "up", ERRORS: "down",
          ERROR_CLASS_METRIC: "down", P95_MS: "down", TOP_SHARE_PCT: "down"}
#: What kind of number each metric is. Only a `sum` may be added across areas or weeks: the same person or session is
#: behind many of them, and a percentile or a share of two weeks is not the sum, nor the mean, of theirs.
SUM, DISTINCT, PERCENTILE, SHARE = "sum", "distinct", "percentile", "share"
KIND = {REQUESTS: SUM, ACTIONS: SUM, ERRORS: SUM, ERROR_CLASS_METRIC: SUM, VIEWS: SUM, PEOPLE: DISTINCT,
        SESSIONS: DISTINCT, P95_MS: PERCENTILE, TOP_SHARE_PCT: SHARE}
#: What each metric counts when a product does not say (a report's `definitions` says it for that product).
MEANS = {
    REQUESTS: "Requests to the area, web and API.",
    ACTIONS: "Things done there that change something.",
    PEOPLE: "Different people who used it.",
    SESSIONS: "Different sessions or conversations that used it.",
    ERRORS: "Requests that failed.",
    P95_MS: "The time 95% of its requests finished within, in milliseconds.",
    VIEWS: "Page views.",
    TOP_SHARE_PCT: "The share of its use that came from its busiest person.",
}

#: Who a split number is of: a `person` using the product themselves, through its own interface, or an `agent`: an AI
#: agent or other software calling it, one working for a person included. "" is everyone, the area's total.
EVERYONE, PERSON, AGENT = "", "person", "agent"
ACTORS = (PERSON, AGENT)
#: The metrics that may be split by actor.
SPLIT_METRICS = (REQUESTS, ACTIONS, PEOPLE, SESSIONS, ERRORS, VIEWS)

#: What a product says a metric counts: words about the number, never about a person (no address fits).
MEANING = re.compile(r"[^@\x00-\x1f]{1,300}")
#: Where a product counted from (`audit_trail`, `umami`), as kept.
COUNTED_FROM = re.compile(r"[a-z][a-z0-9_.-]{0,39}")

#: The largest value a metric may carry: a count past this is a bug, not a week.
MAX_VALUE = 10**12

#: What an area is: a feature a person would say they use, or a foundation the features stand on (sign-in, agent
#: access, an admin screen), which is judged by whether it works and not by how much it is used.
FEATURE, FOUNDATION = "feature", "foundation"
AREA_KINDS = (FEATURE, FOUNDATION)

#: What an area's matchers may name ; `agents` are canopy agent slugs, whose runs are the area's.
MATCHER_KINDS = ("code", "docs", "routes", "mcp_tools", "events", "agents")
MATCHER_MAX = 50
#: A matcher: a glob, a folder or route prefix, or a name. Printable, no space, no `@`, no query string.
MATCHER = re.compile(r"[A-Za-z0-9_./:*\-{}\[\]?]{1,200}")


def is_key(value: str) -> bool:
    return isinstance(value, str) and len(value) <= KEY_MAX and bool(KEY.fullmatch(value))


def is_item_key(value: str) -> bool:
    return is_key(value) and sum(c.isdecimal() for c in value) <= ITEM_KEY_DIGITS


def one_line(value, what: str, most: int, *, required: bool = False) -> str:
    """`value` as one line of text of at most `most` characters. ValueError naming `what` otherwise."""
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise ValueError(f"{what} is text")
    value = " ".join(value.split())
    if required and not value:
        raise ValueError(f"{what} is required")
    if len(value) > most:
        raise ValueError(f"{what} is at most {most} characters")
    return value


def is_area_key(value: str) -> bool:
    return value == UNMAPPED or is_key(value)


def is_error_class(value: str) -> bool:
    if not isinstance(value, str) or not ERROR_CLASS.fullmatch(value):
        return False
    name = value.rsplit(".", 1)[-1]
    return sum(c.isupper() for c in name) >= 2 or name.endswith(_FAILURE_ENDINGS)


def adds_up(metric: str) -> bool:
    return KIND.get(metric) == SUM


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
            if not isinstance(item, str) or not MATCHER.fullmatch(item.strip()):
                raise ValueError(f"{kind}: {str(item)[:60]!r} is not a glob, a prefix or a name")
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


def path_matches(pattern: str, path: str) -> bool:
    """A file's `path` against a manifest `code` matcher: the file itself, a glob, or a folder (`shop/reviews/`) with
    everything under it."""
    return matches(pattern, path) or (pattern.endswith("/") and path.startswith(pattern))


def route_matches(prefix: str, route: str) -> bool:
    """A route (a URL pattern such as `/w/:workspace/brain`) against a manifest `routes` prefix: a prefix that ends a
    segment, so `/w/:workspace/brain` claims `/w/:workspace/brain/x` but not `/w/:workspace/brainstorm`."""
    if not prefix or not route:
        return False
    p = prefix.rstrip("/")
    return route == p or route.startswith(p + "/") or (prefix.endswith("/") and route.startswith(prefix))

"""Log every request that takes longer than a threshold, with what it spent.

Labs serves everything from one uvicorn process, so one slow request stalls the
ones queued behind it (a normally fast read every page waits on, such as
`/api/me/`, then takes seconds). The access log says which paths were hit and
never how long they took, so the request doing the stalling cannot be named.
This names it: route template (never the concrete
path — it can carry a share token; apps/common/log_redact.py), status, wall time, and how
much of that was the database (count + time), at WARNING so it is greppable in
CloudWatch (`SLOW_REQUEST`). The numbers are also fields of the JSON line (`ms`,
`db_queries`, `db_ms`, `cpu_ms`, `status_code`), so a query can sort on them.

`repeats=` names the queries the request ran most often (`12xSELECT harness_runner[id]`:
verb, table, the columns it filtered on). A request that runs hundreds of queries is
almost always one query per row, and this says which one without a profiler or a
shell on prod. Identifiers only, never a value: Django keeps parameters out of the SQL
text, and only `[a-z0-9_]` names are read from it. Each named query carries `@` the
code that ran it (`workspaces/services.py:309<agents/holding.py:40`: innermost app
frames first, file and line only), read once when a statement reaches `SITE_AT` runs —
so the line says not only what repeated but who asked.

`slowest=` names the statements that took the most time in all, with the ms each spent.
Many queries at ~1ms each is a count problem (`repeats=`); one query at 800ms is an index
or a column problem, and this is what tells the two apart.

`cpu_ms=` is the CPU this request's own thread used. Wall time far above `db_ms` +
`cpu_ms` is time spent waiting for the GIL, a lock or I/O that is not a query; wall time
close to `cpu_ms` is Python work. Locally the two are close, so a large gap only on prod
names contention rather than code.

A request that merely WAITED behind a slow one is not slow inside Django and is
not logged — which is the point: the lines that appear are the culprits.
"""
from __future__ import annotations

import logging
import os
import re
import sys
import time
from collections import Counter

from django.db import connection

from apps.common import request_profile, slow_plans
from apps.common.log_redact import path_template

logger = logging.getLogger("canopy.slow_requests")

# Milliseconds. 0 disables. Overridable per deployment without a code change.
THRESHOLD_MS = int(os.environ.get("CANOPY_SLOW_REQUEST_MS", "1000"))

#: How many query shapes `repeats=` names, and how often one must run to be named.
REPEATS_SHOWN = 3
REPEATS_MIN = 3
#: A statement's call site is read when it has run this many times (once per statement).
SITE_AT = 10
#: A statement this slow has its call site read at once, however often it ran.
SITE_SLOW_MS = 50
#: How many statements `slowest=` names (by total time spent in each).
SLOWEST_SHOWN = 3
#: How many app frames a call site names.
SITE_FRAMES = 6
#: Frames that only pass a statement on, never the code that ran it: a statement
#: wrapper installed outside this one (the request memo's write watcher) sits on the stack.
_SKIP = ("/apps/common/", "/apps/events/audit.py", "/apps/brain/lineage.py",
         "/apps/workspaces/request_memo.py")

_TABLE = re.compile(r'\b(?:FROM|INTO|UPDATE) "([a-z0-9_]+)"')
_FILTER = re.compile(r'"[a-z0-9_]+"\."([a-z0-9_]+)" (?:=|IN\b|IS\b)')


def query_shape(sql: str) -> str:
    """`SELECT harness_runner[id]`: the verb, the first table, and the columns the
    WHERE clause filters on. Identifiers only."""
    verb = (sql.lstrip().split(None, 1) or ["?"])[0].upper()[:8]
    table = _TABLE.search(sql)
    where = sql.split(" WHERE ", 1)[1] if " WHERE " in sql else ""
    cols = sorted(set(_FILTER.findall(where)))[:4]
    return f"{verb} {table.group(1) if table else '?'}[{','.join(cols)}]"


def call_site() -> str:
    """The innermost app frames running now, `file:line` joined by `<`. Code locations
    only: never a local, an argument or a value."""
    out = []
    f = sys._getframe(1)
    while f is not None and len(out) < SITE_FRAMES:
        fn = f.f_code.co_filename
        if "/apps/" in fn and not any(s in fn for s in _SKIP):
            out.append(f"{fn.rsplit('/apps/', 1)[1]}:{f.f_lineno}")
        f = f.f_back
    return "<".join(out)


def _repeats(shapes: Counter, sites: dict | None = None) -> str:
    top = [(n, s) for s, n in shapes.most_common(REPEATS_SHOWN) if n >= REPEATS_MIN]
    sites = sites or {}
    return ";".join(f"{n}x{s}" + (f"@{sites[s]}" if sites.get(s) else "") for n, s in top) or "-"


def _slowest(spent: Counter, runs: Counter, sites: dict) -> str:
    """The statements that took the most time in all (`2x SELECT …:340ms@site`), so a
    request whose time is in ONE slow query — not in many fast ones — says which."""
    top = spent.most_common(SLOWEST_SHOWN)
    return ";".join(
        f"{runs[sql]}x{query_shape(sql)}:{s * 1000:.0f}ms" + (f"@{sites[sql]}" if sites.get(sql) else "")
        for sql, s in top
    ) or "-"


class SlowRequestLogMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if THRESHOLD_MS <= 0:
            return self.get_response(request)
        db = {"n": 0, "s": 0.0}
        shapes: Counter = Counter()
        spent: Counter = Counter()
        sites: dict = {}

        def count(execute, sql, params, many, context):
            if slow_plans.explaining():  # our own EXPLAIN of a slow statement: not the request's
                return execute(sql, params, many, context)
            t = time.perf_counter()
            ok = False
            try:
                result = execute(sql, params, many, context)
                ok = True
                return result
            finally:
                took = time.perf_counter() - t
                db["n"] += 1
                db["s"] += took
                shapes[sql] += 1
                spent[sql] += took
                if sql not in sites and (shapes[sql] == SITE_AT or took * 1000 >= SITE_SLOW_MS):
                    sites[sql] = call_site()
                if ok and not many and took * 1000 >= slow_plans.PLAN_MS > 0:
                    slow_plans.maybe_log(sql, params, took * 1000,
                                         f"{path_template(request.path, request)} {query_shape(sql)}@{sites.get(sql, '')}")

        # One in N requests to the chosen routes runs under a stack sampler (off by default;
        # apps/common/request_profile.py), so a slow one can say where its CPU went.
        prof = request_profile.start() if request_profile.chosen(request.path) else None
        start, cpu_start = time.perf_counter(), time.thread_time()
        try:
            with connection.execute_wrapper(count):
                response = self.get_response(request)
        finally:
            if prof is not None:
                prof.disable()
        ms = (time.perf_counter() - start) * 1000
        cpu_ms = (time.thread_time() - cpu_start) * 1000
        if ms >= THRESHOLD_MS:
            by_shape: Counter = Counter()
            site_of: dict = {}
            for sql, n in shapes.most_common():  # shaped only for a slow request, once per distinct SQL
                shape = query_shape(sql)
                by_shape[shape] += n
                if sql in sites:
                    site_of.setdefault(shape, sites[sql])  # the most-run statement of the shape
            route = path_template(request.path, request)
            logger.warning(
                "SLOW_REQUEST %s %s status=%s ms=%d db_queries=%d db_ms=%d cpu_ms=%d repeats=%s slowest=%s%s",
                request.method, route,
                getattr(response, "status_code", "?"),
                ms, db["n"], db["s"] * 1000, cpu_ms, _repeats(by_shape, site_of),
                _slowest(spent, shapes, sites),
                # A profiled request ran slower (the sampler's own cost): a measurement leaves it out.
                " profiled=1" if prof is not None else "",
                # The request names the caller and its request id (request_context.RequestIdFilter).
                extra={"request": request, "status_code": getattr(response, "status_code", None),
                       "ms": round(ms), "db_queries": db["n"], "db_ms": round(db["s"] * 1000),
                       "cpu_ms": round(cpu_ms)},
            )
            if prof is not None:
                request_profile.log(prof, request.method, route, ms)
        return response

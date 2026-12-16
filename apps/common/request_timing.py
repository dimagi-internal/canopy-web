"""Log every request that takes longer than a threshold, with what it spent.

Labs serves everything from one uvicorn process, so one slow request stalls the
ones queued behind it (a normally fast read every page waits on, such as
`/api/me/`, then takes seconds). The access log says which paths were hit and
never how long they took, so the request doing the stalling cannot be named.
This names it: route template (never the concrete
path — it can carry a share token; apps/common/log_redact.py), status, wall time, and how
much of that was the database (count + time), at WARNING so it is greppable in
CloudWatch (`SLOW_REQUEST`).

`repeats=` names the queries the request ran most often (`12xSELECT harness_runner[id]`:
verb, table, the columns it filtered on). A request that runs hundreds of queries is
almost always one query per row, and this says which one without a profiler or a
shell on prod. Identifiers only, never a value: Django keeps parameters out of the SQL
text, and only `[a-z0-9_]` names are read from it.

A request that merely WAITED behind a slow one is not slow inside Django and is
not logged — which is the point: the lines that appear are the culprits.
"""
from __future__ import annotations

import logging
import os
import re
import time
from collections import Counter

from django.db import connection

from apps.common.log_redact import path_template

logger = logging.getLogger("canopy.slow_requests")

# Milliseconds. 0 disables. Overridable per deployment without a code change.
THRESHOLD_MS = int(os.environ.get("CANOPY_SLOW_REQUEST_MS", "1000"))

#: How many query shapes `repeats=` names, and how often one must run to be named.
REPEATS_SHOWN = 3
REPEATS_MIN = 3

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


def _repeats(shapes: Counter) -> str:
    top = [(n, s) for s, n in shapes.most_common(REPEATS_SHOWN) if n >= REPEATS_MIN]
    return ";".join(f"{n}x{s}" for n, s in top) or "-"


class SlowRequestLogMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if THRESHOLD_MS <= 0:
            return self.get_response(request)
        db = {"n": 0, "s": 0.0}
        shapes: Counter = Counter()

        def count(execute, sql, params, many, context):
            t = time.perf_counter()
            try:
                return execute(sql, params, many, context)
            finally:
                db["n"] += 1
                db["s"] += time.perf_counter() - t
                shapes[sql] += 1

        start = time.perf_counter()
        with connection.execute_wrapper(count):
            response = self.get_response(request)
        ms = (time.perf_counter() - start) * 1000
        if ms >= THRESHOLD_MS:
            by_shape: Counter = Counter()
            for sql, n in shapes.items():  # shaped only for a slow request, once per distinct SQL
                by_shape[query_shape(sql)] += n
            logger.warning(
                "SLOW_REQUEST %s %s status=%s ms=%d db_queries=%d db_ms=%d repeats=%s",
                request.method, path_template(request.path, request),
                getattr(response, "status_code", "?"),
                ms, db["n"], db["s"] * 1000, _repeats(by_shape),
            )
        return response

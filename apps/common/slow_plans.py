"""The plan Postgres chose for a slow statement, logged without a value in it.

`SLOW_REQUEST slowest=` says WHICH statement took the time; this says WHY: the plan's
shape — each node's type, the table or index it reads, the rows Postgres expected —
as one `SLOW_PLAN` line. A `Seq Scan` over a big table where an `Index Scan` was meant
is a missing or unusable index; a node expecting 1 row that ran a subquery per row of
thousands is a correlated subquery the planner could not turn around. Nobody needs a
shell on prod, or `EXPLAIN` by hand, to tell those apart.

Plain `EXPLAIN` (planning only, never `ANALYZE`: the statement is not run again), on
the request's own connection, inside a savepoint when a transaction is open so a
failure cannot poison the request. Only the plan's structural keys are read — never a
`Filter`, `Index Cond` or any other text that carries a parameter's value. At most once
per statement per process an hour, and `BUDGET_PER_HOUR` plans in all.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time

from django.db import connection, transaction

logger = logging.getLogger("canopy.slow_requests")

#: A statement at least this slow (ms) has its plan logged. 0 turns it off.
PLAN_MS = int(os.environ.get("CANOPY_SLOW_PLAN_MS", "300"))
EVERY_S = 60 * 60
BUDGET_PER_HOUR = 30
MAX_NODES = 30

_local = threading.local()
_lock = threading.Lock()
_seen: dict[str, float] = {}
_spent: list[float] = []


def explaining() -> bool:
    """True while this thread runs an EXPLAIN of its own (the timing wrapper skips it)."""
    return getattr(_local, "on", False)


def _is_read(sql: str) -> bool:
    head = (sql.lstrip().split(None, 1) or [""])[0].upper()
    return head == "SELECT"


def _due(sql: str) -> bool:
    now = time.monotonic()
    key = hashlib.sha1(sql.encode()).hexdigest()
    with _lock:
        _spent[:] = [t for t in _spent if now - t < EVERY_S]
        if len(_spent) >= BUDGET_PER_HOUR or now - _seen.get(key, float("-inf")) < EVERY_S:
            return False
        _seen[key] = now
        _spent.append(now)
        if len(_seen) > 1000:
            for k in [k for k, t in _seen.items() if now - t >= EVERY_S]:
                del _seen[k]
        return True


def summarize(plan: dict) -> str:
    """`depth:Node Type name~rows` for each node, depth-first: structure only."""
    out: list[str] = []

    def walk(node: dict, depth: int) -> None:
        if len(out) >= MAX_NODES:
            return
        name = node.get("Relation Name") or node.get("Index Name") or node.get("CTE Name") or ""
        part = f"{depth}:{node.get('Node Type', '?')}"
        if node.get("Index Name") and node.get("Relation Name"):
            part += f" {node['Relation Name']}/{node['Index Name']}"
        elif name:
            part += f" {name}"
        if node.get("Subplan Name"):
            part += f" [{node['Subplan Name']}]"
        part += f"~{int(node.get('Plan Rows', 0))}"
        out.append(part)
        for child in node.get("Plans") or ():
            walk(child, depth + 1)

    walk(plan, 0)
    return ";".join(out)


def maybe_log(sql: str, params, took_ms: float, where: str) -> None:
    """Log the plan of `sql` if it is a slow read not explained lately. Never raises."""
    if PLAN_MS <= 0 or took_ms < PLAN_MS or explaining() or connection.vendor != "postgresql":
        return
    if not _is_read(sql) or not _due(sql):
        return
    _local.on = True
    try:
        if connection.in_atomic_block:
            with transaction.atomic():  # a savepoint: a failed EXPLAIN must not abort the request's transaction
                plan = _explain(sql, params)
        else:
            plan = _explain(sql, params)
        root = plan[0]["Plan"]
        logger.warning("SLOW_PLAN ms=%d cost=%d %s plan=%s", took_ms, root.get("Total Cost", 0), where,
                       summarize(root))
    except Exception as e:  # noqa: BLE001 — a plan is a nicety; the request must never notice
        logger.warning("SLOW_PLAN %s unavailable: %s", where, type(e).__name__)
    finally:
        _local.on = False


def _explain(sql: str, params):
    with connection.cursor() as cur:
        cur.execute("EXPLAIN (FORMAT JSON) " + sql, params)
        raw = cur.fetchone()[0]
    return json.loads(raw) if isinstance(raw, str) else raw

"""What the database itself says about canopy-web's tables, logged hourly.

canopy-web's database shares the labs RDS, which has no Performance Insights, and
a shell on prod is not how anyone should be finding a missing index. So this job
reads Postgres's own statistics views and logs what they say, at INFO (a measurement, not a fault), one line
per finding, for CloudWatch (`DB_TABLE`, `DB_INDEX_UNUSED`, `DB_STMT`):

* `DB_TABLE` — the largest tables, and the ones read most by sequential scan
  (`seq_tup_read`: rows a scan walked; a large number on a big table is a query
  that has no index to use), with sizes, live/dead rows and index scans.
* `DB_INDEX_UNUSED` — indexes never used since the stats were reset, above a size
  floor: writes pay for them and nothing reads them.
* `DB_STMT` — the heaviest statements by total time, from pg_stat_statements,
  when this database has the extension (Postgres's normalised text: every literal
  is already a `$n`, so the line carries the shape and never a value).

Names and counts only — never a row. Postgres only; a no-op elsewhere (tests run
on SQLite). Registered with apps/common/ticks.py, so it runs about once an hour
fleet-wide and once soon after a deploy.
"""
from __future__ import annotations

import logging
import re

from django.db import connection

logger = logging.getLogger("canopy.db_stats")

EVERY_S = 60 * 60
TABLES_BY_SIZE = 20
TABLES_BY_SEQ = 15
UNUSED_INDEX_MIN_BYTES = 1024 * 1024
STATEMENTS = 20
STATEMENT_CHARS = 400

_WS = re.compile(r"\s+")

_TABLES_SQL = """
SELECT relname,
       pg_total_relation_size(relid), pg_relation_size(relid), pg_indexes_size(relid),
       n_live_tup, n_dead_tup, seq_scan, seq_tup_read, COALESCE(idx_scan, 0),
       n_tup_ins + n_tup_upd + n_tup_del,
       GREATEST(last_autovacuum, last_vacuum)
FROM pg_stat_user_tables
"""

_UNUSED_SQL = """
SELECT s.relname, s.indexrelname, pg_relation_size(s.indexrelid)
FROM pg_stat_user_indexes s
JOIN pg_index i ON i.indexrelid = s.indexrelid
WHERE s.idx_scan = 0 AND NOT i.indisunique AND NOT i.indisprimary
  AND pg_relation_size(s.indexrelid) >= %s
ORDER BY pg_relation_size(s.indexrelid) DESC
LIMIT 25
"""

_STMT_SQL = """
SELECT calls, total_exec_time, mean_exec_time, rows, shared_blks_read, query
FROM pg_stat_statements
WHERE dbid = (SELECT oid FROM pg_database WHERE datname = current_database())
ORDER BY total_exec_time DESC
LIMIT %s
"""


def _tables(cur) -> None:
    cur.execute(_TABLES_SQL)
    rows = cur.fetchall()
    by_size = sorted(rows, key=lambda r: r[1], reverse=True)[:TABLES_BY_SIZE]
    by_seq = sorted(rows, key=lambda r: r[7] or 0, reverse=True)[:TABLES_BY_SEQ]
    seen = set()
    for r in by_size + by_seq:
        if r[0] in seen:
            continue
        seen.add(r[0])
        logger.info(
            "DB_TABLE %s bytes=%d heap=%d idx=%d live=%d dead=%d seq_scan=%d seq_tup_read=%d "
            "idx_scan=%d writes=%d vacuumed=%s",
            r[0], r[1], r[2], r[3], r[4], r[5], r[6] or 0, r[7] or 0, r[8], r[9] or 0,
            r[10].isoformat() if r[10] else "-",
        )


def _unused(cur) -> None:
    cur.execute(_UNUSED_SQL, [UNUSED_INDEX_MIN_BYTES])
    for table, index, size in cur.fetchall():
        logger.info("DB_INDEX_UNUSED %s %s bytes=%d", table, index, size)


def _statements(cur) -> None:
    """pg_stat_statements, when this database can read it. Its absence is a
    finding in itself (one line), not an error."""
    cur.execute("SELECT 1 FROM pg_extension WHERE extname = 'pg_stat_statements'")
    if cur.fetchone() is None:
        logger.info("DB_STMT unavailable: pg_stat_statements is not installed in this database")
        return
    cur.execute(_STMT_SQL, [STATEMENTS])
    for calls, total, mean, rows, blks, query in cur.fetchall():
        logger.info(
            "DB_STMT calls=%d total_ms=%d mean_ms=%.1f rows=%d blks_read=%d sql=%s",
            calls, total, mean, rows, blks, _WS.sub(" ", query or "")[:STATEMENT_CHARS],
        )


def log_stats() -> None:
    if connection.vendor != "postgresql":
        return
    with connection.cursor() as cur:
        cur.execute("SELECT stats_reset FROM pg_stat_database WHERE datname = current_database()")
        row = cur.fetchone()
        logger.info("DB_STATS since=%s", row[0].isoformat() if row and row[0] else "-")
        for part in (_tables, _unused, _statements):
            try:
                part(cur)
            except Exception as e:  # noqa: BLE001 — one view we cannot read must not hide the others
                logger.info("DB_STATS %s failed: %s", part.__name__.strip("_"), type(e).__name__)

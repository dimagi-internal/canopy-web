"""Emdash sqlite adapter — READ-ONLY.

The CDP executor drives emdash's real UI (create/reuse sessions); it never writes
to emdash's DB. But the DOM cannot answer "does this task still exist?" — emdash
virtualizes the sidebar, so a scrolled-out task is absent from the page — so the
reuse decision asks sqlite instead (`task_state`), and the phone's session list is
read the same way (`list_open_sessions`).

`task_state` is deliberately **fail-soft**: any sqlite error degrades to "unknown"
rather than raising, because a read failure must never be mistaken for "session gone"
(that false negative duplicated a live session — see its docstring). `list_open_sessions`
is fail-soft only for a MISSING db ("no emdash here"); a real read failure raises
`EmdashReadError` instead, because the caller (the phone's session report) must not
mistake "could not read" for "zero open sessions" — reporting an empty list clears
every RunnerBinding server-side. The risk both reads share is a *silent* schema drift —
emdash renaming a column these queries name — which is why `check_read_schema`
(surfaced as `canopy_runner verify-emdash`) exists: run it after an emdash update to
confirm the columns these two functions depend on still exist. Keep
`REQUIRED_SCHEMA`/`OPTIONAL_SCHEMA` in lockstep with the SQL below — between them they
ARE the list of columns the SQL names, and `READ_SCHEMA` is just their union.

**A row is live only if it is neither archived NOR soft-deleted** — but the three
tables emdash 1.2 gave `deleted_at` do not use it alike, and the difference decides
which of these filters is load-bearing (read out of the shipped bundle):

  * `projects` ARE soft-deleted: `update(projects).set({deletedAt: ...})`, which emdash
    itself calls "tombstoned". This filter is the one that matters. `list_projects`
    feeds `capabilities.projects`, which is what makes a repo's turns claimable — so
    without it a project someone removed keeps being advertised as drivable and the
    runner claims turns for a repo it can no longer open.
  * `tasks` are still HARD deleted: both paths run
    `tx.delete(tasks).where(eq(tasks.id, task.id))`. emdash FILTERS on
    `tasks.deleted_at` (`and(isNull(archivedAt), isNull(deletedAt))`) but nothing
    writes it, so our matching filter is alignment with emdash's own query rather than
    a live fix — correct to keep, and currently inert.

The consequence worth remembering: 1.2 does NOT give canopy the closing signal it
lacks. Absence from the wholesale open-task report is still the only signal emdash
gives that a session is over.
"""
from __future__ import annotations

import logging
import os
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

logger = logging.getLogger(__name__)

# The columns the reads below depend on, split by WHEN emdash grew them.
#
# The split exists because the fleet's boxes update independently: two macOS accounts,
# each with its own auto-updating emdash, can be at different versions. A read that names a 1.2 column unconditionally does not degrade on an
# older box — `list_open_sessions` RAISES, and its caller must then skip the session
# report entirely (reporting an empty list would clear every RunnerBinding). So the
# SQL is built from what the connected DB actually has; see `_cols`.
#
# REQUIRED: present in every emdash we support. Missing one IS a drift.
REQUIRED_SCHEMA: dict[str, list[str]] = {
    "tasks": ["name", "archived_at", "created_at", "status", "last_interacted_at",
              "type", "project_id"],
    "projects": ["id", "name"],
    # Emdash's OWN liveness flag, per conversation — the one signal a transcript
    # cannot give (a session inside a long tool call is silent, not finished).
    "conversations": ["task_id", "agent_status"],
}

# VERSION-GATED: introduced by emdash 1.2. Absence means "older emdash", NOT drift —
# reporting it as drift is a false red on a healthy box, and a check that cries wolf
# is muted before the day it is right.
#
#   * `deleted_at` — 1.2 soft-deletes PROJECTS (emdash calls them "tombstoned") and
#     filters live tasks as and(isNull(archivedAt), isNull(deletedAt)). The projects
#     one is load-bearing: without it a removed repo keeps being advertised in
#     `capabilities.projects` and the runner claims turns it cannot possibly run.
#   * `last_session_activity_at` — 1.2's migration train copied
#     `conversations.last_interacted_at` into it (0036) and dropped the legacy name
#     (0037), so the successor is emdash's own choice rather than our guess.
OPTIONAL_SCHEMA: dict[str, list[str]] = {
    "tasks": ["deleted_at"],
    "projects": ["deleted_at"],
    "conversations": ["last_session_activity_at", "updated_at"],
}

# Kept as the union so existing callers/tests that ask "every column we touch" still
# get one answer. `check_read_schema` is what distinguishes the two halves.
READ_SCHEMA: dict[str, list[str]] = {
    t: REQUIRED_SCHEMA.get(t, []) + OPTIONAL_SCHEMA.get(t, [])
    for t in {**REQUIRED_SCHEMA, **OPTIONAL_SCHEMA}
}



def _present(db_path: str) -> bool:
    """Whether emdash's DB is on this box. A box with no emdash (a `claude-cli`
    runner, a Windows one) has `emdash_db` empty, and Path("") is "." — which
    exists, so `.exists()` alone would read the current directory as the DB."""
    return bool(db_path) and Path(db_path).is_file()

def _cols(conn: sqlite3.Connection, table: str) -> set[str]:
    """The column names `table` actually has, or an empty set if it has none.

    Every version-gated predicate below asks this rather than assuming, because the
    cost of assuming is not a degraded read — it is a raised one, and a raised one
    costs the whole session report.
    """
    try:
        # PRAGMA cannot be parameter-bound; the table name is our own constant.
        return {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
    except sqlite3.Error:
        return set()


def _not_deleted(conn: sqlite3.Connection, table: str, alias: str) -> str:
    """`AND <alias>.deleted_at IS NULL`, or "" on an emdash that has no such column.

    Empty is the correct degradation: an emdash without the column cannot have
    soft-deleted anything, so there is nothing the predicate would have excluded.
    """
    return f" AND {alias}.deleted_at IS NULL" if "deleted_at" in _cols(conn, table) else ""


# Conversation ordering, newest last, most-preferred first. 1.2 renamed the first to
# the second; `updated_at` is the NOT NULL backstop, needed because
# `last_session_activity_at` is nullable and sparsely written (10 of 26 rows on the
# fleet laptop) — ordering by a mostly-NULL column is not an ordering.
_CONV_ORDER_CANDIDATES = ("last_session_activity_at", "last_interacted_at", "updated_at")


def _conv_order(conn: sqlite3.Connection, alias: str = "") -> str:
    """The ORDER BY expression for `conversations`, from what this emdash actually has.

    `alias` qualifies the columns for a join (`tasks` has an `updated_at` too)."""
    pre = f"{alias}." if alias else ""
    have = [f"{pre}{c}" for c in _CONV_ORDER_CANDIDATES if c in _cols(conn, "conversations")]
    if not have:
        return f"{pre}rowid"    # no timestamp at all: insertion order still beats nothing
    return f"COALESCE({', '.join(have)})" if len(have) > 1 else have[0]


# `conversations.agent_status` when emdash is actively driving the agent. The
# other value seen in practice is 'awaiting-input' (the agent stopped and is
# waiting on a human) — both are reported through verbatim; only this one is
# named here because it is the one with a meaning the server acts on.
WORKING = "working"


class SchemaCheckError(Exception):
    """The emdash DB itself couldn't be opened/read — distinct from a column drift,
    so 'the DB isn't there' isn't mistaken for 'the schema changed'."""


class EmdashReadError(Exception):
    """The emdash DB exists but could not be READ (locked, corrupt, or a column the
    SQL names has been renamed).

    Distinct from a missing file, which is a legitimate "no emdash here" and stays
    fail-soft. The distinction is load-bearing: the caller must never mistake a read
    failure for "zero open sessions", because reporting an empty list clears every
    RunnerBinding server-side (`replace_reported_sessions`). Swallowing the error is
    what let a schema drift blank the supervisor with nothing in the log."""


@contextmanager
def _db(db_path: str) -> Iterator[sqlite3.Connection]:
    """Open a connection and guarantee it is closed.

    ``sqlite3.Connection`` used as a context manager only commits/rolls back the
    transaction on `__exit__` — it does NOT close the connection. Every caller here
    must go through this helper so the underlying file handle is always released.
    """
    conn = sqlite3.connect(db_path, timeout=3.0)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
    finally:
        conn.close()


def check_read_schema(db_path: str) -> tuple[list[str], list[str]]:
    """Verify the columns the reads depend on. Returns ``(problems, older)``.

    ``problems`` are real drifts — a REQUIRED column or whole table that has gone.
    ``older`` are version-gated columns emdash 1.2 introduced and this DB lacks, which
    means "an emdash older than 1.2", NOT a drift.

    Keeping those apart is the whole point. Reporting a pre-1.2 box as drifted is a
    false red on a perfectly healthy install, and a check that reddens on healthy boxes
    gets muted — after which it is absent on the day it is right. The reads themselves
    already tolerate the older shape (see `_cols`), so "older" is genuinely informational.

    Raises ``SchemaCheckError`` if the DB itself can't be opened, so "can't find the
    DB" stays distinct from "the schema drifted".
    """
    if not _present(db_path):  # don't let sqlite3.connect() create an empty file
        raise SchemaCheckError(f"emdash DB not found at {db_path}")
    problems: list[str] = []
    older: list[str] = []
    try:
        with _db(db_path) as conn:
            for table in READ_SCHEMA:
                present = _cols(conn, table)
                if not present:
                    problems.append(f"table {table!r} missing (or has no columns)")
                    continue
                problems.extend(
                    f"{table}.{col} missing"
                    for col in REQUIRED_SCHEMA.get(table, [])
                    if col not in present
                )
                older.extend(
                    f"{table}.{col} absent (emdash 1.2+ only)"
                    for col in OPTIONAL_SCHEMA.get(table, [])
                    if col not in present
                )
    except sqlite3.Error as exc:
        raise SchemaCheckError(f"cannot read emdash DB {db_path}: {exc}") from exc
    return problems, older


def task_state(db_path: str, name: str) -> str:
    """READ-ONLY: is the emdash task `name` live, archived, or absent in THIS account's
    emdash? Returns "live" | "archived" | "absent" | "orphaned" | "unknown"
    ("orphaned": open in emdash, but its worktree folder no longer exists).

    This is the source of truth for the session-reuse decision, because the DOM is not:
    emdash VIRTUALIZES the sidebar, so a task scrolled out of view isn't in the page at
    all — indistinguishable, to a DOM query, from a task that never existed. That false
    negative made the runner spawn a duplicate session and orphan the live one's context
    (a task provably present and
    un-archived reported TASK_NOT_FOUND). sqlite always knows, in one query.

    "unknown" (missing/unreadable/drifted DB) is deliberately distinct from "absent": a
    read failure must never be mistaken for "gone", or we're back to duplicating live
    sessions. Callers degrade to the CDP verdict on "unknown" — see execute.execute_turn.

    Names aren't unique in emdash's schema, so the newest row wins: an old archived
    namesake must not report a live task as gone.
    """
    if not _present(db_path):          # don't let sqlite3.connect() create one
        return "unknown"
    try:
        with _db(db_path) as conn:
            row = conn.execute(
                "SELECT id, archived_at FROM tasks WHERE name=?"
                f"{_not_deleted(conn, 'tasks', 'tasks')} "
                "ORDER BY created_at DESC LIMIT 1",
                (name,),
            ).fetchone()
            if row is None:
                return "absent"
            if row["archived_at"]:
                return "archived"
            try:
                cwd = conn.execute(
                    "SELECT cv.cwd AS cwd FROM conversations cv WHERE cv.task_id=? "
                    "AND cv.cwd IS NOT NULL ORDER BY " + _conv_order(conn, "cv")
                    + " DESC LIMIT 1",
                    (row["id"],),
                ).fetchone()
            except sqlite3.Error:
                cwd = None  # no worktree answer: the task is still live, never "unknown"
    except sqlite3.Error:
        return "unknown"
    # "orphaned": emdash lists the task as open, but the worktree it runs in is gone
    # from disk (a disk cleanup removed the folder under a live session). Typing into
    # it delivers nothing: the composer looks idle and empty, every retype vanishes,
    # and the person is told their message "may or may not have arrived"
    # (investigation 66, 2026-12-16: two messages lost this way four hours after a
    # cleanup judged the folders idle by file age). Callers treat it as gone.
    if cwd is not None and cwd["cwd"] and not os.path.isdir(cwd["cwd"]):
        return "orphaned"
    return "live"


def _agent_statuses(conn: sqlite3.Connection) -> dict[str, str]:
    """READ-ONLY: {task_id: agent_status} — emdash's own answer to "is this session
    working right now", which nothing else on this box can give.

    Every other liveness signal here is an INFERENCE from writes: reading "running" from a
    transcript that grew in the last 120s misreads both directions of the same
    silence — a session inside a long tool call writes nothing for minutes and reads as finished (the reported symptom: "it says
    finished, but it's still working when I click in"), while one that just stopped
    keeps reading as running until the window expires. Emdash sets this flag when it
    starts and stops driving the agent, so it answers directly.

    FAIL-SOFT to `{}` on any read error, unlike its caller: this is an ENRICHMENT of
    the session report, not the report. An older emdash without the column must cost
    us the flag (the server then falls back to its recency heuristic), never the whole
    report — raising here would clear every RunnerBinding server-side.

    A task can own several conversations. `working` on ANY of them wins; otherwise the
    newest one answers (rows arrive oldest-first, so a later row overwrites).
    """
    try:
        rows = conn.execute(
            """
            SELECT task_id, COALESCE(agent_status, '') AS agent_status
            FROM conversations
            ORDER BY """ + _conv_order(conn)
        ).fetchall()
    except sqlite3.Error:
        return {}
    out: dict[str, str] = {}
    for r in rows:
        status = r["agent_status"]
        if not status or out.get(r["task_id"]) == WORKING:
            continue
        out[r["task_id"]] = status
    return out


def list_open_sessions(db_path: str, limit: int = 30) -> list[dict]:
    """READ-ONLY: the un-archived emdash tasks, newest-first, capped. Returns
    [{emdash_task, task_uid, project, status, agent_status, last_interacted_at}]. The task NAME
    is the handle open_and_send targets (`task_uid` is the task's emdash id, which tells a
    reused name apart); project is joined from `projects` for display + the continue
    turn's target.

    A MISSING db degrades to [] so the runner loop survives ("no emdash here"). A real
    READ failure raises EmdashReadError — the caller must be able to tell "I read zero
    open tasks" from "I could not read", because the two have opposite server-side
    consequences (nothing changes vs every binding is cleared).

    Only `type='task'` rows — the real sessions emdash shows in its project list.
    `type='automation-run'` rows are un-promoted automation triggers that emdash hides
    under "Automations", not sessions a human opened; including them leaked phantom rows
    into the supervisor (e.g. an 8-day-old `plain-keys-rescue`) that don't appear in the
    emdash UI. `status` is the TASK's status, always 'in_progress' in practice (emdash
    never updates it); `agent_status` is the per-conversation one that does move — see
    `_agent_statuses`, and note it is "" whenever this emdash could not answer."""
    if not _present(db_path):
        return []
    try:
        with _db(db_path) as conn:
            rows = conn.execute(
                """
                SELECT t.id AS task_id,
                       t.name AS emdash_task,
                       COALESCE(p.name, '') AS project,
                       COALESCE(t.status, '') AS status,
                       t.last_interacted_at AS last_interacted_at
                FROM tasks t
                LEFT JOIN projects p ON p.id = t.project_id
                WHERE t.archived_at IS NULL AND t.type = 'task'
                """ + _not_deleted(conn, "tasks", "t") + """
                ORDER BY t.last_interacted_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
            statuses = _agent_statuses(conn)
    except sqlite3.Error as exc:
        raise EmdashReadError(f"emdash open-session read failed: {exc}") from exc
    out = []
    for r in rows:
        s = dict(r)
        task_id = s.pop("task_id")
        s["agent_status"] = statuses.get(task_id, "")
        # The task's own IDENTITY, which the name is not. The server keys a binding on
        # the task NAME (+ project), and emdash names are reused over time: close a
        # "supply" task, open another "supply", and the second is a different
        # conversation under the same key. The id is what tells the two apart — it is
        # stable across `claude --resume`/`--continue`/`/clear` inside one task, and
        # new for every new task — so the server forks a new session record when it
        # changes (harness.services.replace_reported_sessions, board task T74).
        s["task_uid"] = str(task_id or "")
        out.append(s)
    return out


def task_projects(db_path: str, name: str) -> list[str] | None:
    """READ-ONLY: every project holding a LIVE (unarchived, undeleted) task named
    `name`, sorted — or None when emdash cannot answer (no DB, a read failure).

    emdash task names are unique per PROJECT, not per emdash: ada and eva can each
    have an "editing". Anything that drives a session by name has to know which
    one, and this is how a caller that was only handed the name finds out whether
    the name alone is enough (exactly one) or would be a guess (several). None is
    deliberately not [] — "I could not look" must never read as "there is none".
    """
    if not name or not _present(db_path):
        return None
    try:
        with _db(db_path) as conn:
            rows = conn.execute(
                """
                SELECT DISTINCT p.name AS project
                FROM tasks t
                JOIN projects p ON p.id = t.project_id
                WHERE t.name = ? AND t.archived_at IS NULL"""
                + _not_deleted(conn, "tasks", "t") + _not_deleted(conn, "projects", "p") + """
                ORDER BY p.name
                """,
                (name,),
            ).fetchall()
    except sqlite3.Error:
        return None
    return [r["project"] for r in rows if r["project"]]


def list_projects(db_path: str) -> list[str]:
    """READ-ONLY: the NAMES of every project emdash holds — the repos this box can
    actually drive.

    This is what `capabilities["projects"]` is built from. A list declared by hand
    at pairing drifts the only way that matters: silently, and toward "cannot
    run" (a turn at `canopy` would sit QUEUED forever because nobody had typed
    `canopy` into it, while the repo sits right here in this table). An agent's
    slug and a repo's name are the same thing to the runner — both name an emdash project (`execute.py`: `agent_slug or project`) — so this
    one read answers both halves of "what can this box drive".

    Sorted so the reported list is stable: it is compared against the stored one on
    every heartbeat, and sqlite's insertion order would otherwise look like a change
    on every restart.

    Empty names are dropped here rather than left for the server to strip: a session
    turn has project="", so a stray "" in capabilities would make this runner match
    EVERY session turn via `project__in`.

    Same contract as the reads above, and it matters more here than anywhere: a
    MISSING db returns [] ("no emdash on this box" is a true answer), but a real
    read failure RAISES, so the caller omits the field instead of asserting "I can
    drive nothing". Reporting [] on a drifted schema would blank the stored list and
    make every repo turn on this runner unclaimable — the same shape as the drift
    that once blanked the supervisor via `replace_reported_sessions`, one notch
    worse.
    """
    if not _present(db_path):
        return []
    try:
        with _db(db_path) as conn:
            rows = conn.execute(
                "SELECT name FROM projects WHERE 1=1"
                f"{_not_deleted(conn, 'projects', 'projects')} ORDER BY name"
            ).fetchall()
    except sqlite3.Error as exc:
        raise EmdashReadError(f"emdash project read failed: {exc}") from exc
    return [r["name"] for r in rows if r["name"]]


def list_checkouts(db_path: str) -> list[str]:
    """READ-ONLY: the projects of `list_projects` whose registered checkout is a folder on
    this box. A runtime that makes its own worktrees needs that folder; emdash can hold a
    project with no repository workspace, or one whose folder is gone or on another machine.
    Same contract as `list_projects`: a real read failure raises."""
    if not _present(db_path):
        return []
    try:
        with _db(db_path) as conn:
            rows = conn.execute(
                "SELECT p.name AS name, w.path AS path FROM projects p JOIN workspaces w "
                "ON w.id = p.repository_workspace_id WHERE 1=1"
                f"{_not_deleted(conn, 'projects', 'p')} ORDER BY p.name"
            ).fetchall()
    except sqlite3.Error as exc:
        raise EmdashReadError(f"emdash project read failed: {exc}") from exc
    return [r["name"] for r in rows if r["name"] and r["path"] and Path(r["path"]).is_dir()]


def project_path(db_path: str, name: str) -> str | None:
    """READ-ONLY: the checkout emdash registers for project `name`, or None when it holds
    no such project. Raises EmdashReadError on a real read failure, like `list_projects`:
    the caller decides from it whether to add the project, and a failed read must never
    read as "absent"."""
    if not name or not _present(db_path):
        return None
    try:
        with _db(db_path) as conn:
            row = conn.execute(
                "SELECT w.path AS path FROM projects p JOIN workspaces w "
                "ON w.id = p.repository_workspace_id WHERE p.name = ?"
                f"{_not_deleted(conn, 'projects', 'p')} LIMIT 1",
                (name,),
            ).fetchone()
    except sqlite3.Error as exc:
        raise EmdashReadError(f"emdash project read failed: {exc}") from exc
    return row["path"] if row is not None and row["path"] else None


def list_recently_archived_tasks(db_path: str, limit: int = 100) -> list[str]:
    """READ-ONLY: the NAMES of recently-archived emdash tasks, newest-archived first.

    The closing signal. `list_open_sessions` tells the server what IS open; absence
    from it is ambiguous (archived? runner dead? truncated? DB unreadable?), so the
    server cannot retire a session on absence alone. This read makes "you archived
    it" observable, leaving only the genuinely-vanished residue to a staleness rule.

    `type='task'` for the same reason as the open read: an archived automation-run was
    never a session. Same contract as the reads above — missing file returns [], a
    real read failure raises EmdashReadError (the caller omits the field rather than
    asserting "nothing was archived", which would un-archive every closed task).
    """
    if not _present(db_path):
        return []
    try:
        with _db(db_path) as conn:
            rows = conn.execute(
                """
                SELECT t.name AS emdash_task
                FROM tasks t
                WHERE t.archived_at IS NOT NULL AND t.type = 'task'
                """ + _not_deleted(conn, "tasks", "t") + """
                ORDER BY t.archived_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
        return [r["emdash_task"] for r in rows]
    except sqlite3.Error as exc:
        raise EmdashReadError(f"emdash archived-task read failed: {exc}") from exc


def session_transcript_ref(db_path: str, project: str, task: str) -> tuple[str, str] | None:
    """READ-ONLY: `(cwd, provider_session_id)` for an emdash (project, task), or None.

    The two halves of "where is this session's transcript", answered by emdash rather
    than reconstructed from a path convention emdash owns and has now changed twice.
    `cwd` is the real worktree; `provider_session_id` is Claude Code's OWN session id,
    which NAMES the .jsonl — so together they address the file exactly, with nothing
    left to guess (see `canopy_transcript.resolve_cli_transcript`, which already does
    this lookup for the cloud runner).

    Returns None — never raises, and never a partial answer — when emdash cannot
    answer: no DB, a pre-1.2 emdash without the columns, no such task, or a session
    Claude Code has not reported an id for yet (`provider_session_id` is NULL until it
    does). Every one of those is a legitimate "ask the convention instead", and the
    caller falls back. Raising here would turn "emdash is older than I expected" into
    a broken runner.

    A task can own several conversations; the newest that HAS an id wins, for the same
    reason `_agent_statuses` prefers the newest — an earlier conversation under a
    reused task name must not answer for the live one.
    """
    if not project or not task or not _present(db_path):
        return None
    try:
        with _db(db_path) as conn:
            row = conn.execute(
                """
                SELECT cv.cwd AS cwd, cv.provider_session_id AS sid
                FROM tasks t
                JOIN projects p ON p.id = t.project_id
                JOIN conversations cv ON cv.task_id = t.id
                WHERE t.name = ? AND p.name = ?""" + _not_deleted(conn, "tasks", "t") + """
                  AND cv.cwd IS NOT NULL AND cv.provider_session_id IS NOT NULL
                ORDER BY """ + _conv_order(conn, "cv") + """ DESC
                LIMIT 1
                """,
                (task, project),
            ).fetchone()
    except sqlite3.Error:
        return None            # older emdash, locked db, drifted column — all "ask the convention"
    if row is None or not row["cwd"] or not row["sid"]:
        return None
    return row["cwd"], row["sid"]


def task_worktree(db_path: str, project: str, task: str) -> str | None:
    """READ-ONLY: the worktree emdash runs (project, task) in, or None.

    `conversations.cwd` is written when emdash creates the conversation — before
    Claude Code reports a session id, which is why this does not go through
    `session_transcript_ref` (that one needs both halves). None when emdash cannot
    answer, never a guess: the caller writes settings INTO this directory, so a wrong
    answer would confine the wrong session.
    """
    if not project or not task or not _present(db_path):
        return None
    try:
        with _db(db_path) as conn:
            row = conn.execute(
                """
                SELECT cv.cwd AS cwd
                FROM tasks t
                JOIN projects p ON p.id = t.project_id
                JOIN conversations cv ON cv.task_id = t.id
                WHERE t.name = ? AND p.name = ?""" + _not_deleted(conn, "tasks", "t") + """
                  AND cv.cwd IS NOT NULL
                ORDER BY """ + _conv_order(conn, "cv") + """ DESC
                LIMIT 1
                """,
                (task, project),
            ).fetchone()
    except sqlite3.Error as exc:
        # Named, not just swallowed: this None costs a caller's session its native
        # permission layer, and "emdash did not name the worktree" hid a query that
        # RAISED on every 1.1.x box. `verify-emdash` checks it too.
        logger.warning("task_worktree(%s/%s) query failed: %s", project, task, exc)
        return None
    return row["cwd"] if row is not None and row["cwd"] else None

"""Read the workspace tree and each person's roles once per request, not once per question.

Who is in which workspace, and at what role, is asked from a dozen places in one request:
every leg of the session read rule, `Agent.is_admin` for each agent a box serves, each
vault's members. Each used to read the same rows again (`SLOW_REQUEST repeats=` showed
hundreds of identical membership and tree reads on one call). Inside `scope()` the first
answer is kept for the rest of the request.

It cannot go stale inside the request: ANY statement that writes `workspaces_workspace` or
`workspaces_workspacemembership` on this connection (a save, a delete, a queryset
`.update()`, raw SQL) drops everything kept and turns keeping off for the rest of the
request (the write might be rolled back). The hot paths are reads; a write pays what it
always did. Outside a scope
nothing is kept: a management command or a test asks the database every time, as before.

Opened per HTTP request by `RequestMemoMiddleware` and per MCP message by
`apps/common/thread_context.py`.
"""
from __future__ import annotations

import contextvars
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from django.db import connection

_state: contextvars.ContextVar[_State | None] = contextvars.ContextVar("workspaces_request_memo", default=None)

#: What a key depends on unless it says otherwise: the tree and each person's roles.
WORKSPACE_TABLES = frozenset({"workspaces_workspace", "workspaces_workspacemembership"})
_WRITES = ("INSERT", "UPDATE", "DELETE", "WITH")
_NAME = re.compile(r'"([a-z0-9_]+)"')
_CTE_WRITE = re.compile(r'\b(?:INSERT\s+INTO|UPDATE\s+"|DELETE\s+FROM)', re.IGNORECASE)


class _State:
    """What one scope keeps, and the watcher that keeps it honest. A thread whose
    connection does not carry `watch` (a worker thread the context was copied to) is
    never served from `kept`: a write there would go unseen."""

    def __init__(self) -> None:
        self.kept: dict = {}
        self.deps: dict = {}
        #: Every table a write in this scope named: keeping is off for each, for good.
        self.written: set = set()
        self.watch = _watcher(self)

    def forget(self, tables) -> None:
        for key in [k for k, deps in self.deps.items() if deps & tables]:
            self.kept.pop(key, None)
            self.deps.pop(key, None)


def _written_tables(sql: str) -> set:
    """Every name a writing statement quotes (its table, and any it joins or a CTE
    reads: more than it writes, never less). Nothing for a read."""
    head = (sql.lstrip().split(None, 1) or [""])[0].upper()
    if head not in _WRITES or (head == "WITH" and not _CTE_WRITE.search(sql)):
        return set()
    return set(_NAME.findall(sql))


def _watcher(state: _State):
    def watch(execute, sql, params, many, context):
        tables = _written_tables(sql)
        if tables:
            # Off for those tables for the rest of the scope, not just emptied: the write
            # may yet be rolled back, and an answer read after it would then name a row
            # that never was.
            state.written |= tables
            state.forget(tables)
        return execute(sql, params, many, context)

    return watch


MISSING = object()


def _live(tables) -> _State | None:
    state = _state.get()
    if state is None or state.watch not in connection.execute_wrappers or state.written & tables:
        return None
    return state


def memo(key, read: Callable[[], Any], *, tables: frozenset = WORKSPACE_TABLES) -> Any:
    """`read()` the first time `key` is asked in this scope, its answer after. `tables`
    are what `read` reads: a write to any of them in this scope drops the answer and
    turns keeping off for them. Outside a scope, or on a thread the scope does not
    watch, `read()` every time. Callers treat the answer as read-only."""
    state = _live(tables)
    if state is None:
        return read()
    if key not in state.kept:
        value = read()
        if state.written & tables:  # read() itself wrote one of them
            return value
        state.kept[key] = value
        state.deps[key] = tables
    return state.kept[key]


def lookup(key, *, tables: frozenset = WORKSPACE_TABLES) -> Any:
    """What this scope kept for `key`, or `MISSING`: for a caller that reads many keys
    in one query (`store` each)."""
    state = _live(tables)
    return MISSING if state is None else state.kept.get(key, MISSING)


def store(key, value, *, tables: frozenset = WORKSPACE_TABLES) -> None:
    state = _live(tables)
    if state is not None:
        state.kept[key] = value
        state.deps[key] = tables


def clear() -> None:
    state = _state.get()
    if state is not None:
        state.kept.clear()
        state.deps.clear()


@contextmanager
def scope() -> Iterator[None]:
    """Keep answers for the length of the block, on this thread's connection."""
    state = _State()
    token = _state.set(state)
    try:
        with connection.execute_wrapper(state.watch):
            yield
    finally:
        _state.reset(token)


def begin() -> tuple[_State, contextvars.Token]:
    """The scope's state, set in the CURRENT context: for an async caller (an MCP message)
    whose ORM work runs through `sync_to_async(thread_sensitive=True)`, which carries the
    context to its thread. Then `install(state)` on that thread; `uninstall(state)` and
    `end(token)` when done."""
    state = _State()
    return state, _state.set(state)


def end(token: contextvars.Token) -> None:
    _state.reset(token)


def install(state: _State) -> None:
    connection.execute_wrappers.append(state.watch)


def uninstall(state: _State) -> None:
    try:
        connection.execute_wrappers.remove(state.watch)
    except ValueError:
        pass


class RequestMemoMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        with scope():
            return self.get_response(request)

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
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import Any

from django.db import connection

_state: contextvars.ContextVar[_State | None] = contextvars.ContextVar("workspaces_request_memo", default=None)

_TABLES = ('"workspaces_workspace"', '"workspaces_workspacemembership"')
_WRITES = ("INSERT", "UPDATE", "DELETE")


class _State:
    """What one scope keeps, and the watcher that keeps it honest. A thread whose
    connection does not carry `watch` (a worker thread the context was copied to) is
    never served from `kept`: a write there would go unseen."""

    def __init__(self) -> None:
        self.kept: dict = {}
        self.off = False
        self.watch = _watcher(self)


def _writes_membership(sql: str) -> bool:
    head = sql.lstrip()[:6].upper()
    return head in _WRITES and any(t in sql for t in _TABLES)


def _watcher(state: _State):
    def watch(execute, sql, params, many, context):
        if _writes_membership(sql):
            # Off for the rest of the scope, not just emptied: the write may yet be rolled
            # back, and an answer read after it would then name a row that never was.
            state.off = True
            state.kept.clear()
        return execute(sql, params, many, context)

    return watch


MISSING = object()


def _live() -> _State | None:
    state = _state.get()
    if state is None or state.off or state.watch not in connection.execute_wrappers:
        return None
    return state


def memo(key, read: Callable[[], Any]) -> Any:
    """`read()` the first time `key` is asked in this scope, its answer after. Outside a
    scope, or on a thread the scope does not watch, `read()` every time. Callers treat
    the answer as read-only."""
    state = _live()
    if state is None:
        return read()
    if key not in state.kept:
        state.kept[key] = read()
    return state.kept[key]


def lookup(key) -> Any:
    """What this scope kept for `key`, or `MISSING`: for a caller that reads many keys
    in one query (`store` each)."""
    state = _live()
    return MISSING if state is None else state.kept.get(key, MISSING)


def store(key, value) -> None:
    state = _live()
    if state is not None:
        state.kept[key] = value


def clear() -> None:
    state = _state.get()
    if state is not None:
        state.kept.clear()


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

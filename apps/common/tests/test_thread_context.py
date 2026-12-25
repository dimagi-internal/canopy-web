"""One connection's slow sync call no longer stalls every other connection.

Without a ThreadSensitiveContext, every `thread_sensitive=True` call in a Channels consumer or an
MCP handler ran on ONE process-wide thread: two sockets each making a 0.4 s call took 0.8 s.
"""
from __future__ import annotations

import asyncio
import threading

import pytest
from asgiref.sync import sync_to_async

from apps.common import thread_context


class _Overlap:
    """How many slow calls were ever inside at once."""

    def __init__(self):
        self.lock, self.inside, self.most = threading.Lock(), 0, 0
        self.pair = threading.Event()
        self.patience = 10.0

    def __enter__(self):
        with self.lock:
            self.inside += 1
            self.most = max(self.most, self.inside)
            if self.inside == 2:
                self.pair.set()

    def __exit__(self, *exc):
        with self.lock:
            self.inside -= 1


_calls = _Overlap()


@pytest.fixture(autouse=True)
def _fresh_overlap():
    _calls.__init__()


def _slow(seen):
    seen.append(threading.get_ident())
    with _calls:
        _calls.pair.wait(_calls.patience)      # until another call is inside too, if one can be


async def _app(scope, receive, send):
    await sync_to_async(_slow, thread_sensitive=True)(scope["seen"])
    await sync_to_async(_slow, thread_sensitive=True)(scope["seen2"])


async def _two_connections(wrapped):
    a = {"type": "websocket", "seen": [], "seen2": []}
    b = {"type": "websocket", "seen": [], "seen2": []}
    await asyncio.gather(wrapped(a, None, None), wrapped(b, None, None))
    return a, b


@pytest.fixture
def no_db_close(monkeypatch):
    calls = []

    async def fake_close():
        calls.append(threading.get_ident())
    monkeypatch.setattr(thread_context, "close_thread_connections", fake_close)
    return calls


def test_two_sockets_run_side_by_side(monkeypatch, no_db_close):
    monkeypatch.setenv("CANOPY_PER_CONNECTION_THREADS", "1")
    a, b = asyncio.run(_two_connections(thread_context.PerConnectionThread(_app)))
    assert _calls.most == 2
    assert a["seen"][0] != b["seen"][0]                     # different threads
    assert a["seen"][0] == a["seen2"][0]                    # one thread for a socket's whole life


def test_switch_restores_the_shared_thread(monkeypatch, no_db_close):
    monkeypatch.setenv("CANOPY_PER_CONNECTION_THREADS", "0")
    _calls.patience = 0.1
    a, b = asyncio.run(_two_connections(thread_context.PerConnectionThread(_app)))
    assert _calls.most == 1                                 # 4 calls in series
    assert a["seen"][0] == b["seen"][0]


def test_connections_are_closed_on_the_way_out(monkeypatch, no_db_close):
    monkeypatch.setenv("CANOPY_PER_CONNECTION_THREADS", "1")
    asyncio.run(_two_connections(thread_context.PerConnectionThread(_app)))
    assert len(no_db_close) == 2


def test_lifespan_scopes_pass_straight_through():
    seen = []

    async def app(scope, receive, send):
        seen.append(scope["type"])
    asyncio.run(thread_context.PerConnectionThread(app)({"type": "lifespan"}, None, None))
    assert seen == ["lifespan"]


def test_mcp_messages_each_get_a_thread(monkeypatch, no_db_close):
    monkeypatch.setenv("CANOPY_PER_CONNECTION_THREADS", "1")
    mw = thread_context.mcp_middleware()

    async def call_next(ctx):
        await sync_to_async(_slow, thread_sensitive=True)(ctx)
        return "ok"

    async def go():
        a, b = [], []
        res = await asyncio.gather(mw.on_message(a, call_next), mw.on_message(b, call_next))
        return res, a, b

    res, a, b = asyncio.run(go())
    assert res == ["ok", "ok"] and _calls.most == 2 and a[0] != b[0]


def test_close_thread_connections_closes_idle_connections_and_not_a_callers_transaction(monkeypatch):
    """An idle connection is closed; one inside an atomic block belongs to a caller further out
    on the same thread (a test calling a tool through async_to_sync) and is left open."""
    closed = []

    class Conn:
        def __init__(self, name, in_atomic_block):
            self.name, self.in_atomic_block = name, in_atomic_block

        def close(self):
            closed.append((self.name, threading.get_ident()))

    conns = [Conn("idle", False), Conn("in-a-transaction", True)]
    monkeypatch.setattr(thread_context.connections, "all", lambda initialized_only=False: conns)
    asyncio.run(thread_context.close_thread_connections())
    assert [name for name, _ in closed] == ["idle"]

"""A broadcast that reaches a socket after it closed is dropped, and the consumer still
gets its disconnect. Run against the real ASGI server: what it raises for a late send is
the contract `apps/realtime/late_frames.py` relies on."""
from __future__ import annotations

import asyncio
import logging

import pytest
import uvicorn
import websockets
from channels.generic.websocket import AsyncJsonWebsocketConsumer
from uvicorn.protocols.utils import ClientDisconnected

from apps.realtime.late_frames import DeafAfterClose, DropLateFrames

# Channels looks over the open database connections before every handler.
pytestmark = pytest.mark.django_db(transaction=True)


def _run(app, talk, caplog, servers=None):
    """Serve `app` on the real server for one client, until the server closes it."""
    server = uvicorn.Server(uvicorn.Config(
        app, host="127.0.0.1", port=0, lifespan="off", ws="websockets-sansio", log_config=None))
    if servers is not None:
        servers.append(server)

    async def go():
        running = asyncio.create_task(server.serve())
        while not server.started:
            await asyncio.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        async with websockets.connect(f"ws://127.0.0.1:{port}/") as ws:
            await talk(ws)
            with pytest.raises(websockets.ConnectionClosed):
                await asyncio.wait_for(ws.recv(), 5)
        server.should_exit = True
        await asyncio.wait_for(running, 10)

    with caplog.at_level(logging.INFO):
        asyncio.run(go())


def _serve(wrap, *, server_closes, caplog):
    """One connection whose socket closes before a last frame is sent. Returns whether
    the consumer reached disconnect()."""
    left = []

    class Consumer(AsyncJsonWebsocketConsumer):
        async def connect(self):
            await self.accept()

        async def receive_json(self, content, **kwargs):
            if server_closes:
                protocol = next(iter(servers[0].server_state.connections))
                protocol.keepalive_timeout()
            else:
                await self.close(code=4003)
            await self.send_json({"event": "presence.left"})
            await self.close(code=4003)

        async def disconnect(self, code):
            left.append(code)

    async def one(ws):
        await ws.send("{}")

    servers = []
    _run(wrap(Consumer.as_asgi()), one, caplog, servers)
    return bool(left)


def test_a_consumer_that_closed_its_socket_handles_only_the_disconnect(caplog):
    """Frames sent before the cut, and group messages already queued, are not acted on."""
    handled, left = [], []

    class Consumer(DeafAfterClose, AsyncJsonWebsocketConsumer):
        async def receive_json(self, content, **kwargs):
            handled.append(content["n"])
            await self.channel_layer.send(self.channel_name, {"type": "group.frame"})
            await asyncio.sleep(0.2)  # the rest of the burst, and the group message, are waiting
            await self.close(code=4003)

        async def group_frame(self, message):
            handled.append("group")

        async def disconnect(self, code):
            left.append(code)

    async def burst(ws):
        for n in range(12):
            await ws.send(f'{{"n": {n}}}')

    _run(DropLateFrames(Consumer.as_asgi()), burst, caplog)
    assert handled == [0]
    assert left == [4003]
    assert not _errors(caplog)


@pytest.mark.parametrize("close_first", [True, False])
def test_a_frame_for_a_connection_that_is_gone_still_lets_the_consumer_disconnect(close_first, caplog):
    async def app(scope, receive, send):
        await send({"type": "websocket.accept"})
        if close_first:
            await send({"type": "websocket.close"})
        await send({"type": "websocket.send", "text": "x"})
        done.append(True)

    async def send(message):
        if message["type"] != "websocket.accept":
            raise ClientDisconnected

    done = []
    asyncio.run(DropLateFrames(app)({"type": "websocket"}, None, send))
    assert done


@pytest.mark.parametrize("error", [ClientDisconnected, RuntimeError])
def test_nothing_more_is_done_for_a_client_that_could_not_be_answered(error):
    handled, left = [], []

    class Consumer(DeafAfterClose, AsyncJsonWebsocketConsumer):
        async def receive_json(self, content, **kwargs):
            handled.append(content["n"])
            await self.send_json({"turn": content["n"]})

        async def disconnect(self, code):
            left.append(code)

    async def copies_the_scope(scope, receive, send):  # as URLRouter does
        await Consumer.as_asgi()({**scope}, receive, send)

    async def go():
        queued = asyncio.Queue()
        for message in ({"type": "websocket.connect"},
                        *({"type": "websocket.receive", "text": f'{{"n": {n}}}'} for n in range(3)),
                        {"type": "websocket.disconnect", "code": 1006}):
            queued.put_nowait(message)

        async def send(message):
            if message["type"] != "websocket.accept":
                raise error

        await DropLateFrames(copies_the_scope)({"type": "websocket"}, queued.get, send)

    asyncio.run(go())
    assert handled == [0]
    assert left == [1006]


def test_every_routed_consumer_stops_acting_once_it_closed():
    from config.asgi import _websocket_urlpatterns

    routed = [p.callback.consumer_class for p in _websocket_urlpatterns]
    assert routed
    assert [c.__name__ for c in routed if not issubclass(c, DeafAfterClose)] == []


def _errors(caplog):
    return [r for r in caplog.records if r.levelno >= logging.ERROR]


@pytest.mark.parametrize("server_closes", [False, True])
def test_a_frame_after_the_close_is_dropped_and_the_consumer_disconnects(server_closes, caplog):
    assert _serve(DropLateFrames, server_closes=server_closes, caplog=caplog)
    assert not _errors(caplog)


@pytest.mark.parametrize("server_closes", [False, True])
def test_without_it_the_server_raises_and_the_disconnect_is_lost(server_closes, caplog):
    assert not _serve(lambda app: app, server_closes=server_closes, caplog=caplog)
    assert _errors(caplog)


@pytest.mark.parametrize("accept_first,message", [
    (False, {"type": "websocket.send", "text": "x"}),
    (True, {"type": "websocket.nonsense"}),
])
def test_other_misuse_still_raises(accept_first, message):
    async def app(scope, receive, send):
        if accept_first:
            await send({"type": "websocket.accept"})
        await send(message)

    async def send(msg):
        if msg["type"] != "websocket.accept":
            raise RuntimeError("misuse")

    with pytest.raises(RuntimeError, match="misuse"):
        asyncio.run(DropLateFrames(app)({"type": "websocket"}, None, send))


def test_the_served_app_has_it():
    from config.asgi import _django_with_ws

    assert isinstance(_django_with_ws.application_mapping["websocket"], DropLateFrames)

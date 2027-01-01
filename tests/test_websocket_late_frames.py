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

from apps.realtime.late_frames import DropLateFrames

# Channels looks over the open database connections before every handler.
pytestmark = pytest.mark.django_db(transaction=True)


def _serve(wrap, *, server_closes, caplog):
    """One connection whose socket closes before a last frame is sent. Returns whether
    the consumer reached disconnect()."""
    left = []

    class Consumer(AsyncJsonWebsocketConsumer):
        async def connect(self):
            await self.accept()

        async def receive_json(self, content, **kwargs):
            if server_closes:
                protocol = next(iter(server.server_state.connections))
                protocol.keepalive_timeout()
            else:
                await self.close(code=4003)
            await self.send_json({"event": "presence.left"})
            await self.close(code=4003)

        async def disconnect(self, code):
            left.append(code)

    server = uvicorn.Server(uvicorn.Config(
        wrap(Consumer.as_asgi()), host="127.0.0.1", port=0, lifespan="off",
        ws="websockets-sansio", log_config=None))

    async def go():
        running = asyncio.create_task(server.serve())
        while not server.started:
            await asyncio.sleep(0.01)
        port = server.servers[0].sockets[0].getsockname()[1]
        async with websockets.connect(f"ws://127.0.0.1:{port}/") as ws:
            await ws.send("{}")
            with pytest.raises(websockets.ConnectionClosed):
                await asyncio.wait_for(ws.recv(), 5)
        server.should_exit = True
        await asyncio.wait_for(running, 10)

    with caplog.at_level(logging.INFO):
        asyncio.run(go())
    return bool(left)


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

"""A frame for a socket that is already closed goes nowhere, and is not a fault.

A socket is closed before its consumer knows: the consumer closed it itself (access
taken away), or the ASGI server did (the browser stopped answering pings). Until the
consumer reaches the `websocket.disconnect` the server always queues, group messages
already waiting for it are still handled, and each one sends. The server answers
such a send with a RuntimeError, which would end the consumer there, before its
`disconnect()` has left the groups, the presence list and the stream count.

So the frame is dropped and the consumer goes on to its disconnect. Only after accept,
and only for the two messages that are valid then: for those the server raises
RuntimeError for nothing but a closed socket. Any other misuse still raises.
"""
from __future__ import annotations

import logging

log = logging.getLogger(__name__)

_VALID_WHILE_OPEN = ("websocket.send", "websocket.close")


class DropLateFrames:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "websocket":
            return await self.app(scope, receive, send)
        accepted = False

        async def send_unless_closed(message):
            nonlocal accepted
            try:
                await send(message)
            except RuntimeError:
                if not accepted or message["type"] not in _VALID_WHILE_OPEN:
                    raise
                log.info("websocket: dropped a %s for a socket already closed", message["type"])
                return
            if message["type"] == "websocket.accept":
                accepted = True

        return await self.app(scope, receive, send_unless_closed)

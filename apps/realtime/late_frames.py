"""A frame for a socket that is already closed goes nowhere, and is not a fault.

A socket is closed before its consumer knows: the consumer closed it itself (access
taken away), the ASGI server did (the browser stopped answering pings), or the
connection is gone. Until the consumer reaches the `websocket.disconnect` the server
always queues, group messages already waiting for it are still handled, and each one
sends. The server answers such a send with an exception, which would end the consumer
there, before its `disconnect()` has left the groups, the presence list and the stream
count.

`DropLateFrames` drops the frame, so the consumer goes on to its disconnect. Only after
accept, and only for the two messages that are valid then: for those the server raises
RuntimeError for nothing but a closed socket. Any other misuse still raises.

A consumer that goes on must not go on ACTING for someone it has cut off: frames they
sent before the close are still queued, and so are group messages that would make it act
on what it holds. Nor may it take work for a client that can no longer be answered: a
turn claimed by a runner that is gone waits out its lease. Every routed consumer is a
`DeafAfterClose`: once it has closed its socket, or a frame of its was dropped, only the
disconnect is handled.
"""
from __future__ import annotations

import logging

from uvicorn.protocols.utils import ClientDisconnected

log = logging.getLogger(__name__)

#: In the scope, a dict the middleware and the consumer share: the router copies the
#: scope, and a copy holds the same dict.
_STATE = "canopy.socket"

_VALID_WHILE_OPEN = ("websocket.send", "websocket.close")


class DeafAfterClose:
    """Consumer mixin, before the Channels base class."""

    closed_by_us = False

    async def close(self, code=None, reason=None):
        # Before the send: a close the server drops is still our decision.
        self.closed_by_us = True
        await super().close(code=code, reason=reason)

    async def dispatch(self, message):
        gone = self.closed_by_us or self.scope.get(_STATE, {}).get("gone")
        if gone and message["type"] != "websocket.disconnect":
            return
        await super().dispatch(message)


class DropLateFrames:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "websocket":
            return await self.app(scope, receive, send)
        accepted = False
        state = {"gone": False}

        async def send_unless_closed(message):
            nonlocal accepted
            try:
                await send(message)
            except (RuntimeError, ClientDisconnected):
                if not accepted or message["type"] not in _VALID_WHILE_OPEN:
                    raise
                state["gone"] = True
                log.info("websocket: dropped a %s for a socket already closed", message["type"])
                return
            if message["type"] == "websocket.accept":
                accepted = True

        return await self.app({**scope, _STATE: state}, receive, send_unless_closed)

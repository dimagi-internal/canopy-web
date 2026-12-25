"""Chat sockets and what canopy-web publishes to them."""
from __future__ import annotations

import asyncio
import json
import time
from importlib import import_module

from channels.testing import WebsocketCommunicator
from django.conf import settings
from django.contrib.auth import BACKEND_SESSION_KEY, HASH_SESSION_KEY, SESSION_KEY

from apps.canopy_sessions import invalidation
from apps.canopy_sessions.consumers import SessionConsumer
from apps.realtime import groups


def browser_session_key(user) -> str:
    """The session cookie's value for a browser signed in as `user`."""
    session = import_module(settings.SESSION_ENGINE).SessionStore()
    session[SESSION_KEY] = str(user.pk)
    session[HASH_SESSION_KEY] = user.get_session_auth_hash()
    session[BACKEND_SESSION_KEY] = "django.contrib.auth.backends.ModelBackend"
    session.save()
    return session.session_key


async def received_frames(comm, window: float = 1.0, interval: float = 0.02) -> list[dict]:
    """Collect whatever frames arrive within `window` by polling the
    communicator's output queue. NOT `receive_json_from(timeout=...)`: in this
    asgiref/channels combination its timeout cancels the communicator's own
    consumer task, so a call made to prove a frame does NOT arrive leaves the
    socket dead."""
    frames = []
    start = time.monotonic()
    while time.monotonic() - start < window:
        try:
            msg = comm.output_queue.get_nowait()
        except asyncio.QueueEmpty:
            await asyncio.sleep(interval)
            continue
        assert msg["type"] == "websocket.send"
        frames.append(json.loads(msg["text"]))
    return frames


async def messages_on_connect(session, user) -> list[dict]:
    """The messages the chat socket opens with for `user`."""
    comm = WebsocketCommunicator(SessionConsumer.as_asgi(), f"/ws/canopy-sessions/{session.id}/")
    comm.scope["url_route"] = {"kwargs": {"session_id": str(session.id)}}
    comm.scope["user"] = user
    connected, _ = await comm.connect()
    assert connected is True
    for _ in range(14):
        frame = await comm.receive_json_from(timeout=5)
        if frame.get("event") == "session.state":
            await comm.disconnect()
            return frame["data"]["messages"]
    await comm.disconnect()
    raise AssertionError("no session.state frame")


def group_messages(monkeypatch):
    """Fixture body: every `(group, message)` published, in order."""
    sent = []
    monkeypatch.setattr(groups, "publish", lambda group, msg: sent.append((group, msg)))
    return sent


def invalidations(monkeypatch):
    """Fixture body: everything `invalidation` published to a session group."""
    out = []
    # The dirty set lives on the CONNECTION and is not transactional: an earlier
    # test on this xdist worker that marked a resource inside a rolled-back
    # transaction leaves it there, and this test's first commit would flush it
    # (seen: a stale resource failing an unrelated test in the merge queue).
    invalidation._dirty_set().clear()
    monkeypatch.setattr(invalidation, "publish", lambda group, msg: out.append((group, msg)))
    return out

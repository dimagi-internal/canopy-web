"""An open chat asks again whether its sign-in still holds: one that was taken away sends nothing more and is closed."""
from __future__ import annotations

from datetime import timedelta

import pytest
from channels.db import database_sync_to_async
from channels.routing import URLRouter
from channels.testing import WebsocketCommunicator
from django.conf import settings
from django.contrib.auth import BACKEND_SESSION_KEY, HASH_SESSION_KEY, SESSION_KEY
from django.contrib.auth.models import User
from django.contrib.sessions.backends.db import SessionStore
from django.utils import timezone

from apps.agents.models import Agent
from apps.canopy_sessions import services as chat
from apps.canopy_sessions.models import Draft, Message
from apps.canopy_sessions.routing import websocket_urlpatterns
from apps.realtime.channels_auth import RealtimeAuthMiddleware
from apps.tokens import ws_ticket
from apps.tokens.models import AppCredential, AppCredentialAgent, DelegatedToken, PersonalToken
from apps.workspaces.models import Workspace, WorkspaceMembership

ARRIVES = 10
pytestmark = pytest.mark.django_db(transaction=True)


def _seed(way):
    """(the conversation, headers, query, {what happened: how}) for a person signed in this ``way``."""
    user = User.objects.create_user("jj", "jj@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="canopy", display_name="Canopy", created_by=user)
    WorkspaceMembership.objects.create(user=user, workspace=ws, role=WorkspaceMembership.OWNER)
    agent = Agent.objects.create(slug="echo", name="Echo", workspace=ws, owner=user)
    headers, query = [], ""
    ends = {"deactivated": lambda: User.objects.filter(pk=user.pk).update(is_active=False)}
    if way == "token":
        raw, token = PersonalToken.create_for_user(user=user, label="box")
        headers = [(b"authorization", f"Bearer {raw}".encode())]
        mine = PersonalToken.objects.filter(pk=token.pk)
        ends |= {"revoked": lambda: mine.update(revoked_at=timezone.now()),
                 "expired": lambda: mine.update(expires_at=timezone.now() - timedelta(minutes=1))}
    elif way == "browser":
        store = SessionStore()
        store[SESSION_KEY], store[HASH_SESSION_KEY] = str(user.pk), user.get_session_auth_hash()
        store[BACKEND_SESSION_KEY] = "django.contrib.auth.backends.ModelBackend"
        store.save()
        headers = [(b"cookie", f"{settings.SESSION_COOKIE_NAME}={store.session_key}".encode())]
        ends |= {"signed out": store.delete}
    else:
        app = AppCredential.create_credential(name="site", created_by=user, workspace=ws)
        AppCredentialAgent.objects.create(app=app, agent=agent)
        raw, token = DelegatedToken.issue(app=app, user=user, ttl_seconds=600)
        query = f"?ticket={ws_ticket.mint(raw)}"
        ends |= {"disconnected": lambda: AppCredential.objects.filter(pk=app.pk).update(revoked_at=timezone.now()),
                 "expired": lambda: DelegatedToken.objects.filter(pk=token.pk).update(
                     expires_at=timezone.now() - timedelta(minutes=1))}
    session = chat.create_session(workspace=ws, created_by=user, agent=agent)
    return session, headers, query, ends


async def _open(way):
    session, headers, query, ends = await database_sync_to_async(_seed)(way)
    comm = WebsocketCommunicator(RealtimeAuthMiddleware(URLRouter(websocket_urlpatterns)),
                                 f"/ws/canopy-sessions/{session.id}/{query}", headers=headers)
    connected, code = await comm.connect(timeout=ARRIVES)
    assert connected, code
    return session, comm, ends


async def _closed_with(comm):
    for _ in range(14):
        out = await comm.receive_output(timeout=ARRIVES)
        if out["type"] == "websocket.close":
            return out["code"]
    raise AssertionError("still open")


SEND = {"action": "chat.send", "data": {"text": "still here?", "client_id": "c1"}}
DRAFT = {"action": "draft.update", "data": {"version": 0, "body": "still typing"}}


@pytest.mark.parametrize("way, end", [("token", "revoked"), ("token", "expired"), ("token", "deactivated"),
                                      ("browser", "signed out"), ("browser", "deactivated"),
                                      ("site", "disconnected"), ("site", "deactivated")])
async def test_a_sign_in_that_was_taken_away_sends_nothing_more_and_is_closed(way, end):
    await _refused(way, end, SEND)


@pytest.mark.parametrize("frame", [DRAFT, {"action": "chat.stop", "data": {}}, {"action": "presence.heartbeat", "data": {}}],
                         ids=lambda f: f["action"])
async def test_nothing_else_the_chat_says_is_taken_either(frame):
    """The heartbeat too: with it a page nobody types in stops hearing the conversation."""
    await _refused("browser", "signed out", frame)


async def _refused(way, end, frame):
    session, comm, ends = await _open(way)
    await database_sync_to_async(ends[end])()
    await comm.send_json_to(frame)
    assert await _closed_with(comm) == 4001
    assert not await database_sync_to_async(Message.objects.filter(session=session).exists)()
    assert not await database_sync_to_async(Draft.objects.filter(session=session, body="still typing").exists)()


@pytest.mark.parametrize("way, end", [("token", ""), ("browser", ""), ("site", ""), ("site", "expired")])
async def test_a_sign_in_that_holds_goes_on(way, end):
    """A site's token lives minutes, less than a chat does. Its end takes nothing away from the person."""
    session, comm, ends = await _open(way)
    if end:
        await database_sync_to_async(ends[end])()
    await comm.send_json_to({"action": "presence.heartbeat", "data": {}})
    await comm.send_json_to(DRAFT)
    for _ in range(14):
        out = await comm.receive_output(timeout=ARRIVES)
        assert out["type"] != "websocket.close"
        if "draft" in out.get("text", "") and "still typing" in out["text"]:
            break
    assert await database_sync_to_async(Draft.objects.filter(session=session, body="still typing").exists)()
    await comm.disconnect()

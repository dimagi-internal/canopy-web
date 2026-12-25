"""SP2a Task 1 — the chat app + Session/Message models."""
from __future__ import annotations

import pytest
from django.apps import apps
from django.db import IntegrityError, transaction

from apps.agents.models import Agent
from apps.canopy_sessions.models import Message, Session
from tests.fixtures.small_worlds import canopy_and_jj as _ws_user

pytestmark = pytest.mark.django_db


def test_chat_app_installed():
    assert apps.is_installed("apps.canopy_sessions")


def test_session_and_message_roundtrip():
    ws, user = _ws_user()
    agent = Agent.objects.create(slug="echo", name="Echo", workspace=ws, owner=user)
    session = Session.objects.create(workspace=ws, agent=agent, created_by=user, title="Hello")
    msg = Message.objects.create(
        session=session, turn_index=0, role=Message.USER, plaintext="hi", content={"text": "hi"}
    )
    assert session.messages.count() == 1
    assert msg.role == "user"
    assert session.status == Session.ACTIVE


def test_session_can_be_agentless():
    ws, user = _ws_user()
    session = Session.objects.create(workspace=ws, created_by=user)
    assert session.agent_id is None


def test_message_index_unique_per_session():
    ws, user = _ws_user()
    session = Session.objects.create(workspace=ws, created_by=user)
    Message.objects.create(session=session, turn_index=0, role=Message.USER)
    with pytest.raises(IntegrityError):
        Message.objects.create(session=session, turn_index=0, role=Message.ASSISTANT)


def test_session_project_field_and_xor_constraint():
    ws, user = _ws_user()

    # project-only session is allowed
    s = Session.objects.create(workspace=ws, created_by=user, project="canopy-web")
    assert s.project == "canopy-web"
    assert s.agent_id is None

    # agentless + projectless still allowed (existing behavior)
    Session.objects.create(workspace=ws, created_by=user)

    # agent + project together is rejected by the DB constraint
    agent = Agent.objects.create(slug="echo", name="Echo", workspace=ws, owner=user)
    with pytest.raises(IntegrityError):
        with transaction.atomic():
            Session.objects.create(workspace=ws, created_by=user, agent=agent, project="canopy-web")


def test_session_origin_defaults_web():
    ws, user = _ws_user()
    s = Session.objects.create(workspace=ws, title="t")
    assert s.origin == Session.ORIGIN_WEB

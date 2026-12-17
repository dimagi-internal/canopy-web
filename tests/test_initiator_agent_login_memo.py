"""A turn list names each row's initiator; whether that person is an agent's own login is
read once per person per request, not once per turn (`initiator._agent_login_of`)."""
from __future__ import annotations

import pytest
from django.contrib.auth import get_user_model
from django.db import connection
from django.test.utils import CaptureQueriesContext

from apps.agents.models import Agent
from apps.harness import initiator
from apps.workspaces import request_memo
from apps.workspaces.models import Workspace

pytestmark = pytest.mark.django_db


def test_once_per_person_inside_a_request_and_a_new_agent_is_seen():
    person = get_user_model().objects.create_user(username="p", email="p@example.com")
    with request_memo.scope(), CaptureQueriesContext(connection) as ctx:
        for _ in range(5):
            assert initiator._agent_login_of(person) is None
    assert len(ctx.captured_queries) == 2  # by login, then by mailbox address: once
    ws = Workspace.objects.create(slug="w", display_name="W", created_by=person)
    with request_memo.scope():
        assert initiator._agent_login_of(person) is None
        Agent.objects.create(slug="pa", name="PA", workspace=ws, user=person)
        assert initiator._agent_login_of(person).slug == "pa"  # a write to agents drops it

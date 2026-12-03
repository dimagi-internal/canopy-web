"""A box that is leaving, the one its sessions go to, and the sessions on it: shared by the
leave suites (`test_runner_leave.py`, `test_runner_leave_time_limit.py`)."""
from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from apps.canopy_sessions.models import RunnerBinding, Session
from apps.harness.models import Runner, Turn
from apps.harness.testing import enrolled
from apps.workspaces.models import Workspace, WorkspaceMembership

CAPS = {"sessions": True}


def _runner(name, owner, ws, **kw):
    return enrolled(Runner.objects.create(
        name=name, workspace=ws, kind=Runner.CLOUD, status=Runner.ONLINE,
        last_heartbeat_at=timezone.now(), owner=owner, host=name, capabilities=dict(CAPS), **kw))


@pytest.fixture
def ctx():
    user = User.objects.create_user("jj", "jj@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="w1", display_name="W1", created_by=user)
    WorkspaceMembership.objects.create(user=user, workspace=ws, role=WorkspaceMembership.OWNER)
    old = _runner("cloud-old", user, ws)
    new = _runner("cloud-new", user, ws)
    c = Client()
    c.force_login(user)
    return SimpleNamespace(user=user, ws=ws, old=old, new=new, c=c)


def _session(ctx, key="task-1", runner=None, **kw):
    s = Session.objects.create(workspace=ctx.ws, title=key, created_by=ctx.user, **kw)
    RunnerBinding.objects.create(session=s, runner=runner or ctx.old, session_key=key,
                                 host="cloud-old", transcript_id="t-" + key, thread_key=str(s.id))
    return s


def _turn(session, status=Turn.QUEUED, **kw):
    kw.setdefault("enqueued_by", session.created_by)
    return Turn.objects.create(chat_session=session, workspace=session.workspace,
                               origin=Turn.ORIGIN_CANOPY_WEB_CHAT, prompt="hi",
                               idempotency_key=uuid.uuid4().hex, status=status, **kw)


def _bound_to(s):
    return RunnerBinding.objects.get(session=s).runner_id

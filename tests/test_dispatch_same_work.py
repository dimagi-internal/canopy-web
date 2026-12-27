"""Dispatching work an agent already has open says so (`harness.same_work`).

Two sessions given one pull request each did the whole of it, neither hearing of the
other. The dispatch answers with the open work on the same thing, and only with what
the sender may read.
"""
from __future__ import annotations

import datetime as dt

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from apps.agents.models import Agent, AgentGrant, AgentTask
from apps.canopy_sessions.models import Session, SessionParticipant
from apps.canopy_sessions.participants import ensure_participant
from apps.harness.models import Turn
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db
PR = "https://github.com/acme/shop/pull/41"


@built_once
def w():
    owner = User.objects.create_user("jj", "jj@dimagi.com", "pw")
    asker = User.objects.create_user("al", "al@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="dimagi", display_name="D", created_by=owner)
    WorkspaceMembership.objects.create(user=owner, workspace=ws, role=WorkspaceMembership.OWNER)
    WorkspaceMembership.objects.create(user=asker, workspace=ws, role=WorkspaceMembership.EDITOR)
    agent = Agent.objects.create(slug="hal", name="Hal", workspace=ws, owner=owner)
    AgentGrant.objects.create(agent=agent, kind=AgentGrant.PERSON, user=asker, role="read_write")
    other = Agent.objects.create(slug="eva", name="Eva", workspace=ws, owner=owner)
    return {"owner": owner, "asker": asker, "ws": ws, "hal": agent, "eva": other}


def _open(w, prompt, *, by="asker", agent="hal", status=Turn.RUNNING, **kw):
    return Turn.objects.create(agent=w[agent], origin=Turn.ORIGIN_API, idempotency_key=f"t{Turn.objects.count()}",
                               prompt=prompt, status=status, enqueued_by=w[by], initiator_user=w[by], **kw)


def _dispatch(w, prompt, *, by="asker"):
    c = Client()
    c.force_login(w[by])
    r = c.post("/api/harness/turns/", {"agent_slug": "hal", "origin": "manual", "prompt": prompt,
                                       "idempotency_key": f"d{Turn.objects.count()}"},
               content_type="application/json")
    assert r.status_code == 201, r.content
    return r.json()["also_open"]


def test_the_sender_is_shown_the_open_work_on_the_same_pull_request(w):
    session = Session.objects.create(workspace=w["ws"], agent=w["hal"], created_by=w["asker"])
    running = _open(w, f"Land {PR} please", canopy_session=session)
    _open(w, "Land https://github.com/acme/shop/pull/42")  # another one
    _open(w, f"Review {PR}", agent="eva")  # another agent's
    assert _dispatch(w, "shop#41 is failing its checks: fix it") == [{
        "turn_id": str(running.pk), "status": "running", "about": ["shop#41"],
        "created_at": running.created_at.isoformat().replace("+00:00", "Z"), "canopy_session_id": str(session.pk)}]


def test_a_board_task_is_a_subject_and_alike_words_are_not(w):
    task = AgentTask.objects.create(agent=w["hal"], title="Fix the login", workspace=w["ws"])
    _open(w, f"Do {task.key} in UTF-8")
    assert [o["about"] for o in _dispatch(w, f"Please finish {task.key}, UTF-8")] == [[task.key]]
    assert _dispatch(w, "Write UTF-8") == []
    assert _dispatch(w, "Fix the login page's button") == []


def test_only_what_the_sender_may_read_is_told(w):
    _open(w, f"Land {PR}", by="owner")
    assert _dispatch(w, f"Land {PR}") == []  # an editor does not read the owner's dispatch
    # Nor a private chat of the owner's with the agent, whoever runs the workspace.
    private = Session.objects.create(workspace=w["ws"], agent=w["hal"], created_by=w["asker"])
    ensure_participant(private, w["asker"], SessionParticipant.OWNER)
    chat = Turn.objects.create(chat_session=private, origin=Turn.ORIGIN_CANOPY_WEB_CHAT, idempotency_key="chat", status=Turn.RUNNING,
                               prompt=f"about {PR}", enqueued_by=w["asker"], initiator_user=w["asker"])
    told = {o["turn_id"] for o in _dispatch(w, f"Land {PR}", by="owner")}
    assert told and str(chat.pk) not in told
    assert str(chat.pk) in {o["turn_id"] for o in _dispatch(w, f"Land {PR}")}


def test_finished_work_counts_only_while_its_session_is_open_and_recent(w):
    session = Session.objects.create(workspace=w["ws"], agent=w["hal"], created_by=w["asker"])
    done = _open(w, f"Land {PR}", status=Turn.DONE, canopy_session=session)
    _open(w, f"Land {PR}", status=Turn.DONE)  # left no session to send to
    assert [o["turn_id"] for o in _dispatch(w, f"Land {PR}")] == [str(done.pk)]
    Turn.objects.exclude(pk=done.pk).delete()
    Session.objects.filter(pk=session.pk).update(status=Session.ARCHIVED)
    assert _dispatch(w, f"Land {PR}") == []
    Turn.objects.exclude(pk=done.pk).delete()
    Session.objects.filter(pk=session.pk).update(status=Session.ACTIVE)
    Turn.objects.filter(pk=done.pk).update(created_at=timezone.now() - dt.timedelta(hours=25))
    assert _dispatch(w, f"Land {PR}") == []

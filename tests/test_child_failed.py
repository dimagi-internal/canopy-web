"""A managed child whose turn failed or was lost tells its parent, once
(apps/canopy_sessions/child_failed.py)."""
from __future__ import annotations

import uuid

import pytest

from apps.canopy_sessions import child_failed
from apps.canopy_sessions.models import Session
from apps.harness.models import Turn
from apps.harness.turn_close import close_turn
from apps.workspaces.models import WorkspaceMembership
from tests.token_helpers import pat_client

from .fixtures.session_ownership import _create, _managed_child, w  # noqa: F401 — the fixture

pytestmark = pytest.mark.django_db
_WORLD = w


def _child_turn(child, **fields):
    return Turn.objects.create(**{"chat_session": child, "origin": Turn.ORIGIN_API, "prompt": "x",
                                  "status": Turn.RUNNING, "idempotency_key": uuid.uuid4().hex, **fields})


def _told(w):
    return Turn.objects.filter(chat_session=w["parent"], initiator_via=child_failed.VIA)


def _end(capture, turn, status):
    with capture(execute=True):
        assert close_turn(turn, status, "the box said: private words", from_states=[Turn.RUNNING])


@pytest.mark.parametrize("status", [Turn.FAILED, Turn.LOST])
def test_the_parent_is_told_once_per_child(w, django_capture_on_commit_callbacks, status):
    child = _managed_child(w)
    _end(django_capture_on_commit_callbacks, _child_turn(child), status)
    told = _told(w).get()
    assert str(child.pk) in told.prompt and f"ended {status}" in told.prompt
    assert "private words" not in told.prompt
    assert (told.initiator_kind, told.initiator_user, told.status) == ("system", w["jj"], Turn.QUEUED)
    _end(django_capture_on_commit_callbacks, _child_turn(child), status)
    assert _told(w).count() == 1
    other = Session.objects.create(
        workspace=w["ws"], agent=w["hal"], created_by=w["ada_login"], ownership="managed",
        parent_session=w["parent"], parent_turn=w["turn"])
    _end(django_capture_on_commit_callbacks, _child_turn(other), status)
    assert _told(w).count() == 2


def test_a_dispatched_turn_that_never_got_a_session_tells_too(w, django_capture_on_commit_callbacks):
    turn = _child_turn(None, agent=w["hal"], ownership="managed", parent_session=w["parent"],
                       parent_turn=w["turn"])
    _end(django_capture_on_commit_callbacks, turn, Turn.LOST)
    assert "never got a session" in _told(w).get().prompt


def test_nothing_is_said_when_it_ended_well_was_stopped_or_is_not_managed(w, django_capture_on_commit_callbacks):
    child = _managed_child(w)
    _end(django_capture_on_commit_callbacks, _child_turn(child), Turn.DONE)
    _end(django_capture_on_commit_callbacks, _child_turn(child), Turn.CANCELLED)
    handed = _create(pat_client(w["ada_login"]), w, ownership="handoff", handoff_reason="jj decides").json()
    _end(django_capture_on_commit_callbacks, _child_turn(Session.objects.get(pk=handed["id"])), Turn.FAILED)
    assert not _told(w).exists()


def test_a_closed_parent_and_a_person_who_left_are_left_alone(w, django_capture_on_commit_callbacks):
    child = _managed_child(w)
    Session.objects.filter(pk=w["parent"].pk).update(status=Session.ARCHIVED)
    _end(django_capture_on_commit_callbacks, _child_turn(child), Turn.FAILED)
    assert Session.objects.get(pk=w["parent"].pk).status == Session.ARCHIVED
    Session.objects.filter(pk=w["parent"].pk).update(status=Session.ACTIVE)
    WorkspaceMembership.objects.filter(user=w["jj"]).delete()
    _end(django_capture_on_commit_callbacks, _child_turn(child), Turn.FAILED)
    assert not _told(w).exists()

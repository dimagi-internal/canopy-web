"""A chat-session turn must be tenant-gated like agent/project turns: a
non-member of the session's workspace gets 404 from the turn read routes,
never the transcript. Regression for the turn_or_404 fall-through."""
from __future__ import annotations

import pytest

from apps.canopy_sessions.models import Session
from apps.harness.models import Turn
from tests.fixtures.accounts import canopy_of_owner, owner_signs_up, stranger_signs_up
from tests.fixtures.accounts import logged_in as _login

pytestmark = pytest.mark.django_db

owner = pytest.fixture(owner_signs_up)
workspace = pytest.fixture(canopy_of_owner)
stranger = pytest.fixture(stranger_signs_up)


@pytest.fixture()
def session_turn(workspace, owner):
    session = Session.objects.create(workspace=workspace, created_by=owner, title="t")
    return Turn.objects.create(chat_session=session, prompt="hi")


def test_member_reads_session_turn(owner, session_turn):
    c = _login(owner)
    assert c.get(f"/api/harness/turns/{session_turn.id}").status_code == 200
    assert c.get(f"/api/harness/turns/{session_turn.id}/events").status_code == 200


def test_stranger_gets_404_on_session_turn(stranger, session_turn):
    c = _login(stranger)
    assert c.get(f"/api/harness/turns/{session_turn.id}").status_code == 404
    assert c.get(f"/api/harness/turns/{session_turn.id}/events").status_code == 404

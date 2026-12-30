"""Reporting back and handing back by `turn_id`: a live turn with no session linked yet is told to
try again, and naming a turn opens nobody else's session."""
from __future__ import annotations

import pytest

from apps.canopy_sessions.models import Session
from apps.harness.models import Turn
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.token_helpers import pat_client

from .fixtures.session_ownership import (  # noqa: F401 — the fixture
    _dispatched_turn,
    _reports_in_parent,
    w,
)

pytestmark = pytest.mark.django_db
_WORLD = w
ROUTES = {"report-back": {"summary": "Built: https://x/pr/1"}, "handback": {"kind": "finished"}}
both_routes = pytest.mark.parametrize("route", sorted(ROUTES))


def _post(user, route, **body):
    return pat_client(user).post(f"/api/canopy-sessions/lineage/{route}", {**ROUTES[route], **body},
                                 content_type="application/json")


def _work(w, **turn):
    """Hal's live turn in a session its runner made, started from jj's chat and not managed.
    Nothing but the turn lets Hal's login at it."""
    child = Session.objects.create(workspace=w["ws"], agent=w["hal"], title="work", created_by=w["jj"],
                                   parent_session=w["parent"], parent_turn=w["turn"])
    return child, _dispatched_turn(child, w, **{"ownership": "", "initiator_user": w["jj"], **turn})


def _untouched(w, *sessions):
    assert not _reports_in_parent(w).exists()
    assert not Turn.objects.exclude(handback="").exists()
    for s in sessions:
        s.refresh_from_db()
        assert s.handback == "" and s.reported_back_at is None


def test_a_person_names_their_session_by_a_turn_linked_only_by_canopy_session(w):
    child, turn = _work(w)
    r = _post(w["jj"], "handback", turn_id=str(turn.pk))
    assert r.status_code == 200, r.content
    turn.refresh_from_db()
    assert turn.handback == "finished"


@both_routes
@pytest.mark.parametrize("who", ["ada_login", "mate"])
def test_another_agents_or_persons_turn_is_still_refused(w, route, who):
    child, turn = _work(w)
    r = _post(w[who], route, turn_id=str(turn.pk))
    assert r.status_code == 404, r.content
    _untouched(w, child)


@both_routes
@pytest.mark.parametrize("status", [Turn.QUEUED, Turn.DONE])
def test_only_while_the_turn_is_live(w, route, status):
    child, turn = _work(w, status=status)
    assert _post(w["hal"].user, route, turn_id=str(turn.pk)).status_code == 404
    _untouched(w, child)


@both_routes
def test_a_link_to_another_agents_session_opens_nothing(w, route):
    child, turn = _work(w)
    Session.objects.filter(pk=child.pk).update(agent=w["ada"])
    assert _post(w["hal"].user, route, turn_id=str(turn.pk)).status_code == 404
    _untouched(w, child)


@both_routes
def test_a_session_in_a_workspace_the_login_is_not_in_stays_shut(w, route):
    from apps.workspaces.models import Workspace

    child, turn = _work(w)
    Session.objects.filter(pk=child.pk).update(
        workspace=Workspace.objects.create(slug="other", display_name="Other", created_by=w["jj"]))
    assert _post(w["hal"].user, route, turn_id=str(turn.pk)).status_code == 404
    _untouched(w, child)


@both_routes
def test_a_turn_with_no_session_yet_is_told_to_try_again(w, route):
    child, turn = _work(w, canopy_session=None)
    r = _post(w["hal"].user, route, turn_id=str(turn.pk))
    assert r.status_code == 409, r.content
    assert "not linked" in r.json()["detail"] and "try again" in r.json()["detail"]
    _untouched(w, child)


@both_routes
@pytest.mark.parametrize("who", ["ada_login", "mate"])
def test_nobody_else_learns_that_a_turn_has_no_session_yet(w, route, who):
    _, turn = _work(w, canopy_session=None)
    r = _post(w[who], route, turn_id=str(turn.pk))
    assert (r.status_code, r.json()["detail"]) == (404, "no session you can open matches that")


# --- a session started to close when finished: its agent says how it ended ---------------------


def _closing_work(w, **turn):
    child, turn = _work(w, **turn)
    Session.objects.filter(pk=child.pk).update(close_when_finished=True, close_when_finished_at=turn.created_at)
    return child, turn


@pytest.mark.parametrize("kind", ["finished", "asks"])
def test_the_agent_says_how_work_set_to_close_when_finished_ended(w, kind):
    child, turn = _closing_work(w)
    r = _post(w["hal"].user, "handback", turn_id=str(turn.pk), kind=kind)
    assert r.status_code == 200, r.content
    child.refresh_from_db()
    turn.refresh_from_db()
    assert (child.handback, turn.handback) == (kind, kind) and r.json()["recorded"] is True


@pytest.mark.parametrize("setting", [None, False])
def test_a_session_not_started_in_that_mode_is_not_the_agents_to_mark(w, setting):
    child, turn = _work(w)
    Session.objects.filter(pk=child.pk).update(close_when_finished=setting)
    for named in ({}, {"session_id": str(child.pk)}):
        r = _post(w["hal"].user, "handback", turn_id=str(turn.pk), **named)
        assert r.status_code == 200, r.content
        assert (r.json()["recorded"], r.json()["handback"]) == (False, "") and r.json()["detail"]
    _untouched(w, child)


def test_a_turn_naming_another_session_is_still_refused(w):
    child, turn = _work(w)
    other, _ = _work(w)
    r = _post(w["hal"].user, "handback", turn_id=str(turn.pk), session_id=str(other.pk))
    assert r.status_code == 404
    _untouched(w, child, other)


def test_a_turn_in_a_workspace_its_agent_left_is_still_refused(w):
    child, turn = _work(w)
    WorkspaceMembership.objects.filter(user=w["hal"].user).delete()
    r = _post(w["hal"].user, "handback", turn_id=str(turn.pk))
    assert r.status_code in (403, 404)
    _untouched(w, child)


def test_a_turn_of_an_agent_moved_out_of_its_logins_reach_is_still_refused(w):
    child, turn = _work(w)
    elsewhere = Workspace.objects.create(slug="elsewhere", display_name="Elsewhere", created_by=w["jj"])
    type(w["hal"]).objects.filter(pk=w["hal"].pk).update(workspace=elsewhere)
    assert _post(w["hal"].user, "handback", turn_id=str(turn.pk)).status_code == 404
    _untouched(w, child)


def test_only_a_request_that_reads_the_turn_is_told_why(w, monkeypatch):
    """Through a site that does not show this agent, or pinned to another workspace, the turn is not there."""
    from apps.embedding import delegation
    from apps.workspaces.services import ensure_member

    child, turn = _work(w)
    other = Workspace.objects.create(slug="elsewhere", display_name="Elsewhere", created_by=w["jj"])
    ensure_member(other, w["hal"].user)
    pinned = pat_client(w["hal"].user).post("/api/w/elsewhere/canopy-sessions/lineage/handback",
                                           {"kind": "finished", "turn_id": str(turn.pk)}, content_type="application/json")
    assert pinned.status_code in (403, 404)
    monkeypatch.setattr(delegation, "offered_for", lambda request: set())
    assert _post(w["hal"].user, "handback", turn_id=str(turn.pk)).status_code in (403, 404)
    _untouched(w, child)


def test_that_mode_opens_nothing_else(w):
    child, turn = _closing_work(w)
    hal = pat_client(w["hal"].user)
    assert _post(w["hal"].user, "report-back", turn_id=str(turn.pk)).status_code == 404
    assert _post(w["ada_login"], "handback", turn_id=str(turn.pk)).status_code == 404
    assert _post(w["hal"].user, "handback", session_id=str(child.pk)).status_code == 404
    assert hal.post(f"/api/canopy-sessions/{child.pk}/close").status_code == 404
    _untouched(w, child)


@pytest.mark.parametrize("status", [Turn.QUEUED, Turn.DONE])
def test_that_mode_counts_only_while_the_turn_runs(w, status):
    child, turn = _closing_work(w, status=status)
    assert _post(w["hal"].user, "handback", turn_id=str(turn.pk)).status_code == 404
    _untouched(w, child)


def test_that_mode_never_reaches_another_agents_session(w):
    child, turn = _closing_work(w)
    Session.objects.filter(pk=child.pk).update(agent=w["ada"])
    assert _post(w["hal"].user, "handback", turn_id=str(turn.pk)).status_code == 404
    _untouched(w, child)

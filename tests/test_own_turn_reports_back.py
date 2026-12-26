"""An agent's own live turn reports back and hands back when its session is linked only by
`Turn.canopy_session`, as a dispatched or scheduled turn's is (`access.own_work_session`): its
own turn only, and a turn with no session linked yet is told to try again."""
from __future__ import annotations

import pytest

from apps.agents.models import Agent
from apps.canopy_sessions import access
from apps.canopy_sessions.models import Session
from apps.harness.models import Turn
from tests.token_helpers import pat_client

from .fixtures.session_ownership import (  # noqa: F401 — the fixture
    _dispatched_turn,
    _managed_child,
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


def test_a_turn_linked_only_by_canopy_session_reports_back(w):
    child, turn = _work(w)
    r = _post(w["hal"].user, "report-back", turn_id=str(turn.pk))
    assert r.status_code == 200, r.content
    report = _reports_in_parent(w).get()
    assert "https://x/pr/1" in report.prompt and report.initiator_user == w["jj"]
    child.refresh_from_db()
    assert child.reported_back_at is not None


@pytest.mark.parametrize("managed", [True, False])
def test_a_turn_linked_only_by_canopy_session_hands_back_and_keeps_it(w, managed):
    if managed:
        child = _managed_child(w)
        turn = _dispatched_turn(child, w)
    else:
        child, turn = _work(w)
    r = _post(w["hal"].user, "handback", turn_id=str(turn.pk))
    assert r.status_code == 200, r.content
    child.refresh_from_db()
    turn.refresh_from_db()
    assert (child.handback, turn.handback) == ("finished", "finished")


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


def test_the_slack_rule_is_not_widened(w):
    """`own_turn_session` also lets a login move a Slack thread: it stays on `chat_session`."""
    child, turn = _work(w)
    assert access.own_turn_session(w["hal"].user, turn.pk) is None
    assert access.own_work_session(w["hal"].user, turn.pk) == child
    assert Agent.objects.get(pk=turn.agent_id).user_id == w["hal"].user_id

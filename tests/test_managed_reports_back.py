"""A managed child reports back to its parent (apps/canopy_sessions/lineage_api.py,
ownership.py).

`managed` is AI-managed: an agent drives the child to done and it reports back. Its agent's
own login may report for it, accountable to the person behind the dispatching turn; a
close-out that did not report back is relayed for it, once per turn; the caller envelope
tells the child it must; and a report tells the reaper the work is done.
"""
from __future__ import annotations

import uuid

import pytest

from apps.canopy_sessions import lineage, lineage_api, reaper
from apps.canopy_sessions.models import Session
from apps.harness import caller_context
from apps.harness.models import Turn
from apps.harness.turn_close import close_turn
from tests.token_helpers import pat_client

from .fixtures.session_ownership import (  # noqa: F401 — the fixture
    _dispatched_turn,
    _managed_child,
    _reports_in_parent,
    w,
)

pytestmark = pytest.mark.django_db
_WORLD = w


def _report(client, body):
    return client.post("/api/canopy-sessions/lineage/report-back", body, content_type="application/json")


def test_the_child_s_own_agent_reports_back_as_itself(w):
    child = _managed_child(w)
    turn = _dispatched_turn(child, w)

    r = _report(pat_client(w["hal"].user), {"turn_id": str(turn.pk), "summary": "Built: https://x/pr/1"})

    assert r.status_code == 200, r.content
    report = _reports_in_parent(w).get()
    assert "Hal is managing a session" in report.prompt and "https://x/pr/1" in report.prompt
    # Accountable to the person behind the dispatching turn, not the agent's login.
    assert (report.initiator_kind, report.initiator_user) == ("system", w["jj"])
    child.refresh_from_db()
    assert child.reported_back_at is not None
    assert child.metadata[lineage.REPORTS_KEY][-1]["agent"] == "hal"
    assert reaper.has_reported(child)


def test_the_dispatching_agent_reports_for_its_child_by_session(w):
    child = _managed_child(w)
    Turn.objects.filter(pk=w["turn"].pk).update(status=Turn.DONE)
    r = _report(pat_client(w["ada_login"]), {"session_id": str(child.pk), "summary": "Done.", "final": False})
    assert r.status_code == 200, r.content
    assert "interim update" in _reports_in_parent(w).get().prompt
    child.refresh_from_db()
    assert child.reported_back_at is None  # interim: the work carries on


def test_another_agent_cannot_report_for_a_managed_child(w):
    from django.contrib.auth import get_user_model

    from apps.agents.models import Agent
    from apps.workspaces.models import WorkspaceMembership

    login = get_user_model().objects.create_user("eva", "eva@dimagi-ai.com")
    WorkspaceMembership.objects.create(workspace=w["ws"], user=login, role=WorkspaceMembership.EDITOR)
    Agent.objects.create(slug="eva", name="Eva", workspace=w["ws"], owner=w["jj"], user=login)
    child = _managed_child(w)
    turn = _dispatched_turn(child, w)
    r = _report(pat_client(login), {"turn_id": str(turn.pk), "summary": "x"})
    assert r.status_code in (403, 404)
    assert not _reports_in_parent(w).exists()


def _closeout(w, turn, **body):
    payload = {"cli_session_id": f"cli-{uuid.uuid4().hex[:8]}", "title": "Built the KMC bot",
               "summary": "PR https://x/pr/2 merged.", "turn_id": str(turn.pk), **body}
    return pat_client(w["hal"].user).post("/api/agents/hal/turns/", payload, content_type="application/json")


def _end(turn, run_on_commit):
    with run_on_commit(execute=True):
        assert close_turn(turn, Turn.DONE, from_states=[Turn.RUNNING])


def test_a_report_after_the_close_out_is_the_only_one_the_parent_gets(w, django_capture_on_commit_callbacks):
    """The turn is still running when it files its close-out, and may report after."""
    child = _managed_child(w)
    turn = _dispatched_turn(child, w)
    assert _closeout(w, turn).status_code == 201
    assert not _reports_in_parent(w).exists()

    report = {"turn_id": str(turn.pk), "summary": "Done: https://x/pr/2"}
    assert _report(pat_client(w["hal"].user), report).status_code == 200
    _end(turn, django_capture_on_commit_callbacks)

    assert "without reporting back" not in _reports_in_parent(w).get().prompt


def test_a_close_out_without_a_report_is_relayed_to_the_parent_once(w, django_capture_on_commit_callbacks):
    child = _managed_child(w)
    turn = _dispatched_turn(child, w)

    assert _closeout(w, turn).status_code == 201
    _end(turn, django_capture_on_commit_callbacks)
    relayed = _reports_in_parent(w).get()
    assert "closed out its turn without reporting back" in relayed.prompt
    assert "Built the KMC bot" in relayed.prompt and "https://x/pr/2" in relayed.prompt
    assert (relayed.initiator_via, relayed.initiator_user) == (lineage_api.RELAY_VIA, w["jj"])
    child.refresh_from_db()
    assert child.reported_back_at is not None

    assert _closeout(w, turn).status_code == 201  # a re-posted close-out
    assert _reports_in_parent(w).count() == 1


def test_a_child_that_reported_back_itself_is_not_relayed(w):
    child = _managed_child(w)
    turn = _dispatched_turn(child, w)
    assert _report(pat_client(w["hal"].user), {"turn_id": str(turn.pk), "summary": "Done."}).status_code == 200
    assert _closeout(w, turn).status_code == 201
    assert _reports_in_parent(w).count() == 1


def test_a_handoff_child_s_close_out_is_not_relayed(w):
    child = _managed_child(w)
    Session.objects.filter(pk=child.pk).update(ownership="handoff", handoff_to=w["jj"], handoff_reason="jj's")
    child.refresh_from_db()
    turn = _dispatched_turn(child, w)
    assert _closeout(w, turn).status_code == 201
    assert not _reports_in_parent(w).exists()


def test_the_envelope_tells_a_managed_child_to_report_back(w):
    child = _managed_child(w)
    block = caller_context.build(_dispatched_turn(child, w))["managed_child"]
    assert block["session_id"] == str(child.pk) and block["parent_session_id"] == str(w["parent"].pk)
    assert block["owner_agent"] == "ada" and block["reported_back"] is False
    assert "report_back_to_parent" in block["report_back"]
    assert caller_context.build(w["turn"])["managed_child"] is None


def _nobody_dispatched(w):
    """The dispatching turn was a schedule's: no person stands behind it."""
    Turn.objects.filter(pk=w["turn"].pk).update(initiator_kind="system", initiator_user=None, enqueued_by=None)


def test_with_nobody_behind_the_dispatch_the_report_is_recorded_instead_of_refused(w):
    child = _managed_child(w)
    turn = _dispatched_turn(child, w)
    _nobody_dispatched(w)

    r = _report(pat_client(w["hal"].user), {"turn_id": str(turn.pk), "summary": "Built: https://x/pr/1"})

    assert r.status_code == 200, r.content
    assert (r.json()["status"], r.json()["turn_id"]) == ("recorded", None)
    assert "closing message" in r.json()["message"]
    assert not _reports_in_parent(w).exists(), "nobody asked for a turn there"
    child.refresh_from_db()
    assert child.reported_back_at is not None and reaper.has_reported(child)


def test_blocked_with_nobody_behind_the_dispatch_says_where_to_ask(w):
    child = _managed_child(w)
    turn = _dispatched_turn(child, w)
    _nobody_dispatched(w)
    r = _report(pat_client(w["hal"].user), {"turn_id": str(turn.pk), "summary": "Which one?", "kind": "blocked"})
    assert r.status_code == 409 and "create_agent_task" in r.json()["detail"]
    child.refresh_from_db()
    assert child.reported_back_at is None


def test_a_managed_child_s_first_turn_is_told_to_report_back_before_its_session_exists(w):
    """A runner is handed the envelope with the claim, before it makes the turn's session."""
    turn = _dispatched_turn(None, w, parent_turn=w["turn"], parent_session=w["parent"], enqueued_by=w["ada_login"])
    block = caller_context.build(turn)["managed_child"]
    assert block["session_id"] is None and block["parent_session_id"] == str(w["parent"].pk)
    assert block["owner_agent"] == "ada" and block["reported_back"] is False
    assert "report_back_to_parent" in block["report_back"]


@pytest.mark.parametrize("mode", ["", "own", "handoff"])
def test_only_a_managed_dispatch_is_told_to_report_back(w, mode):
    turn = _dispatched_turn(None, w, parent_turn=w["turn"], parent_session=w["parent"], ownership=mode)
    assert caller_context.build(turn)["managed_child"] is None


def test_a_session_s_own_mode_wins_over_the_turn_that_made_it(w):
    child = _managed_child(w)
    Session.objects.filter(pk=child.pk).update(ownership="handoff", handoff_to=w["jj"], handoff_reason="jj's")
    child.refresh_from_db()
    assert caller_context.build(_dispatched_turn(child, w))["managed_child"] is None

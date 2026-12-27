"""A finish ends the claim it names, and an agent's report writes only what a report says."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from django.test import Client

from apps.harness import agent_report, claim, runner_protocol, services
from apps.harness.models import Turn, TurnAgentToken
from apps.harness.schemas import TurnFinishIn
from apps.tokens.models import PersonalToken
from tests.fixtures.midturn import midturn_ctx, send_message

pytestmark = pytest.mark.django_db(transaction=True)


@pytest.fixture
def world():
    user, _ws, agent, session, runner = midturn_ctx()
    client = Client()
    client.force_login(user)
    return SimpleNamespace(user=user, agent=agent, session=session, runner=runner, client=client)


def _claim(world):
    resp = world.client.post(f"/api/harness/runners/{world.runner.pk}/claim")
    assert resp.status_code == 200, resp.content
    return resp.json()


def _finish(world, turn_id, **body):
    return world.client.post(f"/api/harness/turns/{turn_id}/finish", content_type="application/json",
                             data={"result_note": "", **body})


def _again(world):
    """(the first claim, the second) of one turn, by the same runner."""
    send_message(world.session, "k1", "make the slide")
    first = _claim(world)
    assert _finish(world, first["id"], status="failed", claimed_at=first["claimed_at"]).json()["status"] == "queued"
    second = _claim(world)
    assert second["id"] == first["id"] and second["claimed_at"] != first["claimed_at"]
    return first, second


def _login(world, turn_id):
    _raw, token = PersonalToken.create_for_user(user=world.user, label="turn")
    TurnAgentToken.objects.create(turn_id=turn_id, runner=world.runner, token=token)
    return token


@pytest.mark.parametrize("report", [
    {"status": "done", "session_key": "s-old", "result_note": "old"}, {"status": "failed"}, {"status": "cancelled"},
    {"status": "failed", "capped_attempt": "a1"}])
def test_a_finish_for_an_earlier_claim_changes_nothing(world, report):
    first, second = _again(world)
    token = _login(world, first["id"])
    resp = _finish(world, first["id"], claimed_at=first["claimed_at"], **report)
    assert resp.status_code == 409
    turn = Turn.objects.get(pk=first["id"])
    assert (turn.status, turn.session_key, turn.attempts) == (Turn.CLAIMED, "", 1)
    token.refresh_from_db()
    assert token.revoked_at is None
    assert _finish(world, second["id"], status="done", claimed_at=second["claimed_at"]).json()["status"] == "done"
    token.refresh_from_db()
    assert token.revoked_at is not None


def test_a_repeated_finish_of_its_own_claim_is_answered_as_the_first(world):
    send_message(world.session, "k1", "make the slide")
    got = _claim(world)
    body = {"status": "done", "session_key": "s1", "claimed_at": got["claimed_at"]}
    assert [_finish(world, got["id"], **body).status_code for _ in range(2)] == [200, 200]
    assert Turn.objects.get(pk=got["id"]).events.filter(kind="status", payload__status="done").count() == 1


def test_a_finish_that_names_no_claim_ends_the_one_that_holds(world):
    first, _second = _again(world)
    assert _finish(world, first["id"], status="done").json()["status"] == "done"


@pytest.mark.parametrize("status", ["done", "failed"])
def test_a_claim_made_while_the_finish_is_handled_is_not_ended_by_it(world, monkeypatch, status):
    """The WHERE of each UPDATE holds the claim, not only the check before it."""
    send_message(world.session, "k1", "make the slide")
    first = _claim(world)
    turn = Turn.objects.get(pk=first["id"])
    payload = TurnFinishIn(status=status, claimed_at=first["claimed_at"])
    real = services.finish_turn
    held = {}

    def moved_first(*a, **k):
        real(Turn.objects.get(pk=turn.pk), status="failed")     # back in the queue ...
        assert claim.claim_next_turn(world.runner) == turn       # ... and claimed again
        held["token"] = _login(world, turn.pk)
        return real(*a, **k)

    monkeypatch.setattr(services, "finish_turn", moved_first)
    with pytest.raises(runner_protocol.ProtocolError) as refused:
        runner_protocol.finish(turn, payload)
    assert refused.value.status == 409
    turn.refresh_from_db()
    held["token"].refresh_from_db()
    assert (turn.status, turn.attempts, held["token"].revoked_at) == (Turn.CLAIMED, 1, None)


def test_a_report_beside_the_finish_leaves_the_harness_its_columns(world, monkeypatch):
    send_message(world.session, "k1", "make the slide")
    got = _claim(world)
    read = agent_report._claim_dispatch_row

    def then_finished(agent, data):
        turn = read(agent, data)
        assert _finish(world, got["id"], status="done", result_note="did it").status_code == 200
        return turn

    monkeypatch.setattr(agent_report, "_claim_dispatch_row", then_finished)
    agent_report.upsert_turn(world.agent, SimpleNamespace(
        title="Made it", summary="s", task_ext_ids=["T-1"], work_product_urls=[], session_slug="", share_token="",
        source="agent", cli_session_id="c1", started_at=None, ended_at=None, origin_ref={"x": 1}, turn_id=got["id"]))
    turn = Turn.objects.get(pk=got["id"])
    assert (turn.status, turn.result_note, turn.report_title) == (Turn.DONE, "did it", "Made it")
    assert turn.finished_at is not None and turn.origin_ref["x"] == 1 and turn.reported_at is not None

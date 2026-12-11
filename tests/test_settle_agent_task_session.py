"""A finished agent task leaves its session in nobody's attention list, unless its words name the agent's owner."""
from __future__ import annotations

import datetime as dt

import pytest
from django.utils import timezone

from apps.agent_tasks.models import AgentTask
from apps.canopy_sessions import housekeeping, ownership
from apps.canopy_sessions.models import Message
from apps.harness.models import Turn

from .fixtures.session_ownership import w  # noqa: F401 — the fixture
from .test_stopped_midwork import DIED, A, U, _session

pytestmark = pytest.mark.django_db
_WORLD = w

ASKING = "Submitted. Can you confirm the wording before you send it?"


def _held(w, status, rows):
    task = AgentTask.objects.create(agent=w["hal"], name="question", output_schema={}, input={}, status=status,
                                    deadline_at=timezone.now() + dt.timedelta(minutes=5), created_by=w["ada_login"])
    session, turn = _session(w, rows, origin=Turn.ORIGIN_API, turn={"origin_ref": {"agent_task": str(task.pk)}})
    task.turn = turn
    task.save(update_fields=["turn"])
    return session


def _settle(session):
    [row] = housekeeping.settle(dry_run=False, session_ids=[session.pk])
    session.refresh_from_db()
    return row


@pytest.mark.parametrize("status", [AgentTask.DONE, AgentTask.CANCELLED, AgentTask.FAILED])
def test_closing_words_of_an_ended_task_ask_nobody(w, status):
    session = _held(w, status, ((U, "go"), (A, ASKING)))
    assert _settle(session).action == ownership.SETTLED
    assert session.ownership == "" and session.handoff_to_id is None


def test_the_same_words_with_no_task_are_handed_to_the_owner(w):
    session, _turn = _session(w, ((U, "go"), (A, ASKING)), origin=Turn.ORIGIN_API)
    assert _settle(session).action == housekeeping.HANDED_OFF


def test_a_line_for_the_agents_owner_is_handed_over(w):
    session = _held(w, AgentTask.DONE, ((U, "go"), (A, f"{ASKING}\n\nFor Hal's owner: add Otto to the sales list.")))
    assert _settle(session).action == housekeeping.HANDED_OFF
    assert session.handoff_to == w["jj"]
    assert session.handoff_reason == "For Hal's owner: add Otto to the sales list."


def test_ending_on_the_submit_call_is_an_end_not_a_death(w):
    """The result IS the answer: no closing words are owed, so nothing is investigated."""
    session = _held(w, AgentTask.DONE, DIED)
    assert _settle(session).action == ownership.SETTLED
    assert Message.objects.filter(session=session).count() == len(DIED)


def test_an_agent_that_died_before_answering_is_still_investigated(w):
    assert _settle(_held(w, AgentTask.FAILED, DIED)).action == housekeeping.INVESTIGATED


def test_an_open_tasks_session_is_left_open(w):
    row = _settle(_held(w, AgentTask.RUNNING, ((U, "go"), (A, "Reading."))))
    assert row.action == housekeeping.LEFT_OPEN and "still open" in row.why

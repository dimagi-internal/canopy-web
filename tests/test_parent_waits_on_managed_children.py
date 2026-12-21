"""A parent whose agent dispatched managed work and ended its turn to wait for it is
`working`, not the person's move, while those children run (`feed.move_of` step 11).

The case that motivated it: Ada dispatches two managed sessions, says "I'll pick this up
when they report back", and ends her turn. The children were green; the parent sat yellow
("your move") with nothing for the person to do.
"""
from __future__ import annotations

import pytest
from django.utils import timezone

from apps.canopy_sessions import feed, session_state
from apps.canopy_sessions.feed import Facts
from apps.canopy_sessions.models import Message, Session, SessionParticipant
from apps.harness.models import Turn

from . import test_session_attention as attention_tests
from .test_session_attention import AGO, NOW, _row


@pytest.fixture
def world():
    """The attention suite's world: a workspace, jj, an agent and a cloud box."""
    return attention_tests.world.__wrapped__()


def verdict(**facts):
    return feed.move_of(Facts(**{"last_activity_at": AGO(minutes=1), **facts}), NOW)


@pytest.mark.parametrize(("facts", "expected"), [
    # the agent spoke last, children running: working, saying why
    ({"agent_spoke_last": True, "children_working": 1}, ("working", "1 managed session running")),
    ({"agent_spoke_last": True, "children_working": 3}, ("working", "3 managed sessions running")),
    # ...a plain or "finished" handback too
    ({"agent_spoke_last": True, "children_working": 2, "handback": "finished",
      "handback_at": AGO(minutes=1)}, ("working", "2 managed sessions running")),
    # an explicit question stays the person's move
    ({"agent_spoke_last": True, "children_working": 2, "handback": "asks",
      "handback_at": AGO(minutes=1)}, ("yours", "")),
    # a dialog always wins
    ({"waiting_on_you": True, "children_working": 2}, ("yours", "waiting on your answer")),
    # an explicit close wins
    ({"archived": True, "agent_spoke_last": True, "children_working": 2}, ("done", "closed")),
    # a fault the fleet owns is still reported as one
    ({"newest_turn_status": "failed", "children_working": 2}, ("working", "")),
    # no children running: unchanged
    ({"agent_spoke_last": True, "children_working": 0}, ("yours", "")),
])
def test_precedence(facts, expected):
    v = verdict(**facts)
    assert (v["move"], v["why"]) == expected


def _parent_and_child(w, *, child_turn_status, ownership="managed", child_archived=False):
    parent = Session.objects.create(workspace=w.ws, agent=w.agent, title="conduct")
    SessionParticipant.objects.create(session=parent, user=w.jj, role=SessionParticipant.EDITOR)
    Message.objects.create(session=parent, turn_index=0, role=Message.USER, plaintext="dispatch it", typed=True)
    Message.objects.create(session=parent, turn_index=1, role=Message.ASSISTANT,
                           plaintext="Dispatched; I'll pick up when it reports back.")
    child = Session.objects.create(
        workspace=w.ws, agent=w.agent, title="child", parent_session=parent, relation="dispatch",
        ownership=ownership, status=Session.ARCHIVED if child_archived else Session.ACTIVE)
    Turn.objects.create(chat_session=child, idempotency_key=f"child-{child.pk}", status=child_turn_status,
                        claimed_by=w.cloud if child_turn_status != Turn.QUEUED else None,
                        claimed_at=timezone.now() if child_turn_status != Turn.QUEUED else None)
    return parent, child


@pytest.mark.django_db
@pytest.mark.parametrize("status", [Turn.QUEUED, Turn.CLAIMED, Turn.RUNNING])
def test_a_parent_with_a_running_managed_child_is_working_on_the_list(world, status):
    parent, _ = _parent_and_child(world, child_turn_status=status)
    row = _row(world, parent)
    assert row["attention"]["move"] == "working"
    assert row["attention"]["why"] == "1 managed session running"
    assert row["feed_status"] == ""  # off the supervisor feed


@pytest.mark.django_db
@pytest.mark.parametrize("kw", [
    {"child_turn_status": Turn.DONE},                       # the child finished
    {"child_turn_status": Turn.NEEDS_HUMAN},                # the child waits on a person itself
    {"child_turn_status": Turn.RUNNING, "ownership": "handoff"},  # a person drives it, not the parent
    {"child_turn_status": Turn.RUNNING, "child_archived": True},  # closed
])
def test_a_parent_whose_children_are_not_running_on_its_work_is_yours(world, kw):
    parent, _ = _parent_and_child(world, **kw)
    row = _row(world, parent)
    assert row["attention"]["move"] == "yours"
    assert row["feed_status"] == feed.WAITING


@pytest.mark.django_db
def test_prime_children_working_counts_per_parent_in_one_query(world, django_assert_num_queries):
    p1, _ = _parent_and_child(world, child_turn_status=Turn.RUNNING)
    Session.objects.create(workspace=world.ws, agent=world.agent, title="c2", parent_session=p1,
                           ownership="managed")
    c3 = Session.objects.create(workspace=world.ws, agent=world.agent, title="c3", parent_session=p1,
                                ownership="managed")
    Turn.objects.create(chat_session=c3, idempotency_key="c3", status=Turn.QUEUED)
    lone = Session.objects.create(workspace=world.ws, agent=world.agent, title="lone")
    rows = list(Session.objects.filter(pk__in=[p1.pk, lone.pk]))
    with django_assert_num_queries(1):
        session_state.prime_children_working(rows)
    got = {s.pk: s._children_working for s in rows}
    assert got == {p1.pk: 2, lone.pk: 0}


def test_children_why_reads_naturally():
    assert feed.children_why(1) == "1 managed session running"
    assert feed.children_why(4) == "4 managed sessions running"

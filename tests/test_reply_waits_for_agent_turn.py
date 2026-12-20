"""A reply sent into the conversation an AGENT turn is still running in waits.

The agent turn has no `chat_session` (one target only); its conversation is its
`canopy_session`. A reply there resumes the same Claude session, and a second
process resuming a session the first still holds ends the first one. So the
reply is "queued behind" the agent turn and not claimable until it ends.
"""
from __future__ import annotations

import pytest

from apps.harness import claim, routing
from apps.harness import services as harness
from apps.harness.models import Turn
from tests.fixtures.midturn import BY_CANOPY
from tests.fixtures.midturn import midturn_ctx as _ctx
from tests.fixtures.midturn import send_message as _send

pytestmark = pytest.mark.django_db(transaction=True)


def _running_agent_turn(agent, session, runner):
    turn, _ = harness.enqueue_turn(initiator=BY_CANOPY, agent=agent, origin=Turn.ORIGIN_API,
                                   idempotency_key="a1", prompt="improve the targeting")
    assert claim.claim_next_turn(runner) == turn
    Turn.objects.filter(pk=turn.pk).update(canopy_session=session)
    turn.refresh_from_db()
    return turn


@pytest.mark.parametrize("midturn", [True, False])
def test_a_reply_waits_for_the_agent_turn_running_in_its_conversation(midturn):
    _user, _ws, agent, session, runner = _ctx(midturn=midturn)
    first = _running_agent_turn(agent, session, runner)
    reply = _send(session, "k2", "ship it, don't wait for review")

    assert routing.blocking_turn(reply) == first
    assert claim.claim_next_turn(runner) is None

    Turn.objects.filter(pk=first.pk).update(status=Turn.DONE)
    assert routing.blocking_turn(reply) is None
    assert claim.claim_next_turn(runner) == reply


def test_a_finished_agent_turn_does_not_hold_its_conversation():
    _user, _ws, agent, session, runner = _ctx()
    first = _running_agent_turn(agent, session, runner)
    Turn.objects.filter(pk=first.pk).update(status=Turn.FAILED)
    reply = _send(session, "k2", "and the other one")
    assert routing.blocking_turn(reply) is None
    assert claim.claim_next_turn(runner) == reply

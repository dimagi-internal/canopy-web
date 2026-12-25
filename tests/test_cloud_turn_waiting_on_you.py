"""A cloud turn that ends waiting on a person is on that person's feed.

The cloud never sets `RunnerBinding.pending_question` (only the laptop's report
loop does), and its turns always finish `done`. So for a cloud turn, "waiting on
you" can't come from a dialog. It comes from the feed's other half
(`apps/canopy_sessions/feed.py`): the agent had the last word and stopped, in a
session that started MANUAL. Such a session stays listed, and a
cloud session with no creator belongs to its agent's owner. This pins the whole
behaviour on the real email-turn path:

* a manual cloud email turn that finished with a draft is on the owner's feed,
  and the owner is the one pushed when it finishes;
* it leaves the feed once someone replies;
* an AUTO cloud turn is never on it, and once done it leaves the active list.
"""
from __future__ import annotations

import pytest
from django.contrib.auth.models import User
from django.test import Client
from django.utils import timezone

from apps.agents.models import Agent
from apps.canopy_sessions import feed, staleness
from apps.canopy_sessions.models import Message, RunnerBinding
from apps.harness import services
from apps.harness.models import Runner, Turn
from apps.push import services as push_services
from apps.workspaces.models import Workspace, WorkspaceMembership
from tests.fixtures.built_once import built_once

pytestmark = pytest.mark.django_db


@built_once
def world():
    jj = User.objects.create_user("jj", "jj@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="connect", display_name="Connect", created_by=jj)
    WorkspaceMembership.objects.create(user=jj, workspace=ws, role=WorkspaceMembership.OWNER)
    agent = Agent.objects.create(slug="ace", name="ACE", workspace=ws, owner=jj)
    # Paired by somebody else: nobody sits at a cloud box.
    ops = User.objects.create_user("ops", "ops@dimagi.com", "pw")
    WorkspaceMembership.objects.create(user=ops, workspace=ws, role=WorkspaceMembership.EDITOR)
    cloud = Runner.objects.create(
        name="cloud-ec2-1", kind=Runner.CLOUD, host="ec2", owner=ops, workspace=ws,
        location=Runner.CLOUD, status=Runner.ONLINE, last_heartbeat_at=timezone.now(),
    )
    return jj, agent, cloud


def _email_turn_finished(agent, cloud, *, mode, said="Draft reply to Ali. Approve to send?"):
    """An ACE email turn the cloud ran to completion, as the runner leaves it. The
    turn is `done` with its mode stamped at claim, the thread's session is bound to
    the cloud box under the Claude session id, and the agent's draft is its last word."""
    turn, created = services.enqueue_turn(
        agent=agent, origin=Turn.ORIGIN_EMAIL, idempotency_key=f"email-ace-{mode}",
        prompt="/ace:turn --thread t1",
        origin_ref={"thread_id": f"t-{mode}", "subject": "Latest on workflows",
                    "from": "Ali <ali@example.org>"},
    )
    assert created and turn.chat_session_id, "precondition: an email turn targets the thread's session"
    session = turn.chat_session
    Turn.objects.filter(pk=turn.pk).update(
        status=Turn.DONE, turn_mode=mode, claimed_by=cloud, session_key=f"uuid-{mode}",
        claimed_at=timezone.now(), finished_at=timezone.now(),
    )
    RunnerBinding.objects.update_or_create(
        session=session,
        defaults={"runner": cloud, "session_key": f"uuid-{mode}", "live_seen_at": timezone.now()},
    )
    Message.objects.create(session=session, turn_index=1, role=Message.USER,
                           plaintext="/ace:turn --thread t1", content={})
    Message.objects.create(session=session, turn_index=2, role=Message.ASSISTANT,
                           plaintext=said, content={})
    turn.refresh_from_db()
    return session, turn


def _row(user, session, state="active"):
    c = Client()
    c.force_login(user)
    rows = c.get(f"/api/canopy-sessions/?reply=true&state={state}").json()
    return next((r for r in rows if r["id"] == str(session.id)), None)


def test_a_manual_cloud_turn_left_waiting_is_on_the_owners_feed(world):
    jj, agent, cloud = world
    session, turn = _email_turn_finished(agent, cloud, mode="manual")
    row = _row(jj, session)
    assert row is not None, "the finished cloud session must stay listed"
    assert row["feed_status"] == feed.WAITING
    assert row["turn_mode"] == "manual"
    assert "Approve to send" in row["last_reply"]
    # And the "is done" push goes to the same person the feed shows it to.
    assert push_services._finish_audience(turn) == jj


def test_it_leaves_the_feed_once_someone_replies(world):
    jj, agent, cloud = world
    session, _turn = _email_turn_finished(agent, cloud, mode="manual")
    Message.objects.create(session=session, turn_index=3, role=Message.USER,
                           plaintext="Send it", content={}, typed=True)
    Turn.objects.create(chat_session=session, origin=Turn.ORIGIN_CANOPY_WEB_CHAT,
                        idempotency_key="reply-1", status=Turn.QUEUED)
    row = _row(jj, session)
    assert row["feed_status"] == ""
    assert row["attention"]["move"] == feed.WORKING


def test_a_reply_nothing_picked_up_is_the_fleets_not_the_persons(world):
    """The person spoke last and no turn took it: a fault the fleet owns — `working`,
    delayed, off their feed."""
    jj, agent, cloud = world
    session, turn = _email_turn_finished(agent, cloud, mode="manual")
    # Long enough ago that its own rows have landed.
    Turn.objects.filter(pk=turn.pk).update(finished_at=timezone.now() - staleness.DONE_LANDING_GRACE)
    Message.objects.create(session=session, turn_index=3, role=Message.USER,
                           plaintext="Send it", content={}, typed=True)
    row = _row(jj, session)
    assert row["attention"]["move"] == feed.WORKING
    assert row["attention"]["delayed"]["kind"] == feed.UNPICKED
    assert row["attention"]["delayed"]["why"] == "your message was never picked up"
    assert row["feed_status"] == ""


def test_an_auto_cloud_turn_that_settled_is_done_and_pushes_nobody(world, settings):
    """An unattended auto run that finished is settled (archived) on its turn's commit, so
    it is `done` — off the feed — and the "is done" push that drains later finds it so."""
    jj, agent, cloud = world
    settings.SESSION_SETTLE_ENABLED = True
    session, turn = _email_turn_finished(agent, cloud, mode="auto", said="Replied to Ali.")
    from apps.canopy_sessions import housekeeping
    housekeeping.settle(dry_run=False, session_ids=[session.pk])
    session.refresh_from_db()
    row = _row(jj, session, state="all")
    assert row["attention"]["move"] == feed.DONE
    assert row["feed_status"] == ""
    assert push_services._worth_a_push(session, jj) is False

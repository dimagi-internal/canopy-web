"""A conversation with one runner (a laptop unless `kind` says otherwise) that delivers follow-ups mid-turn."""
from __future__ import annotations

from django.contrib.auth.models import User
from django.utils import timezone

from apps.agents.models import Agent
from apps.canopy_sessions.models import Session
from apps.harness import claim
from apps.harness import initiator as _initiator
from apps.harness import services as harness
from apps.harness.models import Runner, RunnerAssignment, Turn
from apps.workspaces.models import Workspace, WorkspaceMembership

BY_CANOPY = _initiator.system(via="test")


def midturn_ctx(*, midturn=True, kind=Runner.EMDASH):
    user = User.objects.create_user("jj", "jj@dimagi.com", "pw")
    ws = Workspace.objects.create(slug="w1", display_name="W1", created_by=user)
    WorkspaceMembership.objects.create(user=user, workspace=ws, role=WorkspaceMembership.OWNER)
    agent = Agent.objects.create(slug="ace", name="Ace", workspace=ws)
    session = Session.objects.create(workspace=ws, created_by=user, agent=agent, title="t")
    runner = Runner.objects.create(
        name="acedimagi-mbp-cdp", kind=kind, host="h", owner=user, workspace_id=ws.pk,
        status=Runner.ONLINE, last_heartbeat_at=timezone.now(),
        capabilities={"sessions": True, "midturn": int(midturn)})
    RunnerAssignment.objects.create(agent=agent, runner=runner, rank=0)
    return user, ws, agent, session, runner


def send_message(session, key, prompt):
    turn, _ = harness.enqueue_turn(initiator=BY_CANOPY, session=session, origin=Turn.ORIGIN_API,
                                   idempotency_key=key, prompt=prompt)
    return turn


def running_turn(session, runner):
    first = send_message(session, "k1", "make the slide")
    assert claim.claim_next_turn(runner) == first
    return first

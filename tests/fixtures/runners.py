"""Runners, what they report over REST, and how a waiting turn is judged against them.
A runner enrolled in a workspace: `apps.harness.testing.enrolled`."""
from __future__ import annotations

import datetime as dt

from django.utils import timezone

from apps.harness import claim, routing
from apps.harness.models import Runner, RunnerAccessToken, RunnerDeviceKey, Turn
from apps.harness.testing import enrolled
from apps.workspaces.models import WorkspaceMembership


def online_runner(name: str, owner=None, **fields) -> Runner:
    """A runner that sent a heartbeat just now; a laptop (EMDASH) unless `kind` says otherwise."""
    return Runner.objects.create(**{"name": name, "owner": owner, "kind": Runner.EMDASH, "status": Runner.ONLINE,
                                    "last_heartbeat_at": timezone.now(), **fields})


def canopy_web_laptop(owner, name: str = "jj-mbp", **fields) -> Runner:
    """jj's laptop, online, enrolled in its owner's workspaces, with `canopy-web` checked out."""
    return enrolled(online_runner(name, owner, **{
        "host": "jj-mac", "capabilities": {"projects": ["canopy-web"]}, **fields}))


def runner_access_token(runner) -> str:
    """The raw access token of a runner that has an approved device key."""
    key = RunnerDeviceKey.objects.create(runner=runner, kind=RunnerDeviceKey.SOFTWARE,
                                         jkt=f"jkt-{runner.pk}", status=RunnerDeviceKey.ACTIVE)
    raw, _ = RunnerAccessToken.mint(key)
    return raw


def report_sessions(client, runner_id, sessions):
    return client.post(f"/api/harness/runners/{runner_id}/sessions", {"sessions": sessions},
                       content_type="application/json")


def post_stream(client, runner, session, events):
    return client.post(f"/api/harness/runners/{runner.id}/session-stream",
                       data={"session_id": str(session.id), "events": events}, content_type="application/json")


def heartbeat(client, runner, **extra):
    return client.post(f"/api/harness/runners/{runner.id}/heartbeat",
                       {"active_turn_ids": [], "degraded": False, "note": "", **extra},
                       content_type="application/json")


def assignment_rows(agent, origin, actor=""):
    """The assignment rows a turn of `agent` from `origin` is routed by, best first."""
    defaults, priorities = routing.load_assignment_rows([agent.id])
    return [r for _rank, r in routing.assignment_rows_for(agent.id, origin, actor, defaults, priorities)]


def past_unclaimable_grace(turn):
    """`turn`, queued long enough that nobody claiming it is news."""
    Turn.objects.filter(pk=turn.pk).update(
        created_at=timezone.now() - claim.UNCLAIMABLE_GRACE - dt.timedelta(seconds=30))
    return turn


def workspace_owner_of(agent):
    """Whoever is asking about the stuck turn started the chat — a session turn
    is listed only to someone who may read the chat (the chat ACL, not the
    tenant)."""
    return WorkspaceMembership.objects.filter(
        workspace=agent.workspace, role=WorkspaceMembership.OWNER).first().user

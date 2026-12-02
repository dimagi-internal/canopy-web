"""The /supervisor connect snapshot — current runner status + per-agent waiting
counts for a user, built request-free (a socket has no HttpRequest and is not
tenant-pinned, so it uses the same 'unpinned' visibility branch the REST
apps.agents.gates.visible_agent_workspaces / _runner_visibility_q use)."""
from __future__ import annotations

from django.db.models import Q

from apps.agents import services as agent_services
from apps.harness.models import Runner
from apps.harness.runner_protocol import acting_runner_q
from apps.workspaces import services as wsvc


def _runner_frame(runner: Runner) -> dict:
    return {
        "id": str(runner.id),
        "name": runner.name,
        "kind": runner.kind,
        "status": runner.live_status,
        "last_heartbeat_at": (
            runner.last_heartbeat_at.isoformat() if runner.last_heartbeat_at else None
        ),
    }


def supervisor_snapshot(user) -> dict:
    slugs = set(wsvc.user_workspace_slugs(user))

    # Membership is the whole rule. There is no allow-on-NULL leg for unhomed agents
    # (it would push their slug and open-item count to EVERY connected supervisor
    # socket regardless of tenant); agents/0013 made Agent.workspace NOT NULL.
    agents = [a for a in agent_services.list_agents() if a.workspace_id in slugs]
    # Waiting = waiting ON YOU (`agents.services.waiting_on_you`), the set Home and
    # the Waiting tab list (`GET /api/me/tasks/?waiting=me`). That route reads
    # each organisation under its covering pin (`wsvc.each_organisation`), and
    # those pinned scopes together are exactly `user_workspace_slugs`, so this
    # request-free read spans the same workspaces. The total is the set, not a
    # sum per agent: an unrouted ask is on no agent's board.
    total, per_agent = agent_services.waiting_on_you_counts(user, agents, within=slugs)
    waiting = {a.slug: per_agent.get(a.pk, 0) for a in agents}

    # A computer's key holder (`Runner.COMPUTER`) is no fleet runner.
    # Your own runners in your workspaces (`acting_runner_q`): a runner nobody
    # owns is shown to nobody — a NULL owner fails closed, as over REST.
    runners = Runner.objects.exclude(status=Runner.RETIRED).filter(
        (Q(workspace_id__in=slugs) | Q(workspace_id__isnull=True))
        & acting_runner_q(user)
    )

    return {
        "type": "supervisor.snapshot",
        "runners": [_runner_frame(r) for r in runners],
        "waiting": waiting,
        "total_waiting": total,
    }

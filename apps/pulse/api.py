"""Pulse's reads: one workspace's weeks (any member; what they see is `service.workspace`'s rule), its products,
what the caller could do next, and every organisation's (a superuser; totals only)."""
from __future__ import annotations

from django.http import HttpRequest
from ninja import Router
from ninja.errors import HttpError

from apps.api.auth import session_auth
from apps.api.route_gates import gate
from apps.workspaces import permissions as perms
from apps.workspaces.gates import workspace_for

from . import opportunities as next_up
from . import service
from .schemas import PulseOpportunitiesOut, PulseProductsOut, SystemPulseOut, WorkspacePulseOut
from .weeks import DEFAULT_WEEKS

workspace_router = Router(auth=session_auth, tags=["pulse"])
system_router = Router(auth=session_auth, tags=["pulse"])


@workspace_router.get("/{slug}/pulse", response=WorkspacePulseOut,
                      summary="This workspace week by week: adoption, the platform, and you")
@gate("member", "logs.read")  # any member; the platform lens and the tables only with logs.read on it
def workspace_pulse(request: HttpRequest, slug: str, weeks: int = DEFAULT_WEEKS) -> dict:
    """The last `weeks` (1-26) Monday-to-Sunday UTC weeks of this workspace and every workspace below it the
    caller is a member of, as lenses of measures: **adoption** (people who use it, who came back, new people,
    shared agents, tasks done, runs that failed), **you** (the caller's own messages, finished runs and
    tasks), and — for a caller who runs the workspace (admin and above) — the **platform** (runs, failures,
    work no person started, the Brain learning loop, how much rests on one person) with per-agent and
    per-person tables for the newest week that is over, and the **busy areas**: agents, MCP tool families and
    projects whose week was far above (or below) the four weeks before it, each with the learners aimed at it.
    Every measure says which way it is heading (`trend`: the newest whole weeks, up to three, against as many before)
    and, for a caller who runs every workspace counted, the `agents` most of it came from.
    The newest week is `partial`. Counted from the analytics fact log, which retention does not purge, so a finished
    week never changes."""
    root = workspace_for(request.user, slug, perms.READ)
    return service.workspace(request.user, root, weeks=weeks)


@workspace_router.get("/{slug}/pulse/products", response=PulseProductsOut,
                      summary="The products this workspace's tree owns, their areas and each area's weeks")
@gate("member")  # any member: the products of the workspaces in the tree they are a member of; counts only
def workspace_pulse_products(request: HttpRequest, slug: str, weeks: int = DEFAULT_WEEKS) -> dict:
    """Every product owned by this workspace or one below it the caller is a member of, with its areas (status,
    description, evidence, any proposal waiting for an owner) and each area's last `weeks` (1-26) weeks: its requests,
    actions or views, people, errors, the busiest person's share (never who) and error classes, flagged spike, growth
    or drop by the busy-areas rule. Counts only."""
    root = workspace_for(request.user, slug, perms.READ)
    return service.products(request, root, weeks=weeks)


@workspace_router.get("/{slug}/pulse/opportunities", response=PulseOpportunitiesOut,
                      summary="What you could do next here: the open findings you may decide, best first")
@gate("member")  # any member, as themselves; only the findings they may decide (brain.review.decidable)
def workspace_pulse_opportunities(request: HttpRequest, slug: str, repo: str | None = None,
                                  limit: int = next_up.SHOWN) -> dict:
    """The best `limit` (1-20) open findings of this workspace and the ones below it that you may decide, each with what
    is wrong, the fix, whether you may ask its agent to make it, and `because`: what in the pulse it is about (an agent
    most failed runs came from, or how long it has waited). `places` counts all of them by the repository the fix
    belongs in; `repo` narrows to one (empty for those that name none). As yourself only: a turn's or an agent's token
    reads none."""
    root = workspace_for(request.user, slug, perms.READ)
    return service.opportunities(request, root, repo=repo, limit=limit)


@system_router.get("/pulse", response=SystemPulseOut,
                   summary="Every organisation week by week: adoption and the platform, totals only (superuser only)")
@gate("superuser")
def system_pulse(request: HttpRequest, weeks: int = DEFAULT_WEEKS) -> dict:
    """The adoption and platform lenses of every organisation (a workspace with no parent) and the tree below
    it, over the last `weeks` (1-26) weeks: totals only, no person and no table. For the operators who run
    canopy itself; a superuser holds no workspace access, so nothing here names what is inside one."""
    if not request.user.is_superuser:
        raise HttpError(403, "only a superuser may see every organisation's pulse")
    return service.system(weeks=weeks)

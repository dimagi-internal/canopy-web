"""/api/harness runner routes: the fleet list, one runner, and capability reports.
"""
from __future__ import annotations

import uuid

from django.db import models
from django.db.models import Q
from django.http import HttpRequest
from ninja.errors import HttpError

from apps.api.route_gates import gate

from . import (
    fleet_admins,
    fleet_replacements,
    routing,
    runner_repos,
)
from . import runners as harness_runners
from .api import (  # noqa: E402
    JOB_CAPABILITIES,
    router,
    runner_or_404,
    runner_read_q,
)
from .api_runners import _open_sessions_by_runner, _with_roots
from .models import (
    SERVES,
    Runner,
    RunnerLeave,
)
from .schemas import (
    RunnerCapabilitiesIn,
    RunnerOut,
)


@router.get("/runners/", response=list[RunnerOut], summary="List the fleet I can see")
@gate("member")  # runner_read_q: the tenant's fleet
def list_runners(request: HttpRequest):
    """The supervisor's runner status, and the fleet read every preflight makes.

    Scoped by TENANT (`runner_read_q`), not by who owns what: a member who
    paired nothing used to list nothing, which reads identically to "this
    workspace has no runners" and is the wrong answer to draw a conclusion from.
    Each row carries `can_manage` for the ownership half. Retired runners are
    excluded at lookup, as everywhere else.
    """
    return _runner_rows(request, _visible_runners(request)[:50])


@router.get("/runners/{runner_id}/", response=RunnerOut, summary="One runner I can see")
@gate("member")  # runner_read_q: the tenant's fleet, as the list
def get_runner(request: HttpRequest, runner_id: uuid.UUID) -> RunnerOut:
    """One row of `GET /runners/` — the same visibility and the same per-caller flags —
    for a page about this runner (`/w/:workspace/runners/:id`). 404 for one the list
    would not show."""
    rows = _runner_rows(request, _visible_runners(request).filter(pk=runner_id))
    if not rows:
        raise HttpError(404, "runner not found")
    return rows[0]


def _visible_runners(request: HttpRequest):
    qs = (
        Runner.objects.exclude(status=Runner.RETIRED)
        .filter(runner_read_q(request))
        # What every RunnerOut row reads (`owner_email`, `paused_by_email`,
        # `private_runner_id`), joined here rather than fetched per row.
        .select_related("owner", "paused_by", "private_runner", "fleet", "fleet_tree")
        .prefetch_related("declared_flags", "enrollments")
        .order_by(models.F("last_heartbeat_at").desc(nulls_last=True))
    )
    from apps.embedding import delegation

    offered = delegation.offered_for(request)
    if offered is not None:
        # A site sees only the runners that serve its own agents — enough for a
        # "continue on…" picker, and nothing about the rest of the fleet.
        following = {r.pk for r in qs if routing.agents_following_runner(r) & set(offered)}
        qs = qs.filter(Q(agent_assignments__agent_id__in=offered) | Q(pk__in=following)).distinct()
    return qs


def _runner_rows(request: HttpRequest, qs) -> list:
    rows = list(qs)
    routing.prime_dedicated_agents(rows)
    open_by_runner = _open_sessions_by_runner([r.pk for r in rows], request.user)
    administered = harness_runners.administered_runner_ids(request.user, rows)
    checkable = fleet_admins.checkable_runner_ids(request.user, rows)
    leaving = set(RunnerLeave.objects.filter(runner__in=[r.pk for r in rows]).values_list("runner_id", flat=True))
    machine_states = fleet_replacements.machine_states(rows)
    for r in rows:
        r._leaving = r.pk in leaving
        r._machine_state = machine_states.get(r.pk, "")
        reasons = open_by_runner.get(r.pk, {})
        r.open_sessions = sum(n for n, _ in reasons.values())
        r.open_sessions_by_reason = {
            reason: {"count": n, "oldest_activity_at": oldest}
            for reason, (n, oldest) in sorted(reasons.items())
        }
        # Resolved here rather than in the schema because it is a property of the
        # (caller, runner) PAIR, and a Ninja resolver only sees the row.
        r.can_manage = r.owner_id in (request.user.id, None)
        # Administration is a WIDER tier than acting as the runner, so it gets
        # its own flag rather than overloading can_manage — the credentials block
        # and the drill panel are gated by different routes.
        r.can_administer = r.pk in administered
        r.can_check = r.pk in checkable
    runner_repos.annotate_for_caller(request.user, rows, administered)
    prime_github_readiness([r for r in rows if r.health])
    return _with_roots(request, rows)


def prime_github_readiness(runners) -> None:
    """Read the `github.<slug>` health checks of every row at once
    (`schemas.runners.github_readiness`): the agents each box runs from one read of
    the lot (`routing.agents_routed_to_of`), and every agent's readiness at once
    (`delegations.readiness_many`), however many boxes and agents."""
    from apps.agents.credentials import delegations  # noqa: PLC0415 — as `schemas.runners.github_readiness`

    rows = list(runners)
    routed = routing.agents_routed_to_of(rows)
    shared = delegations.readiness_many(a for agents in routed.values() for a in agents)
    for r in rows:
        r._routed_agents = routed[r.pk]
        r._readiness_memo = shared


@router.patch("/runners/{runner_id}", response=RunnerOut)
@gate("runner", kind="runner-protocol")
def update_runner_capabilities(request: HttpRequest, runner_id: uuid.UUID, payload: RunnerCapabilitiesIn):
    """Replace a runner's capabilities (owner-gated via _runner_or_404).

    Capabilities are set at pairing; this lets a paired runner opt into driving
    new agents in place, without re-pairing (which would mint a NEW runner and
    orphan the old one's RunnerBindings). capabilities is a routing hint, not a security
    boundary (the workspace gates), so replacing it changes what the runner PULLS,
    never what it may reach.

    EXCEPT `projects`, which the runner REPORTS on every heartbeat. Accepting a hand-written value would be accepting a ghost edit:
    the next heartbeat overwrites it seconds later, so the caller sees a 200,
    believes the repo is declared, and dispatches into a hole. A 422 naming the
    real fix is the honest answer. `projects` is also PRESERVED across a write that
    omits it — it belongs to the runner, so a capabilities PATCH must not drop
    it as a side effect.
    """
    runner = runner_or_404(request, runner_id)
    # A reported key sent back UNCHANGED is an echo, not a declaration: the page's
    # Slack & chat toggle round-trips the capabilities it read. Only a value that
    # differs from what the box reported is a hand edit to refuse.
    # `jobs` ("this box can run plain jobs") and the rest of `JOB_CAPABILITIES` are believed only from the cloud box itself,
    # signed in with its own credential, like a data mode (`runner_protocol.
    # data_mode_trusted`). From a person it is dropped, and what the box last said
    # stays: a PATCH can neither grant it to an old box nor take it away.
    rtok = getattr(request, "runner_token", None)
    jobs_trusted = (rtok is not None and rtok.runner_id == runner.pk
                    and runner.kind == Runner.CLOUD)
    jobs_said = {k: payload.capabilities.pop(k, None) for k in JOB_CAPABILITIES}
    reported = ("projects", "profiles", "envelope", "midturn", "isolated", "stored_projects", "sync", "pack_check", "unprepared",
                "mail_unreadable",
                "data_mode",
                "data_mode_hash", "claude_model", "clis", "clis_unknown")
    payload.capabilities = {k: v for k, v in payload.capabilities.items()
                            if not (k in reported and runner.capabilities.get(k) == v)}
    if "projects" in payload.capabilities:
        raise HttpError(
            422,
            "`projects` is reported by the runner, not set by hand — it is replaced "
            "on every heartbeat from what the box actually has. To make a repo "
            "routable, open it as a project in emdash on that runner (or set "
            "RUNNER_PROJECTS on a cloud runner). PATCH `agents`/`sessions` freely.",
        )
    for key in ("profiles", "envelope", "midturn", "isolated", "stored_projects", "sync", "pack_check", "unprepared", "mail_unreadable", "data_mode",
                "data_mode_hash",
                "claude_model", "clis", "clis_unknown"):
        if key in payload.capabilities:
            # Reported, like `projects` — and here it is a SECURITY property: a hand
            # edit claiming a runner can confine a caller's session would route
            # confined turns to a box that runs them in the full profile. `clis`
            # carries the same numbers per agent CLI (`clis.reported` prefers it).
            raise HttpError(422, f"`{key}` is reported by the runner on every heartbeat, "
                                 "not set by hand.")
    caps = dict(payload.capabilities)
    for key in reported:
        if runner.capabilities.get(key) is not None:
            caps[key] = runner.capabilities[key]
    for key, said in jobs_said.items():
        value = said if jobs_trusted else runner.capabilities.get(key)
        if value is not None:
            caps[key] = value
        else:
            caps.pop(key, None)
    # What a runner serves (`capabilities.serves`) is SERVER-OWNED once it is set (`machine_pairing` records it
    # from the invitation a person approved): a write can neither replace nor clear
    # it, or an agent's runner could lift its own restriction. A box-sent value is
    # ignored; a runner with none may still declare one (a self-restriction).
    if runner.serves():
        caps[SERVES] = runner.serves()
    runner.capabilities = caps
    runner.save(update_fields=["capabilities"])
    return _with_roots(request, runner)

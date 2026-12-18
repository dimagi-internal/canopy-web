"""Which agents a box runs: ONE rule (`runner_routes_agent`, `ServingFacts`, `agents_routed_to`). Import these names from `routing`.
"""
from __future__ import annotations

from django.db.models import Q, prefetch_related_objects

from apps.agents.holding import runner_may_hold_agent
from apps.agents.models import Agent, AgentLicense
from apps.agents.standings import Standings
from apps.workspaces import permissions as perms

from .models import (
    Runner,
    RunnerAssignment,
    Turn,
)
from .routing_machine import _MACHINE_AGENT_RUNNERS, prime_machine_runners, serves_refusal
from .routing_orders import (
    agents_following_runners,
    cannot_serve,
    inherited_orders,
    runner_tenant_slugs,
    runner_tenant_slugs_of,
)

# ---- which agents a box runs: ONE rule ---------------------------------------
#
# "Could this box ever claim a turn of this agent?" — the claim's own STATIC gates,
# with the clock and the queue taken out: the box is not retired, the agent is in
# its tenant (enrolled AND its owner may run work there), its owner may hold the
# agent, and the agent routes to it — an ENABLED assignment row (its default list
# or any source/actor rule) or the workspace order it follows. Availability, the
# cascade and a turn's own requirements decide WHICH box takes a given turn; they
# do not decide whether a box runs the agent at all.
#
# The vault accepts a box's device proof by this rule (plus a box holding a live
# turn of the agent, and the owner's own laptop: `device_keys.runner_serves_agent`),
# and a box prepares exactly these agents (`GET /runners/{id}/agents`). A reader that
# counted disabled rows, ignored enrollment or the hold check, or walked every agent
# a token can list would make a box ask for the vault of an agent it can never claim,
# and email its owner each refusal.

def why_cannot_run(runner: Runner, agent, *, tenants: set | None = None, standings=None) -> str:
    """Why `runner` can never run `agent`, with what would change it and who can do it — or ""
    when nothing static stops it. The claim's gates in the claim's order, as one sentence a
    routing write, a pin refusal and the agent's runner list all show (docs/architecture/runners.md
    § How an agent comes to be served by a runner). The box's self-declared `capabilities.agents`
    is not one of them: it routes nothing.

    `tenants` is `runner_tenant_slugs(runner)` when the caller read it in bulk; `standings` is
    passed to `runner_may_hold_agent` likewise."""
    if runner.status == Runner.RETIRED:
        return f"{runner.name} is retired"
    if not runner.owner_id:
        return f"{runner.name} has no owner, so it serves no workspace"
    if tenants is None:
        tenants = runner_tenant_slugs(runner)
    ws = agent.workspace_id
    if ws not in tenants:
        return (f"{runner.name} does not serve '{ws}', {agent.slug}'s workspace: its owner "
                f"must be an editor or above there, and the runner enrolled in '{ws}' or a workspace "
                f"above it — the runner's owner or one of its admins enrolls it (the runner's page → "
                f"Workspaces, POST /api/harness/runners/{runner.pk}/workspaces)")
    if not runner_may_hold_agent(runner, agent, standings=standings):
        return (f"{runner.name}'s owner is not an admin of {agent.slug}: the agent's owner or "
                f"an owner of '{ws}' makes them one (the agent's settings → Admins, PUT "
                f"/api/agents/{agent.slug}/admins/{{user_id}})")
    said = cannot_serve(runner, agent)
    if said:
        return said
    return ""


def runner_routes_agent(runner: Runner, agent, facts: ServingFacts | None = None) -> bool:
    """Could `runner` ever claim a turn of `agent`? See the block above. `facts`
    (`ServingFacts`) answers from one read of many runners and agents; without
    it, the facts of this one pair are read."""
    if runner.status == Runner.RETIRED or not runner.owner_id or runner.directed_only():
        return False
    facts = facts or ServingFacts([runner], [agent])
    if serves_refusal(runner, agent.slug):
        return False
    if agent.workspace_id not in facts.tenant_slugs(runner):
        return False
    if not facts.may_hold(runner, agent):
        return False
    if facts.assigned(runner, agent):
        return True
    inh = facts.inherited(agent)
    return bool(inh) and any(r.pk == runner.pk for r in inh.runners)


class ServingFacts:
    """What `runner_routes_agent` and `device_keys.runner_serves_agent` read about
    (runner, agent) pairs, read once for many runners and agents — so a screen
    that asks every pair (each agent's vault on Health asks every runner with a
    device key) pays a fixed number of queries, not a dozen per pair.

    Each fact is read on first use, for every runner and agent given. Read per
    request and dropped with it: not a cache, nothing to invalidate. Asking about
    a runner or agent it was not given raises, rather than answering no."""

    def __init__(self, runners, agents) -> None:
        self.runners = [r for r in runners if r is not None]
        self.agents = list(agents)
        self._by_pk = {r.pk: r for r in self.runners}
        # Each runner's flags (`runner_may_hold_agent`), enrollments
        # (`runner_tenant_slugs_of`) and what each serves (`serves_refusal`) without a query each.
        bare = [r for r in self.runners if "declared_flags" not in getattr(r, "_prefetched_objects_cache", {})]
        if bare:
            prefetch_related_objects(bare, "declared_flags", "enrollments")
        prime_machine_runners([r for r in self.runners if not hasattr(r, _MACHINE_AGENT_RUNNERS)])
        self._tenants: dict | None = None
        self._inherited: dict | None = None
        self._assigned: set | None = None
        self._standings = None
        self._live: set | None = None
        self._licensed: set | None = None
        self._once: dict = {}

    def once(self, key, read):
        """`read()` the first time `key` is asked, its answer after — for a
        per-agent fact several checks of one row ask (its vault's members)."""
        if key not in self._once:
            self._once[key] = read()
        return self._once[key]

    def tenant_slugs(self, runner: Runner) -> set[str]:
        if self._tenants is None:
            self._tenants = runner_tenant_slugs_of(self.runners)
        return self._tenants[runner.pk]

    def inherited(self, agent):
        if self._inherited is None:
            self._inherited = inherited_orders([a.id for a in self.agents])
        return self._inherited.get(agent.id)

    def assigned(self, runner: Runner, agent) -> bool:
        """An ENABLED assignment row of `agent` names `runner` (any source)."""
        if self._assigned is None:
            self._assigned = set(
                RunnerAssignment.objects.filter(agent_id__in=[a.id for a in self.agents],
                                                runner_id__in=[r.pk for r in self.runners], enabled=True)
                .values_list("runner_id", "agent_id"))
        return (runner.pk, agent.id) in self._assigned

    def standings(self):
        """Every runner owner's standing with every agent (`access.Standings`)."""
        if self._standings is None:
            self._standings = Standings({r.owner for r in self.runners if r.owner_id}, self.agents)
        return self._standings

    def is_admin(self, owner, agent) -> bool:
        """`agent.is_admin(owner)` for the owner of one of these runners."""
        return self.standings().is_admin(owner, agent)

    def owner_may_reach(self, owner_id: int, agent) -> bool:
        """Could the owner of a COMPUTER be served `agent` on it at all: they could be its
        admin (`Agent.is_admin`'s legs) or hold an ACTIVE license row for it. False rules the
        pair out without asking the rule; True only means ask it. A fleet's poll asks every
        computer about every agent, and nearly every pair is someone else's agent."""
        standings = self.standings()
        role = standings.role(owner_id, agent.workspace_id)
        # `Agent.is_admin`'s own legs, from what was read: a member who is the agent's owner,
        # a workspace owner, or holds an explicit grant. Being a member is not enough: on prod
        # everyone is a member of the root, so a role alone pruned nothing.
        if role is not None and (agent.owner_id == owner_id or perms.role_allows(role, perms.OWN)
                                 or owner_id in standings.grants[agent.pk]):
            return True
        if self._licensed is None:
            owners = {r.owner_id for r in self.runners if r.owner_id}
            self._licensed = set(AgentLicense.objects.filter(status=AgentLicense.ACTIVE, user_id__in=owners)
                                 .values_list("user_id", "agent_id"))
        return (owner_id, agent.pk) in self._licensed

    def may_hold(self, runner: Runner, agent) -> bool:
        """`runner_may_hold_agent`, with every owner's standing read once."""
        # Its own copy of a runner another list loaded, whose flags it read already.
        return runner_may_hold_agent(self._by_pk.get(runner.pk, runner), agent, standings=self.standings())

    def holds_live_turn(self, runner: Runner, agent) -> bool:
        """`runner` has claimed a live turn of `agent`: one targeting it, or one of
        its sessions."""
        if self._live is None:
            ids = [a.id for a in self.agents]
            rows = (Turn.objects.filter(claimed_by_id__in=[r.pk for r in self.runners],
                                        status__in=(Turn.CLAIMED, Turn.RUNNING, Turn.NEEDS_HUMAN))
                    .filter(Q(agent_id__in=ids) | Q(chat_session__agent_id__in=ids))
                    .values_list("claimed_by_id", "agent_id", "chat_session__agent_id"))
            self._live = {(r, a) for r, direct, via in rows for a in (direct, via) if a is not None}
        return (runner.pk, agent.id) in self._live


def agents_routed_to(runner: Runner):
    """Every agent `runner_routes_agent` holds for, by slug: `agents_routed_to_of` for
    one runner, so its flags and its owner's standing with every candidate are read
    once, not an admin check (a membership walk) and a flags read per agent."""
    if runner.status == Runner.RETIRED or not runner.owner_id or runner.directed_only():
        return Agent.objects.none()
    if "declared_flags" not in getattr(runner, "_prefetched_objects_cache", {}):
        prefetch_related_objects([runner], "declared_flags", "enrollments")
    held = [a.id for a in agents_routed_to_of([runner])[runner.pk]]
    return Agent.objects.filter(id__in=held).select_related("owner").order_by("slug")


def agents_routed_to_of(runners) -> dict:
    """`agents_routed_to` for many runners at once, {runner pk: [agents by slug]}:
    tenants, assignment rows and every owner's standing read once for the lot
    (`runner_tenant_slugs_of`, `Standings`), so a fleet listing does not pay a
    membership walk per (runner, agent) pair. Pass runners with
    `prefetch_related("declared_flags", "enrollments")` to skip a query each."""
    runners = list(runners)
    out: dict = {r.pk: [] for r in runners}
    live = [r for r in runners
            if r.status != Runner.RETIRED and r.owner_id and not r.directed_only()]
    if not live:
        return out
    tenants = runner_tenant_slugs_of(live)
    live = [r for r in live if tenants[r.pk]]
    if not live:
        return out
    listed: dict = {r.pk: set() for r in live}
    for rid, aid in (RunnerAssignment.objects.filter(runner__in=live, enabled=True)
                     .values_list("runner_id", "agent_id")):
        listed[rid].add(aid)
    for rid, following in agents_following_runners(live).items():
        listed[rid] |= following
    ids = set().union(*listed.values())
    if not ids:
        return out
    agents = list(Agent.objects.filter(id__in=ids).select_related("owner").order_by("slug"))
    standings = Standings({r.owner for r in live}, agents)
    for r in live:
        out[r.pk] = [a for a in agents
                     if a.id in listed[r.pk] and a.workspace_id in tenants[r.pk]
                     and runner_may_hold_agent(r, a, standings=standings)
                     and not serves_refusal(r, a.slug)]
    return out

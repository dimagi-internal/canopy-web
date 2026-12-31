"""Directed runner routing, the core: the per-agent ordered runner lists (`RunnerAssignment`) and the source/actor rules layered on them, the workspace default order an agent follows (`inherited_orders`), the repo-turn order, the tenant gate every runner-scoped predicate shares (`runner_tenant_slugs` / `agent_tenant_q`), and the one-executing-turn-per-agent-or-session rule with its mid-turn riders. Predicates over rows: nothing here writes a turn. Import these names from `routing`.
"""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from django.db.models import Count, Q

from apps.agents.holding import runner_may_hold_agent
from apps.agents.models import Agent
from apps.agents.standings import Standings
from apps.canopy_sessions.models import RunnerBinding, SessionHandoff
from apps.harness import actors, clis, stored_agents
from apps.harness import runner_requirements as rr
from apps.workspaces import permissions as perms
from apps.workspaces import services as wsvc
from apps.workspaces.models import MAX_DEPTH, Workspace

from . import mail_reading, shared_lane
from .models import (
    Runner,
    RunnerAssignment,
    RunnerEnrollment,
    Turn,
    WorkspaceRunnerOrder,
)
from .routing_machine import _served_agent_slug, dedicated_agent_slugs, prime_machine_runners, serves_refusal


def _prime_rooms(runners) -> None:
    from . import capacity  # noqa: PLC0415 — capacity reads this module's EXECUTING

    capacity.prime(runners)


def load_assignment_rows(agent_ids) -> tuple[dict, dict]:
    """Load every ENABLED assignment row for these agents in one query, split into
    the two shapes routing needs: the per-agent default list (rank-ordered) and the
    per-(agent, source, actor) RULE — a rank-ordered LIST of rows, not one row.

    enabled=False is filtered here, once, so a disabled row can neither claim nor
    count as a better-ranked availability blocker. A rule whose rows are ALL
    disabled therefore disappears entirely and its turns fall through — meaning
    switching a rule off also switches its strictness off, which is what keeps
    "off" from parking a queue.
    """
    defaults: dict = {}
    priorities: dict = {}
    if not agent_ids:
        return defaults, priorities
    rows = (
        RunnerAssignment.objects.filter(agent_id__in=agent_ids, enabled=True)
        # declared_flags: `assignment_rows_for` reads each runner's flags when a
        # turn carries requirements, and must not query per runner.
        .select_related("runner", "runner__leave").prefetch_related("runner__declared_flags").order_by("rank")
    )
    rows = list(rows)
    prime_machine_runners([row.runner for row in rows])
    _prime_rooms([row.runner for row in rows])
    for row in rows:
        if row.source:
            priorities.setdefault((row.agent_id, row.source, row.actor), []).append(row)
        else:
            defaults.setdefault(row.agent_id, []).append((row.rank, row.runner))
    # An agent with no default order of its own follows its workspace's, so
    # every reader of `defaults` — claim, turn status, the unclaimable report,
    # the inbound mailbox routing — sees the inherited list without knowing.
    for agent_id, inh in inherited_orders(agent_ids).items():
        defaults[agent_id] = list(enumerate(inh.runners))
    return defaults, priorities


@dataclass
class InheritedOrder:
    """The default order an agent FOLLOWS because it has none of its own."""

    workspace: str  # the workspace whose order it is (the agent's own, or an ancestor's)
    runners: list  # usable, in rank order
    missing_repo: list  # laptops in the order that do not have the agent's repo
    cannot_hold: list  # boxes whose owner is not one of the agent's admins
    # directed-only boxes in the order (`Runner.directed_only`): take no routed work
    directed: list = field(default_factory=list)


#: `Runner.capabilities` key for the agents a box REPORTS it tried to set up and
#: could not (no clone of the agent on the box): `HeartbeatIn.agents_unprepared`.
UNPREPARED = "unprepared"


def cannot_serve(runner: Runner, agent) -> str:
    """Why this box, by its OWN report, cannot run `agent` (an `Agent`, or its slug)
    — "" when it has not said so. Two reports, each written only by the box itself:

      - a laptop driving emdash names the emdash projects it has (`projects`), and
        an agent's project is its slug. A laptop whose report lacks the slug fails
        the turn at once (`_project_missing` on the runner), so handing it one is
        claiming a turn to fail it. A box
        that has never reported `projects` is UNKNOWN, not "has none". A STORED
        agent (`stored_agents`) has no repo and so no emdash project: the laptop
        runs it from its own materialized copy, so this report never refuses one
        (asked only when `agent` is the `Agent`; a bare slug is read as a repo agent).
      - any box names the agents it tried to set up and could not
        (`capabilities["unprepared"]`). A cloud box with no clone of the agent ran
        its turn in a bare scratch dir, with none of its plugin or credentials,
        and the turn ended without doing anything.

    A box can only refuse work for itself here, so a self-report is safe to trust
    in this direction. And what it serves on its machine (`serves_refusal`), which is
    the same kind of self-restriction. Reads the runner row; its machine siblings
    come from `prime_machine_runners` when the caller loaded them (one query per
    call otherwise, and none for a box with no machine)."""
    slug = agent if isinstance(agent, str) else (getattr(agent, "slug", "") or "")
    if not slug:
        return ""
    said = serves_refusal(runner, slug)
    if said:
        return said
    caps = runner.capabilities or {}
    if (runner.kind == Runner.EMDASH and runner.engine == Runner.ENGINE_EMDASH
            and not stored_agents.is_stored(None if isinstance(agent, str) else agent)
            and "projects" in caps and slug not in runner.observed_projects()):
        return f"{runner.name} has no emdash project '{slug}'"
    if slug in (caps.get(UNPREPARED) or []):
        return f"{runner.name} could not set '{slug}' up (no clone of it on the box)"
    return ""


def agents_following_runner(runner: Runner, among=None) -> set:
    """Agents that reach `runner` through an INHERITED order: no order of their
    own, and the order they follow lists it as usable for them. The claim's
    target filter joins assignment rows, which an inheriting agent has none of.

    `among` narrows the question to those agent ids — the claim passes the agents
    with queued work, so an idle poll (the common case, every box every few
    seconds) asks it of nobody rather than of the whole tree."""
    if among is not None and not among:
        return set()
    if runner.directed_only():
        return set()  # takes no routed work, an inherited order's included
    listed = set(WorkspaceRunnerOrder.objects.filter(runner=runner, enabled=True)
                 .values_list("workspace_id", flat=True))
    if not listed:
        return set()
    scope = listed | wsvc.descendant_slugs(listed, teams=True)
    agents = Agent.objects.filter(workspace_id__in=scope)
    if among is not None:
        agents = agents.filter(id__in=among)
    candidates = set(agents.values_list("id", flat=True))
    return {aid for aid, inh in inherited_orders(candidates).items()
            if any(r.id == runner.id for r in inh.runners)}


def agents_following_runners(runners, among=None) -> dict:
    """{runner pk: `agents_following_runner(runner, among)`} for many boxes, from one
    read of the orders listing them and ONE `inherited_orders` for every agent below
    them — what a fleet listing asks, instead of rebuilding every inherited order per box."""
    runners = [r for r in runners if not r.directed_only()]
    out: dict = {r.pk: set() for r in runners}
    if among is not None and not among:
        return out
    listed: dict = {}
    for rid, ws in (WorkspaceRunnerOrder.objects.filter(runner__in=runners, enabled=True)
                    .values_list("runner_id", "workspace_id")):
        listed.setdefault(rid, set()).add(ws)
    if not listed:
        return out
    below = wsvc.descendant_map(set().union(*listed.values()), teams=True)
    scope = {rid: ws | set().union(*(below.get(w, set()) for w in ws)) for rid, ws in listed.items()}
    by_ws: dict = {}
    agents = Agent.objects.filter(workspace_id__in=set().union(*scope.values()))
    if among is not None:
        agents = agents.filter(id__in=among)
    for aid, ws in agents.values_list("id", "workspace_id"):
        by_ws.setdefault(ws, set()).add(aid)
    inherited = inherited_orders(set().union(*by_ws.values()) if by_ws else ())
    for rid, ws in scope.items():
        candidates = set().union(*(by_ws.get(w, set()) for w in ws))
        out[rid] = {aid for aid in candidates
                    if aid in inherited and any(r.id == rid for r in inherited[aid].runners)}
    return out


def default_order_source(agent) -> str | None:
    """The workspace whose default order this agent would follow: its own
    workspace or the nearest above it with an enabled order. None: none has one."""
    if not agent.workspace_id:
        return None
    chain = [agent.workspace_id, *agent.workspace.ancestor_slugs()]
    have = set(WorkspaceRunnerOrder.objects.filter(workspace_id__in=chain, enabled=True)
               .values_list("workspace_id", flat=True))
    return next((s for s in chain if s in have), None)


def _ancestor_chains(slugs) -> dict:
    """{slug: [slug, parent, grandparent, …]} from ONE read of the workspace tree
    (a small table), instead of a query per level per workspace."""
    parent = dict(Workspace.objects.values_list("slug", "parent_id"))
    out: dict = {}
    for slug in slugs:
        chain, seen, cur = [slug], {slug}, parent.get(slug)
        while cur and cur not in seen and len(chain) <= MAX_DEPTH:
            chain.append(cur)
            seen.add(cur)
            cur = parent.get(cur)
        out[slug] = chain
    return out


def agents_with_own_order(agent_ids) -> set:
    """Agents that have a default order of their own — ANY default row, enabled
    or not. An owner who switched every runner off has still chosen a list;
    falling back to the workspace's would route work they parked."""
    return set(
        RunnerAssignment.objects.filter(agent_id__in=agent_ids, source="")
        .values_list("agent_id", flat=True).distinct()
    )


def inherited_orders(agent_ids) -> dict:
    """{agent_id: InheritedOrder} for every agent here WITHOUT an order of its
    own, whose workspace (or nearest ancestor) has one.

    The order is followed live, never copied: replacing a cloud box means
    editing one workspace's list, not every agent.

    Three kinds of listed runner are dropped for an agent rather than kept — kept,
    each would read as an available better rank and stall the agent behind a box
    that can never take its work, until the cascade grace:
      - a directed-only box (`Runner.directed_only`), which takes no routed work.
      - a laptop that does not have the agent's repo (it reports the emdash
        projects it has, and an agent's project is its slug). A cloud runner sets
        agents up itself and is never dropped for this.
      - a box whose owner is not one of the agent's admins
        (`runner_may_hold_agent`) — the claim would refuse it anyway.
    Both are returned so a screen can say why."""
    agent_ids = set(agent_ids or ())
    if not agent_ids:
        return {}
    own = agents_with_own_order(agent_ids)
    agents = list(Agent.objects.filter(id__in=agent_ids - own).select_related("workspace"))
    if not agents:
        return {}
    chains = _ancestor_chains({a.workspace_id for a in agents if a.workspace_id})
    orders = load_workspace_orders({s for chain in chains.values() for s in chain})
    held: dict = {}  # (agent_id, owner_id) -> bool; owners are few
    standings: list = []  # every listed owner's standing with every agent, read on first ask

    def may_hold(runner, agent) -> bool:
        key = (agent.id, runner.owner_id)
        if key not in held:
            if not standings:
                owners = {r.owner for rs in orders.values() for r in rs if r.owner_id}
                standings.append(Standings(owners, agents))
            held[key] = runner_may_hold_agent(runner, agent, standings=standings[0])
        return held[key]

    out: dict = {}
    for agent in agents:
        source = next((s for s in chains.get(agent.workspace_id, []) if orders.get(s)), None)
        if source is None:
            continue
        inh = InheritedOrder(workspace=source, runners=[], missing_repo=[], cannot_hold=[])
        for r in orders[source]:
            if r.directed_only():
                inh.directed.append(r)
            elif (r.kind == Runner.EMDASH and not stored_agents.is_stored(agent)
                  and agent.slug not in r.observed_projects()):
                inh.missing_repo.append(r)
            elif not may_hold(r, agent):
                inh.cannot_hold.append(r)
            elif serves_refusal(r, agent.slug):
                continue  # another agent's runner, or the agent has its own: not for it
            else:
                inh.runners.append(r)
        out[agent.id] = inh
    return out


def assignment_rows_for(
    agent_id, origin: str, actor: str, defaults: dict, priorities: dict,
    *, requires: frozenset = frozenset(), serves=None, mailbox: str = "",
) -> list:
    """THE ordered runner list for one (agent, source, actor) triple — what the
    availability cascade then walks. Pure: no queries, no clock.

    The ladder is actor rule, then source rule (`actor=""`), then the default
    order; `claim_next_turn` layers pins and session stickiness above it.

    Ranks are renumbered from 0 because the cascade compares them to decide who
    blocks whom; stored ranks are per-rule and would otherwise put two runners at
    rank 0, each apparently blocking the other.

    `requires` is the conversation's runner requirements (`runner_requirements`):
    a runner lacking any of them is dropped BEFORE ranks are renumbered.

    `serves` is the agent (or its slug): a runner that reports it cannot run that agent
    (`cannot_serve`) is dropped the same way, so it neither claims a turn only to
    fail it nor counts as a better-ranked blocker. Empty: not asked. `mailbox` is the
    Google mailbox an email turn came from (`mail_reading.mailbox_of`): a runner that
    reports it cannot read it is dropped the same way.

    A directed-only box (`Runner.directed_only`) is always dropped, after the
    strict truncation: it takes no routed work, so a strict rule naming only it
    leaves the turn waiting, visibly.
    """
    return list(enumerate(r for r, _rung in labelled_assignment_rows(
        agent_id, origin, actor, defaults, priorities, requires=requires, serves=serves, mailbox=mailbox)))


#: Which rung of the ladder put a runner in an agent's composed list.
RUNG_PERSON, RUNG_SOURCE, RUNG_DEFAULT = "person", "source", "default"


def labelled_assignment_rows(
    agent_id, origin: str, actor: str, defaults: dict, priorities: dict,
    *, requires: frozenset = frozenset(), serves=None, mailbox: str = "",
) -> list:
    """`assignment_rows_for` with each runner's rung — `RUNG_PERSON` (the actor
    rule), `RUNG_SOURCE` (the source rule) or `RUNG_DEFAULT` (the default order,
    the agent's own or the one it follows) — as [(runner, rung)] in cascade order.
    The one implementation of the ladder: the claim reads it through
    `assignment_rows_for`, a route preview reads the rungs too."""
    base = defaults.get(agent_id) or []
    exact = priorities.get((agent_id, origin, actor)) if actor else None
    anyone = priorities.get((agent_id, origin, ""))
    ladder = [(rule, rung) for rule, rung in ((exact, RUNG_PERSON), (anyone, RUNG_SOURCE)) if rule]
    if not ladder:
        out = [(r, RUNG_DEFAULT) for _rank, r in base]
    else:
        seen: set = set()
        out = []
        truncated = False
        for rule, rung in ladder:
            for row in rule:  # already rank-ordered by load_assignment_rows
                if row.runner_id not in seen:
                    seen.add(row.runner_id)
                    out.append((row.runner, rung))
            # "These runners or nothing": the turn waits rather than degrading.
            # Everything below this rung is absent from the list, so the
            # wedged-runner grace has nobody to promote — which is what makes "and
            # nowhere else" actually hold. Appending the default order regardless
            # would hand the work straight back to the runners the rule exists to
            # exclude.
            if rule[0].strict:
                truncated = True
                break
        if not truncated:
            out += [(r, RUNG_DEFAULT) for _rank, r in base if r.id not in seen]
    if requires:
        # A requirement is a FLOOR, applied to the composed list so a runner that
        # lacks it neither claims nor counts as a better-ranked blocker, and the
        # grace has nobody below the floor to promote. Applied
        # AFTER the strict truncation, so a strict rule whose runners all lack the
        # flag leaves an empty list — the turn waits, it does not fall through.
        out = [(r, g) for r, g in out if rr.runner_satisfies(r, requires)]
    out = [(r, g) for r, g in out if not r.directed_only()]
    if serves:
        # The same FLOOR, after the strict truncation for the same reason: a strict
        # rule whose every box reports it cannot run the agent leaves an empty list,
        # and the turn waits (visibly: `unclaimable_queued_turns`), never falls
        # through to boxes the rule exists to exclude.
        out = [(r, g) for r, g in out if not cannot_serve(r, serves)]
    if mailbox:
        out = [(r, g) for r, g in out if not mail_reading.cannot_read(r, mailbox)]
    return out


def kind_allows(runner: Runner, routing: str) -> bool:
    if routing == Turn.LOCAL_ONLY:
        return runner.kind in (Runner.EMDASH, Runner.REMOTE)
    if routing == Turn.CLOUD_ONLY:
        return runner.kind == Runner.CLOUD
    return True


def runs_jobs(runner: Runner) -> bool:
    """Whether this box can run a plain job: a cloud box that SAID so (`capabilities.jobs`
    is exactly True) and is not set up for sensitive data. An older box reports nothing,
    so it is read as unable; a truthy-but-not-True value is not a yes either."""
    from apps.harness import runner_requirements as rr  # noqa: PLC0415 — as the claim's own import

    return (runner.kind == Runner.CLOUD
            and (runner.capabilities or {}).get("jobs") is True
            and rr.SENSITIVE_DATA not in rr.in_force(runner))


#: A job whose files are a stored agent's draft, not a GitHub repository's: its `job_repo` is
#: this and the revision's id. Only `agent_definitions.checks` queues one.
DEFINITION_JOB_PREFIX = "canopy:"


def runs_definition_checks(runner: Runner) -> bool:
    """Whether this box runs the tests of a stored agent's draft: one that runs jobs and
    said it can fetch a draft (`capabilities.definition_checks`). An older box would look for a
    repository by that name."""
    return runs_jobs(runner) and (runner.capabilities or {}).get("definition_checks") is True


def reads_job_owners(runner: Runner) -> bool:
    """Whether this box reads a job's repo as `owner/name` (`capabilities.job_repo_owner`). An
    older box takes only a bare name, and looks for it in one fixed organisation."""
    return runs_jobs(runner) and (runner.capabilities or {}).get("job_repo_owner") is True


def is_job_gated(turn: Turn) -> bool:
    """Whether only a box that runs jobs may take this turn: a job, or any `cloud_only`
    turn (whose box must read the new fields to be trusted with it)."""
    return bool(turn.job) or turn.routing == Turn.CLOUD_ONLY


def job_refusal(runner: Runner, turn: Turn) -> str | None:
    """Why `runner` may never take `turn` because of what it is, or None.

    A job turn (and any `cloud_only` turn) has an EMPTY prompt that an older box would
    hand to a model; so it reaches only a cloud box that reports `jobs`. Asked above the
    pin and the session binding, like `profile_q`: a pin is a placement, never a way
    past what the box can do. Not about load — `holds_a_job` is."""
    if not is_job_gated(turn):
        return None
    if turn.chat_session_id or turn.project:
        # A conversation or a repo's turn is never a job; the database refuses one too.
        return "a job belongs to an agent's schedule, not to a conversation or a repo"
    if not runs_jobs(runner):
        return "only a cloud machine set up to run jobs takes a job"
    if turn.job_repo.startswith(DEFINITION_JOB_PREFIX) and not runs_definition_checks(runner):
        return "this machine's runner is too old to test a stored agent's definition"
    if "/" in turn.job_repo and not reads_job_owners(runner):
        return "this machine's runner is too old to fetch a job's repo by its owner and name"
    return None


def project_repo_refusal(runner: Runner, turn: Turn) -> str | None:
    """Why `runner` cannot have the files of the repo `turn` works in, or None (also when it works
    in none: an agent's turn uses its agent's repo). Asked above the pin and the binding, like
    `job_refusal`: a box that would fetch another organisation's repo of that name takes no such turn."""
    session = turn.chat_session if turn.chat_session_id else None
    project = turn.project or (session.project if session is not None and not session.agent_id else "")
    return runner.project_repo_refusal(project)


def holds_a_job(runner: Runner) -> bool:
    """Whether `runner`'s machine is executing a job now. Jobs share one Unix user on the
    box, so the MACHINE takes at most one at a time, whichever of its runners claimed it: a
    second claim would only be refused by the broker, and fail with a review. A runner with
    no `machine_id` ("not known", not "the same machine") answers for itself."""
    held = Q(claimed_by__machine_id=runner.machine_id) if runner.machine_id else Q(claimed_by=runner)
    return Turn.objects.filter(held, status__in=EXECUTING).exclude(job="").exists()


# Rank = availability cascade. A lower
# rank may claim only while every better rank is unavailable — EXCEPT after the
# grace: an online-but-wedged runner (heartbeating, never claiming) must not
# stall an agent's queue forever, so a turn queued past the grace opens to the
# next assigned rank regardless of upstream availability.
CASCADE_GRACE_SECONDS = 60

#: The machines of one fleet are equals: rank says nothing between them, `capacity.Room.order`
#: does. How long the one that should take a turn has to do it before any of them may.
PEER_GRACE_SECONDS = 10
#: The longest a new turn is held off a machine badly short of processors (`capacity.Room.starved`)
#: for a peer that has room or is starting. Past it this machine takes it, however busy.
STARVED_HOLD_SECONDS = 180


def _peers(a: Runner, b: Runner) -> bool:
    """Runners of one tree and owner on two machines of one fleet: interchangeable."""
    return (a.fleet_id is not None and a.pk != b.pk
            and (a.fleet_id, a.fleet_tree_id, a.owner_id) == (b.fleet_id, b.fleet_tree_id, b.owner_id))


def _held_for(runner: Runner, rows: list, turn: Turn, now) -> Runner | None:
    """The runner this turn is left to for now, or None when `runner` may take it. `rows`:
    the runners the work is offered to, best first, `runner` among them.

    A FULL runner holds nothing back: it would not take the turn, so waiting for it only
    parks the turn while a machine with room stands idle. One nearly out of disk leaves it to a
    peer that can take this very turn now (`low_disk.gives_way`), inside the same ten seconds."""
    from . import capacity, low_disk  # noqa: PLC0415 — both read this module

    waited = (now - turn.created_at).total_seconds()
    if waited >= CASCADE_GRACE_SECONDS:
        return spared_for(runner, rows, turn, now)
    mine = next(i for i, r in enumerate(rows) if r.pk == runner.pk)
    for i, r in enumerate(rows):
        peer = _peers(r, runner)
        if i == mine or not (peer or i < mine) or (peer and waited >= PEER_GRACE_SECONDS):
            continue
        if not _comes_first(r) or _yields_to(r, runner):
            continue
        room = capacity.room_of(r)
        if room.full or (peer and low_disk.gives_way(r, rows[mine], turn)):
            continue
        if not peer or room.order(r.name) < capacity.room_of(rows[mine]).order(runner.name):
            return r
    if spared := spared_for(runner, rows, turn, now):
        return spared
    if waited >= PEER_GRACE_SECONDS or not low_disk.low(runner):
        return None
    # Only to a peer that is itself leaving it to nobody: else each would wait for another.
    return next((r for r in rows if _peers(r, runner) and _comes_first(r) and low_disk.gives_way(runner, r, turn)
                 and _held_for(r, rows, turn, now) is None), None)


def unlisted_left(runner: Runner, turn: Turn, project: str, workspace_id, now, *, only=None) -> bool:
    """Whether `runner`, nearly out of disk, leaves repo work that NO runner order routes to another
    machine of its fleet for now: `_held_for`'s rule where there is no list, with the same ten
    seconds. `only`: narrows those machines to the ones that may have it."""
    from . import low_disk  # noqa: PLC0415 — it reads this module

    if (now - turn.created_at).total_seconds() >= PEER_GRACE_SECONDS or not low_disk.low(runner):
        return False
    able = [p for p in low_disk.unlisted_peers(runner, turn, project, workspace_id)
            if low_disk.gives_way(runner, p, turn)]
    return bool(only(able) if only is not None and able else able)


def spared_for(runner: Runner, rows: list, turn: Turn, now) -> Runner | None:
    """The peer a new turn is held for because `runner`'s machine is badly short of processors, or
    None: no peer has room or is starting, or the turn has waited STARVED_HOLD_SECONDS. So a turn
    no other machine can take runs here. Only routed work: a chat that lives here, a pinned turn
    and a thread held here never ask."""
    from . import capacity  # noqa: PLC0415 — capacity reads this module's EXECUTING

    if runner.fleet_id is None or (now - turn.created_at).total_seconds() >= STARVED_HOLD_SECONDS:
        return None
    peers = [r for r in rows if _peers(r, runner)]
    if not peers or not capacity.room_of(next(r for r in rows if r.pk == runner.pk)).starved:
        return None
    for r in peers:
        if _comes_first(r) and not _yields_to(r, runner):
            room = capacity.room_of(r)
            if room.known and room.has:
                return r
    return next((r for r in peers if r.power == Runner.POWER_WAKING and r.wakeable), None)


def _comes_first(better: Runner) -> bool:
    """Whether a better-ranked box holds a turn back: it is available and not leaving. The
    claim gives a leaving box (`RunnerLeave`) only the sessions it keeps, so waiting for it
    would park the turn until the grace. The rows load `leave`, so this asks no query."""
    return better.is_available and getattr(better, "leave", None) is None


def assignment_allows_for_agent(runner: Runner, agent_id, turn: Turn,
                                 defaults: dict, priorities: dict, now) -> bool:
    """False when this runner is not in the agent's list FOR THIS TURN'S SOURCE;
    True when it is and nothing better may take it (`_held_for`), or the turn has
    aged past the grace.

    The list is composed per (agent, origin) — a strict source rule yields a
    single-entry list, so every other runner reads as "not in the list" and the
    grace has nobody to promote.
    """
    rows = assignment_rows_for(
        agent_id, turn.origin, actors.actor_of(turn), defaults, priorities,
        requires=rr.requirements_of(turn), serves=routed_agent(turn, agent_id),
        mailbox=mail_reading.mailbox_of(turn),
    )
    listed = [r for _rank, r in rows]
    return any(r.id == runner.id for r in listed) and _held_for(runner, listed, turn, now) is None


def in_agent_order(runner: Runner, agent_id, turn: Turn, defaults: dict, priorities: dict) -> bool:
    """Whether `runner` is in the agent's list for this turn's source at all, at any rank:
    `assignment_allows_for_agent` without the cascade. A strict source rule still keeps
    every other box out."""
    rows = assignment_rows_for(
        agent_id, turn.origin, actors.actor_of(turn), defaults, priorities,
        requires=rr.requirements_of(turn), serves=routed_agent(turn, agent_id),
        mailbox=mail_reading.mailbox_of(turn),
    )
    return any(r.id == runner.id for _rank, r in rows)


def thread_key_of(turn: Turn) -> str:
    """The conversation an agent turn continues: the key its runner resolves a session by
    (`origin_ref.thread_key`, else an email's Gmail `thread_id`), or "". A chat turn has
    none here: its own session's binding already routes it."""
    if not turn.agent_id or turn.chat_session_id:
        return ""
    ref = turn.origin_ref if isinstance(turn.origin_ref, dict) else {}
    key = ref.get("thread_key") or ref.get("thread_id")
    return key if isinstance(key, str) else ""


def thread_holders(candidates) -> dict:
    """{turn pk: Runner} — for each agent turn that continues a thread, the runner whose
    session already holds that thread (`RunnerBinding.thread_key`, the lookup
    `session_sync.resolve_session` makes). One query for all candidates.

    The thread's conversation lives on that box. Another box taking the turn starts a
    fresh session without it and re-points the binding (`resolve_session` reuses only on
    the same runner), so the conversation splits across machines."""
    keyed = {t.pk: (t.agent_id, k) for t in candidates if (k := thread_key_of(t))}
    if not keyed:
        return {}
    rows = (RunnerBinding.objects.filter(
        thread_key__in={k for _a, k in keyed.values()},
        session__agent_id__in={a for a, _k in keyed.values()}, runner__isnull=False)
        .exclude(session_key="").select_related("runner").order_by("-updated_at")
        .values_list("session__agent_id", "thread_key", "runner"))
    holder_ids: dict = {}
    for agent_id, key, runner_id in rows:
        holder_ids.setdefault((agent_id, key), runner_id)
    found = Runner.objects.in_bulk(set(holder_ids.values())) if holder_ids else {}
    return {pk: found[rid] for pk, ak in keyed.items()
            if (rid := holder_ids.get(ak)) is not None and rid in found}


def thread_affinity(runner: Runner, turn: Turn, holder, defaults: dict, priorities: dict,
                    now) -> bool | None:
    """How the thread's holder (`thread_holders`) decides this claim:

    * True: this box holds the thread and is in the agent's list for the turn's source,
      so it takes the turn whatever its rank (the conversation is here).
    * False: another box holds it, is available, is in the list, and the turn is inside
      the cascade's grace, so this box leaves it to the holder.
    * None: nothing to decide; the ordinary cascade (`assignment_allows`) does.

    The grace bounds it as it bounds the cascade: a holder that is up but never claims
    does not stall the thread."""
    if holder is None:
        return None
    if holder.id == runner.id:
        return True if in_agent_order(runner, turn.agent_id, turn, defaults, priorities) else None
    past_grace = (now - turn.created_at) >= dt.timedelta(seconds=CASCADE_GRACE_SECONDS)
    if not holder.is_available or past_grace:
        return None
    if not in_agent_order(holder, turn.agent_id, turn, defaults, priorities):
        return None
    return False


def _yields_to(better, runner: Runner) -> bool:
    """A better-ranked fleet member behind the deployed code does not block a CURRENT member
    of its own tree and owner: it leaves routed work to it (`fleets.yields_to_current`), so
    counting it as available would hold the turn for the cascade's grace on a box that will
    not take it. Read off the rows already loaded, no query."""
    if runner.fleet_id is None or better.fleet_id != runner.fleet_id or better.pk == runner.pk:
        return False
    if (better.fleet_tree_id, better.owner_id) != (runner.fleet_tree_id, runner.owner_id):
        return False
    from .fleet_replacements import behind  # noqa: PLC0415 — fleet_replacements reaches the fleet stack

    return bool(behind(better)) and not behind(runner)


def routed_agent(turn: Turn, agent_id):
    """The `Agent` `agent_id` — the agent whose list routes `turn` (its own, or its
    chat's) — or None. Read off the rows the claim already select_related, no query;
    `cannot_serve` reads whether it is a stored agent off it."""
    if turn.agent_id and turn.agent_id == agent_id:
        return turn.agent
    if turn.chat_session_id and turn.chat_session.agent_id == agent_id:
        return turn.chat_session.agent
    return None


def routed_slug(turn: Turn, agent_id) -> str:
    """The slug of `agent_id` — the agent whose list routes `turn` (its own, or
    its chat's). Read off the rows the claim already select_related, no query."""
    if turn.agent_id and turn.agent_id == agent_id:
        return turn.agent.slug
    if turn.chat_session_id and turn.chat_session.agent_id == agent_id:
        return turn.chat_session.agent.slug
    return ""


def assignment_allows(runner: Runner, turn: Turn, defaults: dict, priorities: dict, now) -> bool:
    return assignment_allows_for_agent(runner, turn.agent_id, turn, defaults, priorities, now)


def is_repo_turn(turn: Turn) -> bool:
    """A project dispatch: no agent, no chat session. The one turn kind the
    workspace runner order routes."""
    return not turn.agent_id and not turn.chat_session_id and bool(turn.project)


def load_workspace_orders(ws_ids) -> dict:
    """{workspace_id: [runner, …] in rank order} — ENABLED rows only, one query.

    A workspace absent from the result has no order, and its repo turns route as
    they always have (any runner that declares the repo). Filtering disabled rows
    here, once, keeps a disabled runner from claiming or blocking — the same rule
    `load_assignment_rows` applies to an agent's list."""
    out: dict = {}
    ws_ids = {w for w in ws_ids if w}
    if not ws_ids:
        return out
    rows = (
        WorkspaceRunnerOrder.objects.filter(workspace_id__in=ws_ids, enabled=True)
        .select_related("runner", "runner__owner", "runner__leave").prefetch_related("runner__declared_flags")
        .exclude(runner__status=Runner.RETIRED).order_by("rank")
    )
    rows = list(rows)
    prime_machine_runners([row.runner for row in rows])
    _prime_rooms([row.runner for row in rows])
    for row in rows:
        out.setdefault(row.workspace_id, []).append(row.runner)
    return out


def workspace_order(workspace_id: str) -> list:
    """The runners, best first, that serve `workspace_id` by default: its own order, or the
    nearest ancestor's when it has none (`inherited_orders`, for work that has no agent)."""
    chain = _ancestor_chains({workspace_id})[workspace_id]
    orders = load_workspace_orders(chain)
    return next((orders[slug] for slug in chain if orders.get(slug)), [])


def order_for(workspace_id, project: str, orders: dict, *, requires: frozenset,
              sessions: bool = False) -> list | None:
    """THE ordered runner list a workspace's runner order gives one piece of
    repo work — a repo turn or an unbound project chat — or None when that
    workspace has no order. No clock, and no queries of its own beyond what each
    runner caches about its repos.

    Only runners that OFFER the repo in this workspace (`Runner.offers_project_in`,
    when there is one) and meet the work's
    requirements are kept, and ranks are renumbered over what is left — a
    better-ranked runner that could never take this work must not count as a
    blocker for one that can. A directed-only box takes no routed work, so it is
    never in the list (`Runner.directed_only`). `sessions`: the work is a chat
    turn, so only a session-capable box can take it — kept, any other would read
    as an available better rank and hold back the box that can, until the grace."""
    listed = orders.get(workspace_id)
    if not listed:
        return None
    return [r for r in listed
            if not r.directed_only()
            and (not sessions or r.session_capable())
            and (not project or r.offers_project_in(project, workspace_id))
            and rr.runner_satisfies(r, requires)]


def repo_order_for(turn: Turn, orders: dict, *, requires: frozenset | None = None) -> list | None:
    """`order_for` for one repo turn (its own workspace and repo)."""
    reqs = rr.requirements_of(turn) if requires is None else requires
    return order_for(turn.workspace_id, turn.project, orders, requires=reqs)


def _cascade_allows(runner: Runner, rows: list, turn: Turn, now) -> bool:
    """The availability cascade over a workspace order: this runner is listed,
    and nothing better may take the turn — `assignment_allows_for_agent`'s rule
    over an order."""
    return any(r.id == runner.id for r in rows) and _held_for(runner, rows, turn, now) is None


def repo_order_allows(runner: Runner, turn: Turn, orders: dict, now) -> bool:
    """The availability cascade for a repo turn — `assignment_allows_for_agent`
    over the workspace order instead of an agent's list, with the same grace."""
    rows = repo_order_for(turn, orders)
    if rows is None:
        return (runner.offers_project_in(turn.project, turn.workspace_id)
                and not unlisted_left(runner, turn, turn.project, turn.workspace_id, now))
    return _cascade_allows(runner, rows, turn, now)


EXECUTING = [Turn.CLAIMED, Turn.RUNNING, Turn.NEEDS_HUMAN]


def busy_session_ids():
    """Chat sessions with an executing turn. A session serializes like an agent:
    never claim a session that already has an executing turn
    (one_executing_turn_per_session would reject the claim anyway).

    `chat_session__isnull=False` is load-bearing for the same reason as
    the agent lane this once sat beside: executing agent/project turns (chat_session_id NULL) would
    inject a NULL into the IN-list, and every queued SESSION turn would then
    evaluate `id IN (…, NULL)` -> NULL -> get wrongly excluded whenever any
    agent turn is running.
    """
    return Turn.objects.filter(status__in=EXECUTING, chat_session__isnull=False,
                               rides_turn__isnull=True).values("chat_session_id")


def agent_held_session_ids():
    """Chat sessions an executing AGENT or PROJECT turn is running in.

    Such a turn has no `chat_session` (one target only), but its runner records the
    conversation it drives as `canopy_session`, and a reply sent there resumes the
    same Claude session. That reply rides the turn (`may_ride`) or waits until it
    ends, and never runs beside it: a second process resuming a session another
    process still holds ends the first one."""
    return Turn.objects.filter(status__in=EXECUTING, chat_session__isnull=True,
                               canopy_session__isnull=False,
                               rides_turn__isnull=True).values("canopy_session_id")


def _transfers_in_progress():
    """Handoffs whose transfer turn has not started on the target yet: unsettled
    (the source is still packing its work, `handoff.CAPTURE_WAIT`), settled with the
    transfer turn still QUEUED, or parked (`handoff._park`: its transfer turn is made
    when someone writes, `handoff.wake`)."""
    return SessionHandoff.objects.filter(
        Q(settled_at__isnull=True) | Q(turn__status=Turn.QUEUED) | SessionHandoff.parked_q())


def transfer_held_q() -> Q:
    """For a Turn queryset: a turn of a session mid-transfer that is NOT that
    transfer's own turn. Held until the transfer turn is claimed — from then on
    the session's ordinary lane (`busy_session_ids`) holds it — so nothing reaches
    the target box before it has restored the session's work. The claim excludes
    these; `blocking_turn` / `transfer_holding` say so in the status line."""
    moving = _transfers_in_progress()
    return (Q(chat_session_id__in=moving.values("session_id"))
            & ~Q(pk__in=moving.filter(turn__isnull=False).values("turn_id")))


def transfer_holding(turn: Turn) -> SessionHandoff | None:
    """The in-progress transfer this QUEUED turn waits for (`transfer_held_q`), or None."""
    if turn.status != Turn.QUEUED or not turn.chat_session_id:
        return None
    h = (_transfers_in_progress().filter(session_id=turn.chat_session_id)
         .order_by("-created_at").first())
    if h is None or h.turn_id == turn.pk:
        return None
    return h


def delivers_midturn(runner: Runner | None) -> bool:
    """This runner's code delivers a follow-up into a running turn (reported on its
    heartbeat as `midturn`): the laptop runner types it into the live session, the
    cloud runner steers it into the turn's ACP adapter (`cloud_runner.deliver_rider`,
    on an ACP box whose adapter advertises steering). A box that does not report it
    keeps queueing."""
    return runner is not None and bool(int(runner.capabilities.get("midturn") or 0))


def _dialog_up(session_id) -> bool:
    """A parsed dialog (one with options) is on this session's screen. Claude
    Code draws it where the composer would be, so a follow-up typed now bounces
    — it waits for the dialog to be answered, as a person's typing would. An
    option-less notification marker does not count: nothing was parsed to
    produce it (the composer's own rule, `menuBlocksComposer`)."""
    menu = (RunnerBinding.objects.filter(session_id=session_id)
            .values_list("pending_question", flat=True).first())
    return bool(isinstance(menu, dict) and menu.get("options"))


#: `origin_ref` flag on a follow-up whose mid-turn delivery failed: it waits for
#: the running turn to end, rather than ride again.
MIDTURN_FAILED = "midturn_failed"


def ridden_conversation(holder: Turn):
    """The id of the conversation a follow-up is delivered into while `holder` runs,
    or None. An agent or project turn's is its `canopy_session`, and only on a cloud
    box: that box delivers a rider into the running process or hands it back, and
    never starts one for it. A laptop follows no agent turn it has started, so there
    a rider would be typed or created as an ordinary send."""
    if holder.chat_session_id is not None:
        return holder.chat_session_id
    runner = holder.claimed_by
    return holder.canopy_session_id if runner is not None and runner.kind == Runner.CLOUD else None


def may_ride(turn: Turn, holder: Turn) -> bool:
    """Can queued `turn` be delivered INTO `holder`, its conversation's running
    turn, instead of waiting for it to end?

    The one rule both `claim_next_turn` and `blocking_turn` ask, so "queued
    behind" and "not claimable" still cannot disagree. Only full-profile turns
    on both sides: a confined turn runs in its own `cx-` session, so it has no
    business in the owner's, and the owner's has none in a caller's. A dispatched
    turn's authority came with its dispatch, so it also takes only a message whose
    sender gains none by it (`rider_standing.may_join`).
    """
    from . import rider_standing  # noqa: PLC0415 — cycle: rider_standing -> turn_asker -> routing -> this

    return (turn.chat_session_id is not None
            and not (turn.origin_ref or {}).get(MIDTURN_FAILED)
            and ridden_conversation(holder) == turn.chat_session_id
            and holder.status in (Turn.CLAIMED, Turn.RUNNING)
            and holder.rides_turn_id is None
            and not turn.capability and not holder.capability
            and turn.pinned_runner_id in (None, holder.claimed_by_id)
            and holder.claimed_by_id is not None
            and delivers_midturn(holder.claimed_by)
            and not _dialog_up(turn.chat_session_id)
            and (holder.chat_session_id is not None or rider_standing.may_join(turn, holder)))


def ridable_sessions(runner: Runner) -> dict:
    """{chat session id: running turn id} for conversations this runner is
    running now and can deliver a follow-up into (`may_ride`, holder-side)."""
    if not delivers_midturn(runner):
        return {}
    running = Turn.objects.filter(status__in=[Turn.CLAIMED, Turn.RUNNING], claimed_by=runner,
                                  rides_turn__isnull=True, capability="")
    held = dict(running.filter(chat_session__isnull=False).values_list("chat_session_id", "pk"))
    if runner.kind == Runner.CLOUD:   # `ridden_conversation`
        # A chat turn in the same conversation, on any box, is the one a follow-up rides or waits for;
        # with two dispatched turns in it there is no one turn to ride, and it waits for both.
        mine = dict(running.filter(chat_session__isnull=True, canopy_session__isnull=False)
                    .exclude(canopy_session_id__in=busy_session_ids()).values_list("canopy_session_id", "pk"))
        shared = set(agent_held_session_ids().filter(canopy_session_id__in=list(mine)).order_by()
                     .annotate(n=Count("pk")).filter(n__gt=1).values_list("canopy_session_id", flat=True))
        held |= {sid: pk for sid, pk in mine.items() if sid not in shared}
    return {sid: pk for sid, pk in held.items() if not _dialog_up(sid)}


def blocking_turn(turn: Turn) -> Turn | None:
    """The turn this QUEUED turn is waiting behind, or None.

    The questions `claim_next_turn` answers with `busy_session_ids` and
    `transfer_held_q`, asked of one turn — so "queued behind" in the status line
    and "not claimable" in the claim cannot drift apart (`tests/test_turn_status.py`
    pins the two together). That is the turn executing in its session (the one a
    person can see: "the previous message in this thread"), or a transfer's turn
    still waiting to start. A transfer whose turn does not exist yet (its source is
    still packing) holds it too; `transfer_holding` names that one. An AGENT is
    never what a turn waits behind: any number of an agent's turns run at once, but
    for one that continues a mail thread while another turn works on it.
    """
    if turn.status != Turn.QUEUED:
        return None
    moving = transfer_holding(turn)
    if moving is not None and moving.turn_id:
        return Turn.objects.select_related("claimed_by").filter(pk=moving.turn_id).first()
    executing = Turn.objects.filter(status__in=EXECUTING).select_related("claimed_by")
    if turn.chat_session_id:
        held = executing.filter(chat_session_id=turn.chat_session_id,
                                rides_turn__isnull=True).first()
        if held is not None:
            # Not blocked when it can be delivered into the running turn: the
            # runner holding it will claim it on its next tick.
            return None if may_ride(turn, held) else held
        # An agent or project turn still running in this conversation
        # (`agent_held_session_ids`).
        held = list(executing.filter(canopy_session_id=turn.chat_session_id, chat_session__isnull=True,
                                     rides_turn__isnull=True))
        if held:
            return None if len(held) == 1 and may_ride(turn, held[0]) else held[0]
    # A turn outside this one's canopy session that runs in the same Claude session (`shared_lane`).
    if (beside := shared_lane.holder_of(turn)) is not None:
        return executing.filter(pk=beside).first()
    return None


def queued_agent_ids() -> set:
    """The agents with queued work: the only ones a box's target needs to name."""
    return set(Turn.objects.filter(status=Turn.QUEUED, agent__isnull=False)
               .values_list("agent_id", flat=True).distinct())


def runner_target_q(runner: Runner, exclude_slugs: list[str] | None = None,
                    *, ignore_serves: bool = False, queued_agents: set | None = None,
                    following: set | None = None) -> Q:
    """Which queued turns this runner can TARGET under directed routing:
    agents via RunnerAssignment (the one source of truth —
    capabilities.agents does not route agent turns), repos via
    capabilities.projects, and sessions (when session-capable) with binding
    STICKINESS — a bound session matches only its binding holder; a bound
    session whose holder is gone matches nobody until the user places it.

    Shared by claim_next_turn and unclaimable_queued_turns so the "can anyone run
    this?" warning can never disagree with what claiming actually does — the same
    class of drift that made REST and the WebSocket show different transcripts.
    The claim path layers routing_q, the pin arm, the availability cascade, and
    the per-candidate refinements on top; this is the coarse target match.

    A directed-only box (`Runner.directed_only`) targets only the sessions bound
    to it; the claim adds the turns pinned to it. Nothing routed reaches it.

    `queued_agents` and `following` are for a caller asking this of many boxes at
    once (`queued_agent_ids`, `agents_following_runners`): read once for the fleet
    rather than once per box. Omitted, each is read here.
    """
    if runner.directed_only():
        return Q(chat_session__isnull=False, chat_session__runner_binding__runner=runner)
    # Both conditions on the SAME assignment row (a single Q, not two ANDed Qs)
    # so they share the join — a disabled row for this runner must not match
    # via some OTHER enabled row on the same agent.
    agent_leg = Q(agent__runner_assignments__runner=runner, agent__runner_assignments__enabled=True)
    # Only agents with queued work can be targeted, so only they need asking.
    if queued_agents is None:
        queued_agents = queued_agent_ids()
    if following is None:
        following = agents_following_runner(runner, among=queued_agents)
    else:
        following = following & queued_agents
    if following:
        agent_leg |= Q(agent_id__in=following)
    if exclude_slugs:
        # Per-agent pause: the runner locally paused these agents; never claim their
        # queued turns (they stay QUEUED, resumed the moment the pause is lifted).
        # Scoped to agents by name and by nature — pausing an agent says nothing
        # about a repo, so project turns keep flowing.
        agent_leg &= ~Q(agent__slug__in=list(exclude_slugs))
    q = agent_leg | Q(project__in=runner.project_names())
    if runner.session_capable():
        # Stickiness: a bound session's turns go to the binding holder ONLY. A
        # bound session whose holder is gone claims NOWHERE until the user places
        # it (chat offers wait/continue). Unbound sessions are open here and
        # refined per-candidate in the claim loop (agent sessions follow the
        # assignment cascade; project sessions `project_session_allows`).
        #
        # Deliberately NOT relaxed to "stale bindings fail over automatically":
        # continuing elsewhere means a FRESH emdash session with
        # none of the conversation's warm context, so it is the user's call, not a
        # timeout's. The stuck-forever case that motivated revisiting this was never
        # really routing — it was the chat banner failing open for a bound runner
        # missing from the fleet list, so the user was never offered the choice.
        # See frontend/src/components/chat/runnerEligibility.ts.
        q = q | (
            Q(chat_session__isnull=False)
            & (
                Q(chat_session__runner_binding__isnull=True)
                | Q(chat_session__runner_binding__runner__isnull=True)
                | Q(chat_session__runner_binding__runner=runner)
            )
        )
    own = None if ignore_serves else _served_agent_slug(runner.serves())
    if own is not None:
        # An agent's runner targets its one agent's turns and chats, nothing else —
        # no repo turns, no agentless chats (`turn_serves_refusal`). `ignore_serves`
        # is the unclaimable report's counterfactual only.
        q &= Q(agent__slug=own) | Q(chat_session__agent__slug=own)
    only = None if ignore_serves else dedicated_agent_slugs(runner)
    if only is not None:
        # Likewise a runner a person dedicated to some agents (`Runner.only_agents`).
        q &= Q(agent__slug__in=only) | Q(chat_session__agent__slug__in=only)
    return q


def runner_tenant_slugs(runner: Runner) -> set[str]:
    """THE tenant a runner may act for: the workspaces of the human who PAIRED
    it, never the Runner.workspace FK.

    One definition, called by every runner-scoped predicate (claim routing and
    `_runner_schedule_qs` both), because if call sites disagree a runner can SEE
    and FIRE a schedule whose turn it can never CLAIM, and the turn sits QUEUED
    forever. One laptop runner deliberately serves a fleet spanning workspaces,
    so scoping by the FK would starve every workspace but its own.

    The FK records where a runner LIVES; `owner` records who it may work FOR.
    `owner` is server-assigned from `request.user` at pairing, so unlike the
    caller-supplied `capabilities` hint it is not attacker-controlled. A NULL
    `owner` fails closed (empty set, so `__in=set()` matches nothing): an orphaned
    runner has no identity to derive a tenant from, and inferring one from the FK
    would be an escalation.

    Only the workspaces where that human may RUN work (`AGENT_WORK`, editor and
    above): a box claims other people's prompts, so a VIEWER's box serves nothing
    there.

    And only the workspaces the box is ENROLLED in, or that sit below one it is
    enrolled in (`RunnerEnrollment`, `covered_slugs`): the owner's memberships say
    where a box MAY work, enrollment says where it DOES. Without it, owning a
    separate tree (a family workspace) would put every Dimagi box on that tree's
    repo turns and unbound chats, and back. The two INTERSECT: enrollment never
    grants more than membership, and a demoted or departed owner's box stops
    serving at once, enrolled or not.
    """
    return runner_tenant_slugs_of([runner])[runner.pk]


def runner_tenant_slugs_of(runners) -> dict:
    """`runner_tenant_slugs` for many runners at once, {runner pk: slugs}: every
    owner's roles in one read (`wsvc.member_roles_of`) and every enrollment's
    subtree in one walk, so a fleet listing does not pay a membership walk and
    a tree walk per box. Pass runners with `prefetch_related("enrollments")` to
    read their enrollments without a query each."""
    runners = list(runners)
    out: dict = {r.pk: set() for r in runners}
    owned = [r for r in runners if r.owner_id]
    if not owned:
        return out
    enrolled = {r.pk: enrolled_slugs(r) for r in owned}
    below = wsvc.descendant_map(set().union(*enrolled.values()), teams=True)
    roles = wsvc.member_roles_of({r.owner for r in owned})
    for r in owned:
        covered = set(enrolled[r.pk]).union(*(below[s] for s in enrolled[r.pk]))
        mine = roles[r.owner_id]
        out[r.pk] = {s for s in covered if perms.role_allows(mine.get(s), perms.AGENT_WORK)}
    return out


def covered_slugs(runner: Runner) -> set[str]:
    """The workspaces this runner's enrollments REACH: each enrolled workspace
    and every workspace below it in the tree. So a division created under
    `dimagi` after the box enrolled there is served with no re-enrolling, while a separate ROOT (`marshellis`) is never below
    anything the Dimagi boxes are enrolled in, and stays unserved. Coverage is
    still intersected with the owner's `agent.work` in `runner_tenant_slugs`,
    workspace by workspace: reaching a division does not make its owner an
    editor there."""
    enrolled = enrolled_slugs(runner)
    if not enrolled:
        return set()
    return enrolled | wsvc.descendant_slugs(enrolled, teams=True)


def enrolled_slugs(runner: Runner) -> set[str]:
    """The workspaces this runner has opted in to serving (`RunnerEnrollment`),
    regardless of whether its owner may still work there — `runner_tenant_slugs`
    is the eligibility answer. Reads a `prefetch_related("enrollments")` when the
    caller made one, so a fleet-wide listing costs one query, not one per box."""
    cache = getattr(runner, "_prefetched_objects_cache", {})
    if "enrollments" in cache:
        return {e.workspace_id for e in cache["enrollments"]}

    return set(RunnerEnrollment.objects.filter(runner_id=runner.pk)
               .values_list("workspace_id", flat=True))


def turn_workspace_q(slugs) -> Q:
    """Turns whose workspace is one of `slugs`, each target kind by its own
    workspace source — agent turns by the agent's, session turns by the chat's,
    repo turns by their own — split for the NULL-join reason `agent_tenant_q`
    gives. Matches nothing when `slugs` is empty. Used by the workspace hold (the
    claim refuses these) and the workspace stop (it cancels these)."""
    slugs = set(slugs)
    if not slugs:
        return Q(pk__in=[])
    return (
        (Q(agent__isnull=False) & Q(agent__workspace_id__in=slugs))
        | (Q(agent__isnull=True) & Q(chat_session__isnull=True) & Q(workspace_id__in=slugs))
        | (Q(chat_session__isnull=False) & Q(chat_session__workspace_id__in=slugs))
    )


def agent_tenant_q(ws_slugs, *, prefix: str = "agent") -> Q:
    """THE tenancy predicate for a row that derives its tenant from an Agent
    (a `Turn.agent`, an `AgentSchedule.agent`).

    There is NO null-workspace escape hatch, and there is nowhere left to put
    one: `Agent.workspace` is NOT NULL. An ALLOW-on-NULL leg
    (`Q(...__workspace_id__isnull=True)`) would make a workspace-less agent
    claimable and its schedules readable by every tenant.

    Callers must pass a slug set from `runner_tenant_slugs` (runner-scoped) or
    from the caller's own memberships (user-scoped) — this function deliberately
    does not compute it, so it can serve both.

    Note the `prefix` traversal is only ever valid on rows KNOWN to have an
    agent. `agent__workspace_id` traverses a nullable FK, so on a project or
    session turn (`agent_id IS NULL`) the LEFT JOIN yields NULL and any
    `isnull=True` leg would match unconditionally — the second, independent
    reason an isnull leg would leak. Every caller therefore ANDs this with
    `Q(agent__isnull=False)`.
    """
    return Q(**{f"{prefix}__workspace_id__in": ws_slugs})


#: The profile-enforcement version a runner must REPORT to be given a restricted
#: turn. 1 = the runner opens a caller's turn in its own `cx-` session with its
#: profile written first, AND the installed canopy guard confines that session.
#: 3 = runners report the installed GUARD's version, and 3 is the
#: guard that checks writes against `write_paths`. A runner on older code reports
#: 1 or 2 whatever its guard, so it stops getting caller turns until it updates —
#: fail closed, rather than trusting a guard that lets a caller overwrite the script
#: its bash allowlist runs.
#: 5 = the guard that reads a command to its end, as bash does. An older one is given no confined turn.
PROFILES_VERSION = 5


#: The caller-envelope version a runner's code must REPORT (`envelope`) to be
#: given a restricted turn. 2 = it reads `profile: "confined"` (the
#: envelope's VERSION 2 word for what was "restricted"). A runner on older code
#: tests `profile == "restricted"` and would run a confined turn in the FULL
#: profile, so it gets no caller turns until it updates — fail closed.
ENVELOPE_VERSION = 2


def profile_q(runner) -> Q:
    """Restricted turns only for a runner that can confine them.

    A caller's turn (`Turn.capability` set) claimed by a runner that cannot
    enforce that profile would run in the agent's FULL profile —
    the exact outcome the declared interface exists to prevent, and silently.
    So a runner that has not reported `profiles` (an older laptop runner, the
    cloud runner today) never sees one. Deliberately NOT bypassable by a pin:
    a pin is a placement, never a way past a security property.
    """
    # Per CLI (`harness.clis`): admitted here when ANY CLI on the box confines;
    # `clis.choose` then keeps the turn to one that does.
    if any(clis.confines(r) for r in clis.reported(runner).values()):
        return Q()
    return Q(capability="")


def seed_assignments_from_capabilities(
    agent_model=None, runner_model=None, assignment_model=None
) -> int:
    """One-time bridge from the old two-sided routing config (runner
    capabilities.agents ∩ agent.runner_preference kind order) into explicit
    RunnerAssignment rows. Idempotent: skips (agent, runner) pairs that already
    have a row. Returns rows created. Used by the seed data migration.

    Takes the model classes so the migration can pass its HISTORICAL models and
    the test can pass nothing and get the live ones — same rule for both, which
    is the pattern `canopy_sessions.staleness.archive_stale_sessions` already
    follows.

    This is not stylistic. Reading live models from a data migration means the
    query names every column the model has TODAY against the schema as it stood
    at that migration, so the next field added to `Runner` breaks `migrate` from
    zero — every fresh dev DB and the whole CI suite, in a file nobody touched.
    Adding a new `Runner` column such as `code_sha` is exactly what trips it.
    """
    from apps.agents import models as agent_models
    from apps.harness import models as harness_models

    agent_cls = agent_model or agent_models.Agent
    runner_cls = runner_model or harness_models.Runner
    assignment_cls = assignment_model or harness_models.RunnerAssignment

    created = 0
    # "retired" by VALUE, not Runner.RETIRED: a historical model carries fields,
    # not the class constants the live model defines.
    runners = list(runner_cls.objects.exclude(status="retired"))
    for agent in agent_cls.objects.all():
        matched = [r for r in runners if agent.slug in (r.capabilities.get("agents") or [])]
        pref = agent.runner_preference or []

        def sort_key(r):
            kind_rank = pref.index(r.kind) if r.kind in pref else len(pref)
            return (kind_rank, r.name)

        existing = set(
            assignment_cls.objects.filter(agent=agent).values_list("runner_id", flat=True)
        )
        next_rank = assignment_cls.objects.filter(agent=agent).count()
        for r in sorted(matched, key=sort_key):
            if r.id in existing:
                continue
            assignment_cls.objects.create(agent=agent, runner=r, rank=next_rank)
            next_rank += 1
            created += 1
    return created

"""`/api/workspaces/{team}/team`: one team as its members see it, and the accounts lent to it.

    GET    /api/workspaces/{team}/team                         its people, agents, machines, lent accounts
    POST   /api/workspaces/{team}/team/google/lend             lend it a Google account (sign-in on a runner)
    GET    /api/workspaces/{team}/team/google/lend/{mint_id}   how that sign-in is going
    DELETE /api/workspaces/{team}/team/lent/{id}               withdraw a lent account

A team (`apps/workspaces/teams.py`) is closed: a non-member gets 404 on every one of these,
the parent workspace's owners included. Lending is `credentials/team_lending.py`.
"""
from __future__ import annotations

import uuid

from django.http import HttpRequest
from ninja import Router, Status
from ninja.errors import HttpError

from apps.api.auth import session_auth
from apps.api.errors import refusals
from apps.api.route_gates import gate
from apps.events import audit
from apps.workspaces import permissions as perms
from apps.workspaces import services as wsvc
from apps.workspaces.gates import membership_or_404, require

from .credentials import google_mint, team_lending
from .credentials.oauth_api import mint_out, mint_problem
from .schemas import GoogleMintOut
from .schemas.credentials import (
    TeamAgentOut,
    TeamLendIn,
    TeamLentCredentialOut,
    TeamMachineOut,
    TeamPageOut,
    TeamPersonOut,
)

router = Router(auth=session_auth, tags=["workspaces"])


def _team_membership(user, slug: str, permission: str | None = None):
    m = require(user, slug, permission) if permission else membership_or_404(user, slug)
    if not m.workspace.is_team:
        raise HttpError(422, "this is a workspace, not a team")
    return m


def _lent_out(entry, user) -> TeamLentCredentialOut:
    return TeamLentCredentialOut(**team_lending.describe(entry), can_withdraw=team_lending.may_withdraw(entry, user))


def _machines(agents) -> list[TeamMachineOut]:
    """Each runner the team's agents run on (their own order, else the one they inherit), with the
    agents it can take; a box that can never run one is left out for it."""
    from apps.harness.routing_orders import (  # noqa: PLC0415 — harness imports agents
        agents_with_own_order,
        inherited_orders,
        runner_tenant_slugs_of,
    )
    from apps.harness.routing_serving import why_cannot_run  # noqa: PLC0415 — harness imports agents

    from .access import Standings  # noqa: PLC0415 — access is heavy and only for this read

    ids = [a.pk for a in agents]
    own = agents_with_own_order(ids)
    inherited = inherited_orders(ids)
    order: dict = {}
    for agent in agents:
        if agent.pk in own:
            runners = [a.runner for a in agent.runner_assignments.filter(source="", enabled=True)
                       .select_related("runner", "runner__owner").order_by("rank")]
        else:
            inh = inherited.get(agent.pk)
            runners = list(inh.runners) if inh is not None else []
        order[agent.pk] = runners
    every = {r.pk: r for rs in order.values() for r in rs}
    tenants = runner_tenant_slugs_of(list(every.values()))
    standings = Standings({r.owner for r in every.values() if r.owner_id}, agents)
    out: dict = {}
    for agent in agents:
        for r in order[agent.pk]:
            if why_cannot_run(r, agent, tenants=tenants[r.pk], standings=standings):
                continue
            row = out.setdefault(r.pk, TeamMachineOut(
                name=r.name, kind=r.kind, online=r.live_status == r.ONLINE,
                owner_name=(r.owner.get_full_name() or r.owner.email) if r.owner_id else ""))
            row.agents.append(agent.slug)
    return sorted(out.values(), key=lambda m: m.name)


@router.get("/{slug}/team", response=TeamPageOut,
            summary="A team you are in: its people, agents, machines and lent accounts")
@gate("member")  # a team member only: membership_or_404 refuses everyone else, the parent's owners included
def get_team(request: HttpRequest, slug: str) -> TeamPageOut:
    """Who is in the team (people and agents, with their roles), the machines its agents run on,
    and the accounts lent to it — never a credential's value, which nobody in canopy can read."""
    m = _team_membership(request.user, slug)
    team = m.workspace
    rows = wsvc.effective_memberships(team)
    agent_of = wsvc.agent_slugs_of([r.user_id for r in rows])
    agents = team_lending.team_agents(team)
    by_slug = {a.slug: a for a in agents}
    people, agent_rows = [], []
    for r in rows:
        if r.user_id in agent_of:
            a = by_slug.get(agent_of[r.user_id])
            agent_rows.append(TeamAgentOut(slug=agent_of[r.user_id], name=a.name if a else agent_of[r.user_id],
                                           role=r.role, email=(a.email or "") if a else ""))
        else:
            people.append(TeamPersonOut(user_id=r.user_id, email=r.user.email, name=r.user.get_full_name().strip(),
                                        role=r.role))
    seated = {a.slug for a in agent_rows}
    # An agent that lives in the team is in it even without a seat (it acts under its own login's seat).
    agent_rows += [TeamAgentOut(slug=a.slug, name=a.name, role="", email=a.email or "")
                   for a in agents if a.slug not in seated]
    return TeamPageOut(
        slug=team.slug, name=team.display_name, workspace=team.parent_id or "", role=m.role,
        can_manage=perms.role_allows(m.role, perms.MEMBERS_MANAGE),
        people=sorted(people, key=lambda p: p.email), agents=sorted(agent_rows, key=lambda a: a.slug),
        machines=_machines(agents),
        lent=[_lent_out(e, request.user) for e in team_lending.entries(team)])


@router.post("/{slug}/team/google/lend", response={200: GoogleMintOut, **refusals(422)},
             summary="Lend my own Google account, or an agent's I own, to every agent in this team")
# the token is exchanged and sealed on a runner to the machines that may hold it; this starts the sign-in
@gate("members.manage", kind="action")
def lend_team_google(request: HttpRequest, slug: str, payload: TeamLendIn) -> GoogleMintOut:
    """For an owner or admin of the team. `account` is your own Google account, or the Google
    account of an agent you own (403 `not_the_lenders_owner` otherwise); `services` defaults to
    `["gmail"]`. Every agent in the team can then use it, including agents added later, until you or
    a team admin withdraw it; it is sealed only to the cloud runners that run the team's agents and
    runners of your own, and nobody in canopy can read it, you included. Poll
    `GET …/team/google/lend/{id}` until `authorize_url` is set, open it with a top-level navigation
    and sign in as `account`; you come back to the team's page. 409 `no_mint_runner` when no runner
    that may hold it is online."""
    team = _team_membership(request.user, slug, perms.MEMBERS_MANAGE).workspace
    try:
        mint = google_mint.start_team(team, user=request.user, account=payload.account, services=payload.services)
    except google_mint.MintRefused as exc:
        raise mint_problem(exc) from exc
    return mint_out(mint)


@router.get("/{slug}/team/google/lend/{mint_id}", response=GoogleMintOut,
            summary="How lending my Google account to this team is going")
@gate("members.manage")
def get_team_google_lend(request: HttpRequest, slug: str, mint_id: uuid.UUID) -> GoogleMintOut:
    """Your own sign-in only: `status` and, once it ends, `outcome` — never a code or a token."""
    team = _team_membership(request.user, slug, perms.MEMBERS_MANAGE).workspace
    mint = google_mint.get_team(team, mint_id, delegated_by=request.user)
    if mint is None:
        raise HttpError(404, "no such sign-in")
    return mint_out(mint)


@router.delete("/{slug}/team/lent/{int:credential_id}", response={204: None},
               summary="Withdraw an account lent to this team")
@gate("member", setting=True,
      viewer_write="its own lender may withdraw it whatever their role now; anyone else must be a team owner or admin")
def withdraw_team_lent(request: HttpRequest, slug: str, credential_id: int) -> Status:
    """No agent of the team gets it from the next run on. A run already going keeps it until it
    ends, and a machine that opened it may have kept a copy, so revoke it at the provider too (for
    Google, myaccount.google.com/connections), the only true recall."""
    team = _team_membership(request.user, slug).workspace
    entry = team_lending.entries(team).filter(pk=credential_id).first()
    if entry is None:
        raise HttpError(404, "no such lent account")
    if not team_lending.may_withdraw(entry, request.user):
        raise HttpError(403, "only its lender or an owner or admin of the team can withdraw it")
    audit.note_change(scope=f"team-lent-credential:{team.slug}/{entry.name}", workspace=team,
                      before={"name": entry.name, "provider": entry.provider,
                              "lent_by": entry.delegated_by.email if entry.delegated_by_id else ""},
                      after=None, summary=f"withdrew {entry.name} from the team")
    entry.delete()
    return Status(204, None)

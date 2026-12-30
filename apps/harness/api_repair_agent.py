"""`/api/workspaces/{slug}/repair-agent`: which agent looks into an organisation's failed work."""
from __future__ import annotations

from django.db import transaction
from django.http import HttpRequest
from ninja import Router
from ninja.errors import HttpError

from apps.api.auth import session_auth
from apps.api.errors import refusals
from apps.api.never_act_as import refuses_act_as
from apps.api.route_gates import gate
from apps.events import audit
from apps.workspaces import permissions as perms
from apps.workspaces.gates import require

from . import repair_agent
from .schemas import RepairAgentIn, RepairAgentOut

router = Router(auth=session_auth, tags=["workspaces"])


def _choice(agent) -> dict | None:
    return {"slug": agent.slug, "name": agent.display_name} if agent is not None else None


def _a_person(request: HttpRequest) -> bool:
    """As themselves: no agent's login, and no token that speaks for a turn."""
    from apps.contacts import people  # noqa: PLC0415 — contacts imports this app
    from apps.tokens import kinds  # noqa: PLC0415 — as the line above

    return people.is_human_account(request.user) and not kinds.speaks_for_a_turn(request)


@refuses_act_as("only a person who runs the organisation may do this, as themselves")
def _only_a_person(request: HttpRequest) -> None:
    if not _a_person(request):
        raise HttpError(403, "only a person who runs this organisation, as themselves, names the agent for its failures")


def _out(request: HttpRequest, workspace) -> dict:
    organisation = repair_agent.organisation_of(workspace.slug)
    if workspace.is_team:    # closed to the organisation's agent: its owners and admins are told instead
        return {"organisation": organisation, "team": True, "agent": None, "can_set": False, "candidates": []}
    can_set = _a_person(request) and perms.can(request.user, organisation, perms.SESSIONS_OPERATE)
    return {"organisation": organisation, "team": False, "agent": _choice(repair_agent.for_workspace(workspace.slug)),
            "can_set": can_set,
            "candidates": [_choice(a) for a in repair_agent.candidates(organisation)] if can_set else []}


@router.get("/{slug}/repair-agent", response=RepairAgentOut, summary="Which agent looks into failed work here")
@gate("logs.read")
def get_repair_agent(request: HttpRequest, slug: str) -> dict:
    """The agent canopy starts when a turn in this organisation fails, to find the cause and fix it or
    hand it to a person. `agent` null: none is named, so failed work starts nothing. It is set once for
    the whole organisation (`organisation`, its top workspace); `candidates` is who may be named, for
    whoever may set it. Admin and above."""
    return _out(request, require(request.user, slug, perms.LOGS_READ).workspace)


@router.put("/{slug}/repair-agent", response={200: RepairAgentOut, **refusals(403, 404, 422)},
            summary="Name the agent that looks into failed work (an admin, in person)")
@gate("sessions.operate", setting=True)
def set_repair_agent(request: HttpRequest, slug: str, payload: RepairAgentIn) -> dict:
    """Name the `agent` (its slug) that looks into this organisation's failures, or "" for none. An admin of the
    organisation's top workspace, as themselves: an agent's login is refused, so no agent gives itself or another this
    work. It must be an agent of that workspace with its own canopy login. It is started on each new kind of failure
    (at most a few times an hour), is given what the failed work left behind, and gets the organisation's other alerts
    that an agent can work. No agent of another organisation is ever given them."""
    workspace = require(request.user, slug, perms.SESSIONS_OPERATE).workspace
    _only_a_person(request)
    organisation = repair_agent.organisation_of(slug)
    if organisation != slug:
        raise HttpError(422, f"this is set once for the whole organisation, in {organisation}")
    before = repair_agent.for_workspace(slug)
    try:
        with transaction.atomic():
            after = repair_agent.name(workspace, payload.agent.strip(), by=request.user)
    except repair_agent.Refused as exc:
        raise HttpError(422, str(exc)) from exc
    audit.note_change(scope=f"workspace:{slug}/repair_agent", before={"agent": before.slug if before else ""},
                      after={"agent": after.slug if after else ""}, workspace=workspace)
    return _out(request, workspace)

"""`/api/me/start-at-once/`: which of your agents may start work for another while you are talking to them.

The person's own switches for `live_yes`. Turning one on takes their passkey, in a browser, so no agent and no
token can; turning one off takes nothing.
"""
from __future__ import annotations

from datetime import datetime

from django.http import HttpRequest
from django.utils import timezone
from ninja import Field, Router, Schema
from ninja.errors import HttpError

from apps.agents.models import Agent
from apps.api.auth import session_auth
from apps.api.errors import refusals
from apps.api.route_gates import gate
from apps.harness import dispatch_approval
from apps.passkeys import stepup

from .kinds import agent_work_request as kind
from .models import ApprovalRequest, StartAtOnce

router = Router(auth=session_auth, tags=["approvals"])


class StartAtOnceIn(Schema):
    model_config = {"extra": "forbid"}
    #: The agent you talk to, by its slug.
    from_agent: str = Field(..., max_length=100)
    #: The agent it may start work for.
    to_agent: str = Field(..., max_length=100)


class StartAtOnceOut(Schema):
    from_agent: str
    from_name: str
    to_agent: str
    to_name: str
    #: Whether work starts at once for this pair.
    on: bool
    since: datetime | None = None


def _allowed(user, from_agent, to_agent) -> bool:
    return bool(from_agent is not None and to_agent is not None and from_agent.pk != to_agent.pk
                and from_agent.is_admin(user) and dispatch_approval.standing(to_agent, user)[1])


def _out(from_agent, to_agent, row) -> StartAtOnceOut:
    return StartAtOnceOut(from_agent=from_agent.slug, from_name=from_agent.display_name, to_agent=to_agent.slug,
                          to_name=to_agent.display_name, on=row is not None, since=row.created_at if row else None)


@router.get("/", response=list[StartAtOnceOut], summary="Which of your agents may start work for another at once")
@gate("self")
def list_start_at_once(request: HttpRequest) -> list[StartAtOnceOut]:
    """Every pair you turned on, and every pair where one agent has asked you to hand work to the other."""
    rows = {(r.from_agent_id, r.to_agent_id): r for r in StartAtOnce.objects.filter(
        user=request.user, revoked_at__isnull=True)}
    asked = ApprovalRequest.objects.filter(kind=kind.SLUG, for_user=request.user, requested_by_agent__isnull=False)
    asked = set(asked.order_by().values_list("requested_by_agent_id", "params__agent").distinct())
    ids = {pk for key in rows for pk in key} | {pk for pk, _slug in asked}
    agents = Agent.objects.select_related("workspace")
    by_pk = agents.in_bulk(ids)
    by_slug = {a.slug: a for a in agents.filter(slug__in={slug for _pk, slug in asked})}
    pairs = {(by_pk[f], by_pk[t]) for f, t in rows}
    pairs |= {(by_pk[f], by_slug[slug]) for f, slug in asked
              if f in by_pk and slug in by_slug and _allowed(request.user, by_pk[f], by_slug[slug])}
    return [_out(f, t, rows.get((f.pk, t.pk))) for f, t in sorted(pairs, key=lambda p: (p[0].slug, p[1].slug))]


@router.post("/", response={200: StartAtOnceOut, **refusals(422)}, summary="Let one agent start work for another at once")
@gate("self", setting=True, step_up=True)
def turn_on_start_at_once(request: HttpRequest, payload: StartAtOnceIn) -> StartAtOnceOut:
    """Work `from_agent` hands to `to_agent` while you are talking to it in canopy starts without your passkey
    (`create_work_request` says exactly when). In a browser, with your passkey: no token or agent can turn it on. You
    must run `from_agent` and be able to approve work for `to_agent`."""
    stepup.require_a_person(request, "letting an agent start work at once")
    stepup.require_recent_step_up(request)
    found = {a.slug: a for a in Agent.objects.select_related("workspace").filter(
        slug__in=(payload.from_agent, payload.to_agent))}
    from_agent, to_agent = found.get(payload.from_agent), found.get(payload.to_agent)
    if not _allowed(request.user, from_agent, to_agent):
        raise HttpError(422, "that takes two different agents: one you run, and one you can approve work for")
    row, _ = StartAtOnce.objects.get_or_create(user=request.user, from_agent=from_agent, to_agent=to_agent,
                                               revoked_at=None)
    return _out(from_agent, to_agent, row)


@router.post("/off", response={200: StartAtOnceOut, **refusals(404)}, summary="Ask for your passkey again for a pair")
@gate("self", setting=True)
def turn_off_start_at_once(request: HttpRequest, payload: StartAtOnceIn) -> StartAtOnceOut:
    """Work between these two waits for your passkey again, from the next request on. Work already started goes on."""
    row = StartAtOnce.objects.select_related("from_agent", "to_agent").filter(
        user=request.user, from_agent__slug=payload.from_agent, to_agent__slug=payload.to_agent,
        revoked_at__isnull=True).first()
    if row is None:
        raise HttpError(404, "that pair is not on")
    row.revoked_at = timezone.now()
    row.save(update_fields=["revoked_at"])
    return _out(row.from_agent, row.to_agent, None)

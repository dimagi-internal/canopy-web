"""`POST /api/coaching/facts/`: a coach says what it did, for analytics. Ids only.

The fact is born in the coach's own scripts (`docs/architecture/analytics.md`), so the
narrowness is here: a closed kind, closed words and ids, no text field to put a sentence
in, and only from inside a running, unconfined turn of the agent whose login calls. A
fact about a person also needs that person's live review grant, as far as this turn may
use it (`access.review_grantors`, the same rule as reading their sessions), so a turn
cannot file a fact about someone who never enrolled or someone its asker is not.
"""
from __future__ import annotations

import datetime as dt
import re
from typing import Literal

from django.contrib.auth import get_user_model
from django.http import HttpRequest
from ninja import Router, Schema, Status
from ninja.errors import HttpError
from pydantic import ConfigDict, model_validator

from apps.agents.models import Agent
from apps.api.auth import session_auth
from apps.api.errors import refusals
from apps.api.never_act_as import refuses_act_as
from apps.api.route_gates import gate
from apps.contacts.people_schemas import LearningModeIn, MemberLearningModeChangeOut, MemberLearningModeOut
from apps.events import activity
from apps.harness import turn_asker
from apps.workspaces import permissions as perms
from apps.workspaces import services as wsvc
from apps.workspaces.gates import membership_or_404
from apps.workspaces.gates import require as require_role

from . import access, coaching

router = Router(auth=session_auth, tags=["coaching"])

_NOTE_REF = re.compile(r"^n-[0-9a-f]{8}$")
_FINDING_REF = re.compile(r"^f-[0-9a-f]{8}$")


class CoachingFactIn(Schema):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["coaching.note_sent", "coaching.reply", "coaching.finding_routed"]
    ref: str
    person_id: int | None = None
    note_type: Literal["retrospective", "explanatory", "status"] | None = None
    reply: Literal["useful", "wrong", "already_knew", "pause"] | None = None
    finding_type: Literal["knowledge-gap", "session-mistake", "system-defect"] | None = None

    @model_validator(mode="after")
    def _one_shape_per_kind(self):
        # A field another kind uses is refused, not ignored: `finding_routed` naming a
        # person must fail, since a friction pattern has no one in it.
        wants = {"coaching.note_sent": ("person_id", "note_type"),
                 "coaching.reply": ("person_id", "reply"),
                 "coaching.finding_routed": ("finding_type",)}[self.kind]
        for name in ("person_id", "note_type", "reply", "finding_type"):
            given = getattr(self, name) is not None
            if given != (name in wants):
                raise ValueError(f"{self.kind} {'needs' if name in wants else 'takes no'} {name}")
        shape = _FINDING_REF if self.kind == activity.COACHING_FINDING_ROUTED else _NOTE_REF
        if not shape.match(self.ref):
            raise ValueError(f"ref must match {shape.pattern}")
        return self


class CoachingFactOut(Schema):
    recorded: bool


@router.post("/facts/", response={200: CoachingFactOut, **refusals(422)}, summary="Record a coaching fact")
@gate("agent-login", kind="telemetry")  # the per-turn login of a running, unconfined turn; not a stored token
def record_coaching_fact(request: HttpRequest, payload: CoachingFactIn) -> dict:
    """For an agent's own login inside its running turn: a note went out, how a person
    replied, or a friction pattern was recorded. Recording the same fact again changes
    nothing (`recorded` is false). Each `kind` takes its own fields and no others
    (`note_sent`: person_id + note_type; `reply`: person_id + reply; `finding_routed`:
    finding_type) and its own `ref` shape; any other combination is a 422."""
    user = request.user
    turn = turn_asker.serving_turn(user)
    agent = turn_asker.turn_agent(turn) if turn is not None else None
    if agent is None or not agent.is_own_login(user):
        raise HttpError(403, "only an agent's own login, inside its running turn that is "
                             "not confined to a caller, may record a coaching fact")
    meta = {"turn": str(turn.pk)}
    ref = payload.ref
    if payload.kind == activity.COACHING_FINDING_ROUTED:
        meta["finding_type"] = payload.finding_type
    else:
        if not access.review_grantors(user).filter(user_id=payload.person_id).exists():
            raise HttpError(404, f"person {payload.person_id} not found")
        meta["person_id"] = payload.person_id
        if payload.kind == activity.COACHING_NOTE_SENT:
            meta["note_type"] = payload.note_type
        else:
            meta["reply"] = payload.reply
            ref = f"{ref}:{payload.reply}"  # one note can be answered more than one way
    fact = activity.emit(payload.kind, workspace=agent.workspace_id, actor=user, agent=agent,
                         surface="coaching", ref=ref, meta=meta, dedupe=True)
    return {"recorded": fact is not None}


# ---- who coaches: a workspace owner designates agents --------------------------------------------------

class CoachingRoleIn(Schema):
    """Owner-only. The `agent` (its slug) to make a coach. Coaching is an agent's role; no person is one."""

    model_config = ConfigDict(extra="forbid")

    agent: str


class CoachingRoleOut(Schema):
    id: int
    kind: str = "agent"
    slug: str
    name: str
    workspace: str
    created_at: dt.datetime


def _coach_out(role) -> dict:
    return {"id": role.pk, "kind": "agent", "slug": role.agent.slug, "name": role.agent.display_name,
            "workspace": role.workspace_id, "created_at": role.created_at}


@router.get("/workspaces/{slug}/coaches/", response={200: list[CoachingRoleOut], **refusals(404)},
            summary="Who coaches this workspace's people (the coaching program)")
@gate("member")
def list_coaches(request: HttpRequest, slug: str) -> list[dict]:
    """The agents designated to coach this workspace and everything below it: what a person
    agrees to when they opt into coaching. Any member may see who they are."""
    m = membership_or_404(request.user, slug)
    return [_coach_out(r) for r in coaching.roles_in(m.workspace)]


class CoachCandidateOut(Schema):
    slug: str
    name: str
    workspace: str


def coach_candidates(user, ws) -> list[Agent]:
    """The agents `user`, an owner of `ws`, may name as its coach: every agent of `ws`'s tree, and every agent
    `user` owns elsewhere whose own login is already a member of `ws` (a family workspace coached by the
    owner's work agent). Ordered by name. Naming one still reads nobody until a person opts in."""
    tree = wsvc.with_ancestors({ws.slug}) | wsvc.descendant_slugs({ws.slug})
    in_tree = list(Agent.objects.filter(workspace_id__in=tree).select_related("user"))
    owned = [a for a in Agent.objects.filter(owner=user, user__isnull=False).exclude(workspace_id__in=tree)
             .select_related("user")]
    roles = wsvc.member_roles_of([a.user for a in owned]) if owned else {}
    elsewhere = [a for a in owned if ws.slug in roles.get(a.user_id, {})]
    return sorted(in_tree + elsewhere, key=lambda a: (a.display_name or a.slug).lower())


@router.get("/workspaces/{slug}/coach-candidates/", response={200: list[CoachCandidateOut], **refusals(403, 404)},
            summary="The agents an owner may name as this workspace's coach")
@gate("own")
def list_coach_candidates(request: HttpRequest, slug: str) -> list[dict]:
    """Owner-only. Who `POST .../coaches/` accepts: the agents of this workspace's tree, and the agents you own
    elsewhere whose own login is a member here. Agents already coaching are included; the page leaves them out."""
    m = require_role(request.user, slug, perms.OWN)
    return [{"slug": a.slug, "name": a.display_name, "workspace": a.workspace_id}
            for a in coach_candidates(request.user, m.workspace)]


@router.post("/workspaces/{slug}/coaches/", response={200: CoachingRoleOut, **refusals(403, 404, 422)},
             summary="Designate a coach for this workspace and below (owner-only)")
@gate("own", setting=True)
def add_coach(request: HttpRequest, slug: str, payload: CoachingRoleIn) -> dict:
    """Owner-only. Name an `agent` (its slug): one of this workspace's tree, or one you own elsewhere whose own
    login is a member here (`coach-candidates` lists them). It may then read people who opted into coaching and
    are in this workspace or below, read-only, never sensitive sessions (`canopy_sessions.access`, leg 5), only
    inside its own running turns. Nobody is read until they opt in themselves. Designating the same coach again
    is a no-op."""
    m = require_role(request.user, slug, perms.OWN)
    ws = m.workspace
    agent_slug = payload.agent.strip()
    if not agent_slug:
        raise HttpError(422, "name the agent to make a coach (its slug)")
    agent = next((a for a in coach_candidates(request.user, ws) if a.slug == agent_slug), None)
    if agent is None:
        raise HttpError(404, f"no agent {agent_slug!r} may coach here: name one of this workspace's tree, or one "
                             "you own whose login is a member here")
    return _coach_out(coaching.designate(ws, agent=agent, by=request.user))


@router.delete("/workspaces/{slug}/coaches/{role_id}/", response={204: None, **refusals(403, 404)},
               summary="Stop a coach coaching this workspace (owner-only)")
@gate("own", setting=True)
def remove_coach(request: HttpRequest, slug: str, role_id: int):
    """Owner-only. At once: that coach's next read of anyone's sessions through this role is "not found"."""
    m = require_role(request.user, slug, perms.OWN)
    role = next((r for r in coaching.roles_in(m.workspace) if r.pk == role_id), None)
    if role is None:
        raise HttpError(404, "no such coach in this workspace")
    coaching.remove(role, by=request.user)
    return Status(204, None)


# ---- learning mode, for a workspace's owners (apps/contacts/learning_mode.py) -----------------------------------

@refuses_act_as("only a workspace owner may do this, as themselves")
def _owner_as_themself(request: HttpRequest, slug: str):
    """An owner of `slug` (inherited ownership counts), as themselves: never an agent's login, and never a token
    that speaks for a turn (a caller token reads as its asker; it must not change who reads them)."""
    from apps.contacts import people  # noqa: PLC0415 — contacts imports this app
    from apps.tokens import kinds  # noqa: PLC0415 — as the line above

    m = require_role(request.user, slug, perms.OWN)
    if not people.is_human_account(request.user) or kinds.speaks_for_a_turn(request):
        raise HttpError(403, "only a workspace owner, as themselves, may change someone's learning mode")
    return m


@router.get("/workspaces/{slug}/learning-mode/", response={200: list[MemberLearningModeOut], **refusals(403, 404)},
            summary="Who in this workspace is in learning mode (owners)")
@gate("own")
def list_learning_mode(request: HttpRequest, slug: str) -> list[dict]:
    """Owner-only. Every person in this workspace or below, whether they are in learning mode here (their coaches,
    this workspace's owners and admins and the admins of the agents they talk to may read their sessions,
    read-only), where, and who turned it on and when."""
    from apps.contacts import learning_mode  # noqa: PLC0415 — contacts imports this app

    _owner_as_themself(request, slug)
    return learning_mode.members_state(slug)


@router.put("/workspaces/{slug}/learning-mode/{user_id}/",
            response={200: MemberLearningModeChangeOut, **refusals(403, 404, 422)},
            summary="Turn a member's learning mode on or off (owners)")
@gate("own", setting=True)
def set_member_learning_mode(request: HttpRequest, slug: str, user_id: int, payload: LearningModeIn) -> dict:
    """Owner-only, for a person in this workspace or below (a parent for their kids). It acts in every workspace of
    theirs you own, and only there: turning it on never widens what they agreed to anywhere else (refused, 422, when
    their learning consent reaches a workspace you do not own and does not include it yet), and turning it off
    where it reaches further closes it only in yours. The person is told, sees on their settings page that you did
    it, and may turn it off again; so may you. Each change is on their audit."""
    from apps.contacts import learning_mode, people  # noqa: PLC0415 — contacts imports this app

    _owner_as_themself(request, slug)
    member = get_user_model().objects.filter(pk=user_id, is_active=True).first()
    if member is None or not people.is_human_account(member):
        raise HttpError(404, "no such person in this workspace")
    tree = {slug} | wsvc.descendant_slugs({slug})
    if not set(wsvc.user_workspace_slugs(member)) & tree:
        raise HttpError(404, "no such person in this workspace")
    try:
        changed = learning_mode.set_for(member, on=payload.on, owner=request.user, workspace=slug)
    except learning_mode.Refused as e:
        raise HttpError(422, str(e)) from e
    row = next(r for r in learning_mode.members_state(slug) if r["user_id"] == member.pk)
    return {"member": row, "changed": changed}

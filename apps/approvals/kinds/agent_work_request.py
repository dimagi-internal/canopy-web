"""Kind: hand a piece of work to another agent, as the person who asked for it.

The gap it closes: a person asks their agent in one organisation for something that belongs to
their agent in another. The first agent's login cannot see the second at all, so nothing it sends
can carry the person's yes (`harness.dispatch_approval` carries one only where the dispatching
agent's own login reaches the target), and work sent any other way arrives unverified and stops to
ask for a yes already given.

So the person gives it here. Filed only by `POST /api/me/work-requests/` (`api_work_requests.py`)
with the asking agent's turn login, which is where canopy-web works out the person: nothing the
agent sends names them. It is PERSONAL (that one person sees and decides it) and needs their passkey.
The page shows everything the other agent will be told, word for word, and what the yes covers.

Approving starts ONE turn of that agent, as the person's own request (`initiator.APPROVAL`, a
verified assurance), carrying the same record a dispatch's yes does, and managed by the agent that
asked, so it reports back to the conversation it came from. It grants nothing the person does not
hold: they could type the same words to that agent themselves. Their standing is `dispatch_approval.standing`,
asked when it is filed and again when they approve.

A person may let one pair of their agents skip the passkey while they are in the conversation
(`approvals/live_yes.py`); the request is then filed and started in one step, by the same `execute`.
"""
from __future__ import annotations

import uuid

from pydantic import Field

from apps.agents.models import Agent
from apps.common.schemas import StrictModel
from apps.harness import dispatch_approval
from apps.harness import initiator as who
from apps.harness import services as harness
from apps.harness.dispatch_marker import stamp_dispatched
from apps.harness.models import Turn
from apps.harness.session_ownership import MANAGED, Declared

from . import Described, ExecError, Kind, KindError, register, user_by_pk

SLUG = "agent.work_request"
TITLE_MAX, BRIEF_MAX = 160, 12000
#: `ApprovalRequest.via` of one started on the person's words in a live conversation (`approvals.live_yes`).
IN_CONVERSATION_VIA = "conversation"


class Params(StrictModel):
    """Made by the route: `person`, `turn` and `asked_by` are canopy-web's own facts, never the agent's."""

    agent: str
    title: str = Field(min_length=1, max_length=TITLE_MAX)
    covers: str = Field(min_length=1, max_length=dispatch_approval.SCOPE_MAX)
    brief: str = Field(min_length=1, max_length=BRIEF_MAX)
    person: int
    turn: uuid.UUID
    asked_by: str


def target(slug: str, person) -> tuple[Agent, bool]:
    """The agent `person` may hand work to, and whether their yes lets it run `auto`. One answer for an
    agent that does not exist and one their yes does not cover: the asking agent learns of neither."""
    agent = Agent.objects.select_related("workspace").filter(slug=slug).first()
    may_auto, own_yes = dispatch_approval.standing(agent, person) if agent is not None and person else (False, False)
    if not own_yes:
        raise KindError(f"{slug!r} is not an agent {getattr(person, 'email', 'this person')} can approve work for: "
                        "that takes its owner, an admin, or an editor whose line is not manual-only")
    return agent, may_auto


@register
class AgentWorkRequest(Kind):
    slug = SLUG
    label = "Hand work to another agent"
    params_model = Params
    needs = "the person who asked for the work, with a passkey touch made for this request"
    does = ("Starts one turn of the named agent, as the person who asked, with the brief shown in full and "
            "their yes recorded for what it covers. The agent that asked follows it and hears how it ended.")
    step_up = True
    personal = True

    def describe(self, p: Params) -> Described:
        agent, may_auto = target(p.agent, user_by_pk(p.person))
        name = agent.display_name
        return Described(
            workspace=agent.workspace_id,
            title=f"Ask {name} to: {p.title}",
            summary=f"{name} would do this as your own request. Your yes covers: {p.covers}.",
            plan=[f"{name} ({agent.workspace.display_name}) starts work on this, as your own request",
                  f"Your yes covers: {p.covers}. Anything outside it still needs a yes from you",
                  (f"{name} does what it covers without stopping to ask you again" if may_auto else
                   f"{name} still checks with you before anything reaches other people"),
                  f"This is everything {name} is told:\n\n{p.brief}"],
            scopes=[f"agent:{agent.slug}"])

    def approvers(self, p: Params, d: Described) -> list:
        person = user_by_pk(p.person)
        return [person] if person is not None and person.is_active else []

    def recipients(self, p: Params, d: Described) -> list:
        return self.approvers(p, d)

    def may_approve(self, user, p: Params, d: Described) -> bool:
        return bool(getattr(user, "is_authenticated", False) and user.is_active and user.pk == p.person)

    def execute(self, user, p: Params, request) -> dict:
        try:
            agent, may_auto = target(p.agent, user)
        except KindError as exc:
            raise ExecError(str(exc)) from exc
        yes = dispatch_approval.record(user, parent_turn=p.turn, dispatched_by=p.asked_by, scope=p.covers,
                                       auto=may_auto, given=(dispatch_approval.IN_CONVERSATION
                                                             if request.via == IN_CONVERSATION_VIA
                                                             else dispatch_approval.PASSKEY))
        parent = {"turn": Turn.objects.filter(pk=p.turn).first(), "session": request.session}
        once = f"approval-{request.pk}"          # one turn per request, however often it is retried
        turn, _ = harness.enqueue_turn(
            agent=agent, origin="api", idempotency_key=once,
            prompt=dispatch_approval.carry_into(stamp_dispatched(f"# {p.title}\n\n{p.brief}", sender=p.asked_by), yes),
            origin_ref={"trigger": "approval_request", "approval_request": request.pk, "task_title": p.title,
                        "dispatched_by": p.asked_by},
            initiator=who.for_user(user, via=f"approval:{request.key}", assurance=who.APPROVAL),
            requested_turn_mode="auto" if may_auto else "", requested_turn_mode_by=user if may_auto else None,
            parent={k: v for k, v in parent.items() if v is not None},
            ownership=Declared(MANAGED, owner_agent=request.requested_by_agent),
            dispatch_approval=yes)
        return {"agent": agent.slug, "turn": str(turn.pk)}

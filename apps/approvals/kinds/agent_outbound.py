"""Kind: let an agent publish, deploy or send one thing — the yes a manual turn waits for.

In manual mode an outbound action waits for an explicit yes (docs/architecture/access.md § Turn
mode). A verified asker holding `write` gives it in the conversation; anyone else's waits for the
agent's owner or an admin. This kind is how the agent asks THEM, instead of asking the person in
front of it to go and relay the question: the agent files the one action, exactly (what, where),
its owner or an admin gets the normal card, and approving starts one turn of the agent as the
approver whose prompt is rendered here from the same params — the approver's own yes, for that
action and nothing more. Declining runs nothing; the agent reads the outcome with `get_approval`.

The yes goes to the work. When canopy-web proved which conversation asked (`ApprovalRequest.asked_in`), the approver's
turn is that conversation's next one, so the agent already doing the work acts on it, a dispatched child included. It
carries canopy's record of the yes (`dispatch_approval.BUTTON`), which goes no further than that agent and that act.
Otherwise (`_where`) it is a new session, as before.
"""
from __future__ import annotations

from typing import Literal

from django.db import transaction
from pydantic import Field

from apps.agents.models import Agent
from apps.api.errors import ProblemError
from apps.canopy_sessions import access, caller_conversation, send_paths
from apps.canopy_sessions.models import Session
from apps.common.schemas import StrictModel
from apps.harness import dispatch_approval, sensitivity
from apps.harness import initiator as who
from apps.harness import services as harness
from apps.harness.dispatch_marker import stamp_dispatched
from apps.harness.models import Turn
from apps.harness.session_ownership import own

from ..risky import RISKY
from . import Described, Kind, KindError, account_email, register
from .agent_admin import agent_recipients
from .workspace_members import _email

SLUG = "agent.outbound"
ACTIONS = {"publish": "publish", "deploy": "deploy", "send": "send"}


class Params(StrictModel):
    agent: str
    #: What kind of outbound act this is.
    action: Literal["publish", "deploy", "send"]
    #: The one thing, exactly enough to do it from this alone ("the game space-cats, main at abc123").
    what: str = Field(min_length=1, max_length=500)
    #: Where it goes: a site, URL, address or channel ("https://games.example/space-cats").
    target: str = Field(default="", max_length=300)
    #: The agent tells them once it is done.
    asked_by: str = Field(default="", description=(
        "Email of the person who asked, only when they are not the approver: nobody approves their own "
        "request, so leave it out when the agent's owner or admin who will approve is the one who asked."))


def _agent(slug: str) -> Agent:
    agent = Agent.objects.filter(slug=slug).first()
    if agent is None:
        raise KindError(f"there is no agent {slug!r}")
    return agent


def _act(p: Params) -> str:
    return f"{p.action} {p.what.strip()}" + (f" to {p.target.strip()}" if p.target.strip() else "")


@register
class AgentOutbound(Kind):
    slug = SLUG
    label = "Let an agent publish, deploy or send something"
    params_model = Params
    needs = "the agent's owner or one of its admins"
    does = ("Starts one turn of the agent, as the approver, in the conversation that asked when canopy can prove which "
            "that is (else in a new one), told that this one publish, deploy or send "
            "(exactly `what`, to `target`) is approved and to tell `asked_by` once it is done. Nothing "
            "else is approved by it.")

    def describe(self, p: Params) -> Described:
        agent = _agent(p.agent)
        name = agent.display_name
        asked_by = _email(p.asked_by) if p.asked_by.strip() else ""
        act = _act(p)
        plan = [f"{name} may {act}", "This yes covers that one action only"]
        if asked_by:
            plan.append(f"{name} tells {asked_by} once it is done")
        return Described(
            workspace=agent.workspace_id,
            title=f"Let {name} {act}"[:300],
            summary=(f"{name} would {act}" + (f", as {asked_by} asked" if asked_by else "") + "."),
            plan=plan, scopes=[f"agent:{agent.slug}", f"workspace:{agent.workspace_id}"],
            about_email=account_email(asked_by))

    def may_approve(self, user, p: Params, d: Described) -> bool:
        if d.about_email and (user.email or "").lower() == d.about_email:
            return False
        return _agent(p.agent).is_admin(user)

    def own_request(self, p: Params, d: Described, *, to_them: bool = False) -> str:
        if to_them:
            return (f"it names you as the person who asked (asked_by), and nobody approves their own request. "
                    f"Another admin can decide it, or {_agent(p.agent).display_name} can ask again with "
                    "asked_by left out")
        return (f"{d.about_email} is named as asked_by, and nobody approves their own request; leave asked_by "
                "out when the approver is the one who asked")

    def recipients(self, p: Params, d: Described) -> list:
        return agent_recipients(_agent(p.agent), self.approvers(p, d))

    def _where(self, user, p: Params, request, agent):
        """The conversation that asked, when the yes may go into it: proved by the asking turn's login, this agent's,
        open, not sensitive or a caller's, and one the approver may write in themselves. Never for an act whose words
        touch deleting, secrets, access or money (`RISKY`): nothing carries a yes for those."""
        if not (asked_in := request.asked_in) or RISKY.search(_act(p)):
            return None
        session = Session.objects.filter(pk=asked_in, agent=agent).exclude(status=Session.ARCHIVED).first()
        if (session is None or sensitivity.is_sensitive(session) or caller_conversation.is_confined(session)
                or not access.can_write(user, session)):
            return None
        return session

    def execute(self, user, p: Params, request) -> dict:
        agent = _agent(p.agent)
        sender = request.requested_by_agent.slug if request.requested_by_agent_id else agent.slug
        asked_by = _email(p.asked_by) if p.asked_by.strip() else ""
        prompt = (f"{user.email} approved this, as {agent.slug}'s owner or admin (approval request "
                  f"{request.pk}): {_act(p)}. Go ahead with exactly that; this yes covers nothing else.")
        if asked_by:
            prompt += f" Then tell {asked_by} it is done."
        yes = dispatch_approval.record(user, parent_turn="", dispatched_by=sender, scope=_act(p), auto=False,
                                       given=dispatch_approval.BUTTON)
        prompt = dispatch_approval.carry_into(stamp_dispatched(prompt, sender=sender), yes)
        origin_ref = {"trigger": "approval_request", "approval_request": request.pk, "task_title": request.title}
        initiator = who.for_user(user, via=f"approval:{request.key}", assurance=who.APPROVAL)
        once = f"approval-{request.pk}"  # one turn per request, however often it is retried
        if (session := self._where(user, p, request, agent)) is not None:
            try:
                with transaction.atomic():
                    _message, turn = send_paths.send_from(
                        "approved", session=session, text=prompt, user=user, initiator=initiator,
                        runner_requirements=(), chat_surface=False, client_id=once,
                        origin=Turn.ORIGIN_API, origin_ref=origin_ref)
                    dispatch_approval.give(turn, yes)
                return {"agent": agent.slug, "action": p.action, "turn": str(turn.pk), "session": str(session.pk)}
            except (ValueError, PermissionError, ProblemError):
                pass  # it takes no message now (its runner or its agent CLI is gone): a session of its own, below
        turn, _ = harness.enqueue_turn(
            agent=agent, origin="api", idempotency_key=once, prompt=prompt, origin_ref=origin_ref,
            initiator=initiator, ownership=own(agent), dispatch_approval=yes)
        return {"agent": agent.slug, "action": p.action, "turn": str(turn.pk)}

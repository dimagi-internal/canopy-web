"""Kind: let an agent publish, deploy or send one thing — the yes a manual turn waits for.

In manual mode an outbound action waits for an explicit yes (docs/architecture/access.md § Turn
mode). A verified asker holding `write` gives it in the conversation; anyone else's waits for the
agent's owner or an admin. This kind is how the agent asks THEM, instead of asking the person in
front of it to go and relay the question: the agent files the one action, exactly (what, where),
its owner or an admin gets the normal card, and approving starts one turn of the agent as the
approver whose prompt is rendered here from the same params — the approver's own yes, for that
action and nothing more. Declining runs nothing; the agent reads the outcome with `get_approval`.
"""
from __future__ import annotations

from typing import Literal

from pydantic import Field

from apps.agents.models import Agent
from apps.common.schemas import StrictModel
from apps.harness import initiator as who
from apps.harness import services as harness
from apps.harness.dispatch_marker import stamp_dispatched
from apps.harness.session_ownership import own

from . import Described, Kind, KindError, account_email, register, user_by_email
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
    does = ("Starts one turn of the agent, as the approver, told that this one publish, deploy or send "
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
        user = user_by_email(d.about_email)
        if user is None or not _agent(p.agent).is_admin(user):
            return ""
        if to_them:
            return (f"it names you as the person who asked (asked_by), and nobody approves their own request. "
                    f"Another admin can decide it, or {_agent(p.agent).display_name} can ask again with "
                    "asked_by left out")
        return (f"{d.about_email} is named as asked_by, and nobody approves their own request; leave asked_by "
                "out when the approver is the one who asked")

    def recipients(self, p: Params, d: Described) -> list:
        return agent_recipients(_agent(p.agent), self.approvers(p, d))

    def execute(self, user, p: Params, request) -> dict:
        agent = _agent(p.agent)
        sender = request.requested_by_agent.slug if request.requested_by_agent_id else agent.slug
        asked_by = _email(p.asked_by) if p.asked_by.strip() else ""
        prompt = (f"{user.email} approved this, as {agent.slug}'s owner or admin (approval request "
                  f"{request.pk}): {_act(p)}. Go ahead with exactly that; this yes covers nothing else.")
        if asked_by:
            prompt += f" Then tell {asked_by} it is done."
        turn, _ = harness.enqueue_turn(
            agent=agent, origin="api", idempotency_key=f"approval-{request.pk}",
            prompt=stamp_dispatched(prompt, sender=sender),
            origin_ref={"trigger": "approval_request", "approval_request": request.pk,
                        "task_title": request.title},
            initiator=who.for_user(user, via=f"approval:{request.key}", assurance=who.APPROVAL),
            ownership=own(agent))
        return {"agent": agent.slug, "action": p.action, "turn": str(turn.pk)}

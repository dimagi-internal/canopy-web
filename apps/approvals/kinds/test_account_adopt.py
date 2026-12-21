"""Kind: adopt an existing account as an agent's test account.

Filed only by `POST /api/workspaces/{slug}/test-people/adopt` (`apps/approvals/api_test_accounts.py`),
by an agent acting for a workspace admin (or such an admin), for an account the rails allow
(`apps/agents/testpeople.py::check_adoptable`). Approved by an OWNER of the workspace who also
administers the agent, with a passkey touch made for this request, never by an agent's login and
never by the account itself. Approving marks the account a test account; the agent then asks for its
token from a machine that runs it (`canopy test-person token`), which stores it under the agent's
vault key (`apps/agents/credentials/agent_mints.py`). The token is never shown to anyone.
"""
from __future__ import annotations

from django.contrib.auth import get_user_model
from pydantic import Field

from apps.agents import testpeople
from apps.agents.models import Agent
from apps.common.schemas import StrictModel
from apps.events import audit
from apps.workspaces import permissions as perms
from apps.workspaces.models import Workspace

from . import Described, ExecError, Kind, KindError, register
from .agent_aws_role import is_agent_login

SLUG = "workspace.test_account.adopt"


class Params(StrictModel):
    workspace: str
    user_id: int
    agent: str
    vault_name: str = Field(max_length=100)
    expires_in_days: int | None = Field(default=None, ge=1, le=90)


def _parts(p: Params):
    ws = Workspace.objects.filter(slug=p.workspace).first()
    user = get_user_model().objects.filter(pk=p.user_id).first()
    agent = Agent.objects.filter(slug=p.agent).select_related("workspace").first()
    if ws is None or user is None or agent is None:
        raise KindError("the workspace, the account or the agent is gone")
    return ws, user, agent


@register
class TestAccountAdopt(Kind):
    __test__ = False  # not a pytest class, whatever its name

    slug = SLUG
    label = "Adopt an existing account as an agent's test account"
    params_model = Params
    needs = "an owner of the workspace who also administers the agent, with a passkey confirmation"
    does = ("Marks an existing account (on the workspace's own verified domain, holding only a test role, only "
            "here) as the agent's test account: labelled Test, kept out of coaching, learning and analytics, "
            "lapsing unless the agent renews it. The agent then stores a token for it in its own vault, where "
            "nobody sees it. Lapsing or deleting it releases it; the account itself is never deleted.")
    step_up = True
    own_route = True

    def describe(self, p: Params) -> Described:
        ws, user, agent = _parts(p)
        name = agent.name or agent.slug
        days = p.expires_in_days or 30
        return Described(
            workspace=ws.slug,
            title=f"Adopt {user.email} as {name}'s test account in {ws.slug}"[:300],
            summary=(f"{name} asks to drive {user.email} as its test account. Approving lets {name} sign in "
                     f"to canopy as {user.email}, with that account's access and no more."),
            plan=[f"{user.email} (user {user.pk}) is marked a test account of {ws.slug}: labelled Test, sent no "
                  "push notifications, kept out of coaching, learning and analytics; its Google sign-in, its "
                  "invites and its email are unchanged",
                  f"{name} then makes a canopy token for {user.email} and stores it in its own vault as "
                  f"{p.vault_name}; nobody sees it, you included",
                  f"{name} may open browser sessions as {user.email} from that token, use its pages and the "
                  "app chat panel",
                  f"It lapses in {days} days unless {name} renews it; lapsing or deleting it revokes the token "
                  "and takes it out of the vault, and the account stays",
                  "Approving needs your passkey"],
            scopes=[f"workspace:{ws.slug}", f"agent:{agent.slug}", f"user:{user.pk}"],
            about_email=(user.email or "").lower())

    def may_approve(self, user, p: Params, d: Described) -> bool:
        if not getattr(user, "is_authenticated", False) or not getattr(user, "is_active", True):
            return False
        if is_agent_login(user):
            return False
        if d.about_email and (user.email or "").lower() == d.about_email:
            return False
        _ws, _target, agent = _parts(p)
        return perms.can(user, d.workspace, perms.OWN) and agent.is_admin(user)

    def lapsed(self, p: Params) -> str | None:
        try:
            ws, user, agent = _parts(p)
            testpeople.check_adoptable(workspace=ws, user=user, vault_name=p.vault_name, agent=agent)
        except KindError as exc:
            return str(exc)
        except testpeople.Refused as exc:
            return str(exc)
        return None

    def execute(self, user, p: Params, request) -> dict:
        ws, target, agent = _parts(p)
        try:
            tp = testpeople.adopt(workspace=ws, user=target, approver=user, agent=agent,
                                  vault_name=p.vault_name, expires_in_days=p.expires_in_days)
        except testpeople.Refused as exc:
            raise ExecError(f"Nothing was changed: {exc}") from exc
        audit.note_change(scope=f"test-people:{ws.slug}", before={}, after={
            "user": target.pk, "adopted": True, "agent": agent.slug, "vault_name": tp.vault_name,
            "expires_at": tp.expires_at.isoformat()}, workspace=ws,
            summary=f"Adopted {target.email} as {agent.slug}'s test account (approved request {request.key})"[:300])
        return {"user_id": target.pk, "agent": agent.slug, "vault_name": tp.vault_name,
                "expires_at": tp.expires_at.isoformat(),
                "next": f"canopy test-person token --workspace {ws.slug} {target.pk}"}

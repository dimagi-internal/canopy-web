"""Agents most suites start from. The functions that take a fixture's name (`workspace`,
`agent`) are fixture bodies: `agent = pytest.fixture(echo_in_workspace)`."""
from __future__ import annotations

from apps.agents.models import Agent, AgentAdmin
from apps.passkeys.testing import grant_step_up
from apps.workspaces import services as wsvc
from apps.workspaces.models import WorkspaceMembership
from apps.workspaces.testing import a_workspace
from tests.fixtures.accounts import user_with_password


def agent_in(slug: str = "echo", ws=None) -> Agent:
    """A new agent `slug` in `ws` (the default workspace when none is given), with no owner."""
    return Agent.objects.create(slug=slug, name=slug.title(), workspace=ws or a_workspace())


def echo_in_workspace(workspace):
    return agent_in("echo", workspace)


def eva_in_workspace(workspace):
    return agent_in("eva", workspace)


def eva_of_user(ws, user):
    return Agent.objects.create(slug="eva", name="Eva", workspace=ws, owner=user)


def operator_of_agent(agent):
    """Pairs the box; a member of the agent's workspace, and NOT its owner, so a token that
    came back as the operator's would be caught."""
    user = user_with_password("op")
    wsvc.ensure_member(agent.workspace, user, WorkspaceMembership.EDITOR)
    # Trusted with the agent: a box receives the agent's GitHub identity only
    # when its owner is one of the agent's admins (`runner_may_hold_agent`).
    AgentAdmin.objects.create(agent=agent, user=user)
    return user


def put_ace_credentials(client, values):
    grant_step_up(client)  # a browser write needs a passkey step-up (tests/test_agent_credential_stepup.py)
    return client.put("/api/agents/ace/credentials", data={"values": values}, content_type="application/json")

"""A screen opened by an agent's OWN login (`Agent.user`) runs on the agent's own connection.

An agent signs in to canopy-web in a browser like anyone (docs/architecture/access.md § Browser sign-in for an
agent), so a screen's `as: viewer` call could be answered with a second, separate sign-in belonging to that login,
which the agent's runs never see. An agent has one connection instead: the one on its accounts page, used by its
runs, by the screens it opens, and by the agents it is lent to. So for such a viewer:

- the call runs on the agent's own connection (`connection`), with "canopy-web can use this" on as any screen's;
- nothing for screens is granted to the login itself: the start of a grant lands on the page that says where the
  agent's connection is made (`views._allow_page`), and a grant made before this rule is not used.

`agent_for` says when the rule holds. It does not where the agent could hold no connection a screen may use, and
the login is then a viewer like any other: a provider canopy-web can't call on a stored connection
(`Provider.server_calls` off, Google today), or a screen whose workspace uses another workspace's OAuth app than
the agent's. A connection LENT to the agent is not used: its tool classes bind its runs, and a screen's writes
are not held to them.

The one other connection such a login may hold is the test one an admin's switch allows
(`agents/credentials/login_test_key.py`, `Agent.test_vault_key`), used only when the agent has none of its own.

Docs: docs/architecture/vault-connections.md § Screens an agent's login opens.
"""
from __future__ import annotations

from apps.agents.models import Agent

from . import providers, server_key, services
from .models import Connection


def of_login(user) -> Agent | None:
    """The agent whose own login `user` is, or None for a person."""
    if getattr(user, "pk", None) is None:
        return None
    return Agent.objects.select_related("workspace").filter(user_id=user.pk).first()


def agent_for(user, provider: str, workspace: str) -> Agent | None:
    """The agent whose own connection answers `user`'s screens in `workspace`, or None: a person, or
    an agent that could hold no such connection there (module docstring)."""
    if not getattr(providers.CLASSES.get(provider), "server_calls", False):
        return None
    agent = of_login(user)
    if agent is None:
        return None
    try:
        app = services.app_serving(workspace, provider, audience=services.audience_for(provider, "agent"))
    except services.NotConfigured:
        return None
    # An agent connects only with its own workspace's app (`views.connections_start`).
    return agent if app.workspace_id == agent.workspace_id else None


def connection(agent: Agent, provider: str) -> Connection | None:
    """The agent's own connection for its screens, or None when it has none. One that canopy-web may
    not use is still returned: `server_tokens.access` says so, and `refusal` words it."""
    rows = [c for c in (services.connections_for(("agent", agent.pk)).filter(provider=provider)
                        .select_related("app__workspace", "agent__workspace"))
            if c.state == Connection.ACTIVE and not c.expired and services.agent_connection_usable(c)]
    if len(rows) > 1:
        raise services.ConnectionError("ambiguous", f"{agent.name} has more than one {_title(provider)} account "
                                                    f"connected. An admin of {agent.name} can disconnect all but one "
                                                    f"on its accounts page.")
    return rows[0] if rows else None


def refusal(said: services.ConnectionError, agent: Agent, provider: str) -> services.ConnectionError:
    """A refusal about the account, reworded for a screen the agent's login opened: what is missing is on
    the agent, and an admin of it puts it right. The code is kept."""
    title, name = _title(provider), agent.name
    if said.code == "server_use_off" and not server_key.available():
        return said
    if said.code == "not_connected":
        what = f"{name} the agent isn't connected to {title}. An admin of {name} can connect it"
    elif said.code == "server_use_off":
        what = f"canopy-web isn't allowed to use {name}'s {title} connection. An admin of {name} can turn that on"
    else:
        what = f"{name}'s {title} connection has ended. An admin of {name} can connect it again"
    out = services.ConnectionError(said.code, f"{what} on {name}'s accounts page. Pages opened as {name} use the "
                                              f"same connection as its runs.")
    out.connect_again = True
    return out


def _title(provider: str) -> str:
    return getattr(providers.CLASSES.get(provider), "title", provider)

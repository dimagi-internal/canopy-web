"""What an agent is made of, in one place and stated outright.

Agents differ: code on GitHub or kept by canopy, a Gmail mailbox, a canopy-hosted one or
none, secrets or none. A health check that guesses which from the files on a machine calls
a healthy agent broken (a placeholder address, an absent Google token), so canopy-web says
it and `canopy agent doctor` reads it (`GET /api/agents/{slug}/runtime` -> `facts`).
"""
from __future__ import annotations

from . import mailbox
from .credentials.delegations import agent_repo
from .credentials.pat_rotation import CANOPY_PAT_REF
from .models import Agent, AgentCredential

GITHUB, CANOPY, NONE = "github", "canopy", "none"


def code_host(agent: Agent) -> str:
    if agent.is_stored:
        return CANOPY
    return GITHUB if agent.repo_url else NONE


def facts_of(agent: Agent) -> dict:
    box = mailbox.describe(agent)
    return {
        "code_host": code_host(agent),
        "github_repo": "" if agent.is_stored else agent_repo(agent),
        "mail": {"kind": box["kind"], "address": box.get("address", ""), "live": box.get("live")},
        "google_account": agent.google_identity(),
        "canopy_login": AgentCredential.objects.filter(agent=agent, name=CANOPY_PAT_REF).exists(),
        "secrets": list(agent.runtime_secrets or []),
    }

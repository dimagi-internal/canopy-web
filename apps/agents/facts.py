"""What an agent is made of, in one place and stated outright.

Agents differ: code on GitHub or kept by canopy, a Gmail mailbox, a canopy-hosted one or
none, secrets or none. A health check that guesses which from the files on a machine calls
a healthy agent broken (a placeholder address, an absent Google token), so canopy-web says
it and `canopy agent doctor` reads it (`GET /api/agents/{slug}/runtime` -> `facts`).
"""
from __future__ import annotations

from collections.abc import Callable

from apps.contacts import coaching_pass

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


#: {key: what says it of an agent}: the parts of `for_its_check` a feature app answers, registered from its `ready`.
_FROM_FEATURES: dict[str, Callable[[Agent], object]] = {}


def register_for_its_check(key: str, says: Callable[[Agent], object]) -> None:
    _FROM_FEATURES[key] = says


def for_its_check(agent: Agent) -> dict:
    """What the agent's readiness check compares with the files on its machine: the connected tools it can write
    with (against its rails) and the coaching people expect of it (against its coaching settings). For the agent
    itself and its admins: who else sees what an agent is connected to is not this route's to widen."""
    return {"coaching": coaching_pass.of_agent(agent), **{key: says(agent) for key, says in _FROM_FEATURES.items()}}

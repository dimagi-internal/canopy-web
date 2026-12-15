"""A team's address: one address on a hosted domain that reaches every agent in the team.

Mail to it is delivered to each agent's own mailbox exactly as if it had been addressed to
that agent (`agent_mail.deliver`): the same sender checks, the same turn, the same agent-chain
limit. One email that names an agent both directly and through the team address is one copy in
that agent's mailbox (deduped by mailbox and Message-ID), so it wakes the agent once. Mail an
agent of the team sends to the address reaches the team's other agents, never the sender.
The fan-out itself is `inbound._deliver_team`, beside the per-recipient isolation it shares.
docs/architecture/mail.md, docs/architecture/teams.md.
"""
from __future__ import annotations

from collections import Counter

from . import domains
from .models import MailRoute


def _sent_it(route: MailRoute, sender: str) -> bool:
    """Whether `sender` is the agent `route` belongs to: any address the agent has."""
    sender = (sender or "").strip().lower()
    return bool(sender) and (sender == route.address.lower()
                             or any(a["address"] == sender for a in domains.agent_addresses(route.agent)))


def recipients(route: MailRoute, sender: str) -> list[MailRoute]:
    """The agent mailboxes mail from `sender` to team address `route` goes to."""
    return [r for r in domains.team_agent_routes(route) if not _sent_it(r, sender)]


def summary(outcomes: list[str]) -> str:
    """One ledger outcome for the team address: `team:` and how each copy went, e.g. `team:agent=2,duplicate=1`."""
    if not outcomes:
        return "dropped:no-team-agent"
    counts = Counter(o.split(":", 1)[-1] if o.startswith("stored:") else o for o in outcomes)
    return ("team:" + ",".join(f"{k}={n}" for k, n in sorted(counts.items())))[:80]

"""The words for who drives a session to done, and what a create decided.

A leaf: `Turn` carries a declaration to the session its runner makes, and `Session` keeps it,
so both sides import these from here. The RULES (who must declare, who may change it) are
`apps/canopy_sessions/ownership.py`.
"""
from __future__ import annotations

from dataclasses import dataclass

#: An agent started it for its own work: it drives it to done and hears back in the parent.
MANAGED = "managed"
#: Made for a named person to take over.
HANDOFF = "handoff"
#: Work canopy itself started (a schedule, a trigger, an investigation): the agent running it
#: drives it, and there is no parent to report to. Never something a caller may ask for.
OWN = "own"
#: What a caller may declare.
ASKABLE = (MANAGED, HANDOFF)


@dataclass(frozen=True)
class Declared:
    """The ownership a new session is born with. `NONE` is a person's own conversation or work."""

    ownership: str = ""
    handoff_to: object = None
    handoff_reason: str = ""
    owner_agent: object = None

    def __bool__(self) -> bool:
        return bool(self.ownership)

    def fields(self) -> dict:
        """As the columns `Turn` and `Session` share."""
        return {"ownership": self.ownership, "handoff_to": self.handoff_to,
                "handoff_reason": self.handoff_reason}


NONE = Declared()


def own(agent) -> Declared:
    """Work canopy started for `agent` to do: that agent's own (`OWN`)."""
    return Declared(OWN, owner_agent=agent)

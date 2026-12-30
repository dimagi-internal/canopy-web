"""Which agent looks into an organisation's failed work."""
from __future__ import annotations

from ninja import Schema
from pydantic import ConfigDict, Field


class RepairAgentChoiceOut(Schema):
    slug: str
    name: str


class RepairAgentOut(Schema):
    #: The organisation's top workspace, where it is set for every workspace in it.
    organisation: str
    #: A team is closed to that agent: its failed work goes to its own owners and admins.
    team: bool
    #: Null: none is named, so failed work starts nothing.
    agent: RepairAgentChoiceOut | None
    can_set: bool
    candidates: list[RepairAgentChoiceOut]


class RepairAgentIn(Schema):
    model_config = ConfigDict(extra="forbid")

    #: An agent's slug, or "" for none.
    agent: str = Field(max_length=64)

"""Runner account list schemas."""
from __future__ import annotations

import uuid

from ninja import Schema
from pydantic import Field


class RunnerAccountListRunnerOut(Schema):
    id: uuid.UUID
    name: str
    workspace: str | None = None


class RunnerAccountListVaultOut(Schema):
    """The list's vault for one workspace tree: its values for the runners in that tree."""

    vault_id: str
    name: str
    workspace: str
    #: The root of the tree it serves.
    root: str
    #: Its key version; 0 = no key yet.
    kv: int = 0
    #: The list's entries (`vault_secret`) with no value in this vault yet.
    missing: list[str] = []
    #: Entries this vault holds a value for, but another tree's vault was given a newer
    #: one since (a token replaced there): this tree still has the old one.
    stale: list[str] = []
    #: You could open this vault's values in your browser: you manage it and hold a copy of its key.
    can_read: bool = False
    #: You could seal a value into this vault in your browser: you manage it and hold a copy of its key.
    can_write: bool = False


class RunnerAccountListEntryOut(Schema):
    """One entry of the list, in order."""

    name: str = ""
    #: login / token / api_key
    kind: str


class RunnerAccountListCandidateOut(Schema):
    """One of the owner's other cloud runners, as a runner the list could be given to."""

    id: uuid.UUID
    name: str
    workspace: str | None = None
    root: str = ""
    #: In a tree the list has no vault for yet: its values are then sealed there anew.
    new_tree: bool = False
    #: Why it cannot read the list now; null when it can.
    refusal: str | None = None


class RunnerAccountListOut(Schema):
    """An account list: one ordered list of Claude credentials that every runner on
    it reads, with a vault per workspace tree for the values."""

    id: uuid.UUID
    name: str
    workspace: str
    entries: list[RunnerAccountListEntryOut] = []
    runners: list[RunnerAccountListRunnerOut] = []
    #: The owner's other cloud runners, for adding one to the list.
    candidates: list[RunnerAccountListCandidateOut] = []
    vaults: list[RunnerAccountListVaultOut] = []


class RunnerAccountListIn(Schema):
    """Share a cloud runner's own credential list as a new set."""

    runner: uuid.UUID
    name: str = Field(..., min_length=1, max_length=100)


class RunnerAccountListChoiceIn(Schema):
    """Which set a runner reads: a list's id, or null for its own list again."""

    account_list: uuid.UUID | None = None

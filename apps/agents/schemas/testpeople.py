from __future__ import annotations

import datetime as dt

from pydantic import Field

from apps.common.schemas import StrictModel

from .vault import AgentVaultMintOut


class TestPersonIn(StrictModel):
    """A test person to make: its address (on a verified canopy-hosted mail domain of the
    workspace, never an existing canopy user), its role (`app_member` with a `scope`, `viewer` or
    `editor`; never admin or owner), and the name its token is stored under in the requesting
    agent's vault (`vault_name`, an environment-variable name)."""

    email: str = Field(max_length=254)
    role: str = Field(max_length=40)
    scope: dict = Field(default_factory=dict)
    vault_name: str = Field(max_length=100)
    # Only when a PERSON calls: the agent (one they administer) whose vault receives the token.
    # An agent's own login always uses its own vault.
    agent: str = Field(default="", max_length=100)
    expires_in_days: int | None = Field(default=None, ge=1, le=90)


class TestPersonRenewIn(StrictModel):
    expires_in_days: int | None = Field(default=None, ge=1, le=90)


class TestPersonOut(StrictModel):
    """A test person. Its token is never shown: it is in `agent`'s vault under `vault_name`, or,
    right after it was made, locked to the machine that asked, which stores it (`mint`)."""

    user_id: int
    email: str
    role: str
    scope: dict = {}
    agent: str = ""
    vault_name: str = ""
    #: An existing account adopted as a test account (released, never deleted, when it ends).
    adopted: bool = False
    created_at: dt.datetime
    expires_at: dt.datetime
    #: Only on create and on a token request: the token, locked to the asking machine, to store.
    mint: AgentVaultMintOut | None = None


class TestAccountGoogleIn(StrictModel):
    """Which Google services an adopted test account's sign-in grants its managing agent."""

    #: gog's service names: gmail (default), calendar, drive, docs, sheets, slides, forms.
    services: list[str] = Field(default_factory=lambda: ["gmail"], max_length=8)

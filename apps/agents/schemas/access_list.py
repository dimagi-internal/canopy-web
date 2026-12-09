from __future__ import annotations

import datetime as dt
from typing import Literal

from pydantic import Field

from apps.common.schemas import StrictModel


class AccessLineIn(StrictModel):
    """One line to add: who, and what they get: ONE role, or (rarely) ONE host site."""

    kind: Literal["person", "workspace", "domain", "contact", "app_role"]
    role: str | None = None             # a role key from `GET .../agent-roles`; validated against the roles available here
    host_site: str = ""            # instead of a role: open just this host site (its name, from `host_sites`)
    user_id: int | None = None
    email: str | None = None            # a person, by the address on their canopy account
    workspace: str = ""                 # kind=workspace: everyone in this workspace
    at_least: str = ""                  # ... who hold at least this workspace role ("" = any)
    include_below: bool = False         # ... or in any workspace below it (its own subtree)
    domain: str = ""                    # kind=domain/contact, or narrowing a workspace line
    # kind=app_role: everyone who holds `app_role` in the app `app` of the agent's workspace. Such a line
    # opens only the agent's entry for that app (`host_site`, an app entry bound to `app`), never a role.
    app: str = ""
    app_role: str = ""
    verified: bool = True
    manual_only: bool = False
    note: str = Field(default="", max_length=300)


class AccessLinePatch(StrictModel):
    role: str | None = None
    manual_only: bool | None = None
    note: str | None = Field(default=None, max_length=300)


class AccessLineOut(StrictModel):
    id: int
    #: "agent" (this agent's own line) or "workspace" (a default it inherits from `scope_workspace`).
    scope: Literal["agent", "workspace"]
    scope_workspace: str | None = None
    kind: str
    who: str
    #: The named role the line grants ("" on a line that opens one host site instead).
    role: str
    #: The one host site the line opens, by name ("" on a role line).
    host_site: str = ""
    user_id: int | None = None
    subject_workspace: str | None = None
    at_least: str = ""
    include_below: bool = False
    domain: str = ""
    # kind=app_role: the app (its key) and the app role whose holders the line names.
    app: str = ""
    app_role: str = ""
    verified: bool = True
    manual_only: bool = False
    note: str = ""
    granted_by_email: str | None = None
    granted_at: dt.datetime | None = None
    can_edit: bool = False
    #: "" for a line a person wrote; else the agent setting that keeps it (changed only there).
    managed: str = ""
    # Advice only (never a refusal) when the line can never match as written, e.g. a verified
    # address at a domain whose mail cannot prove its senders. Set when the line is added.
    warning: str = ""


class AccessImplicitOut(StrictModel):
    """A role nobody wrote on the list: it comes with the agent or the workspace."""

    who: str
    role: str
    why: str


class AccessRoleOut(StrictModel):
    #: The role's key (what a line stores and the envelope carries).
    role: str
    can: list[str]
    #: The permissions the role is made of (`read`, `write`, `agent_edit`, `use:<site>`; `admin`, `own` on the fixed roles).
    permissions: list[str] = Field(default_factory=list)
    #: The name a person sees; the key when the role is fixed in code.
    label: str = ""
    description: str = ""
    #: Does it let its holder drive or change the agent? The form disables it for lines that name people only
    #: by address, and for non-owners on a workspace default.
    contains_write: bool = False
    #: The workspace that defines it ("" for the roles fixed in code).
    defined_on: str = ""
    #: Fixed in code: `owner` and `admin` come with the agent, never from a line.
    fixed: bool = False


class HostSiteChoiceOut(StrictModel):
    """One of the agent's host sites, as an access-list line names it."""

    #: What a line stores (`host_site`).
    name: str
    #: The site it is connected to, which is what a person picks ("" when it names none).
    site: str = ""


class AccessListOut(StrictModel):
    inherit_workspace_defaults: bool
    #: The agent accepts members from across its workspace tree (`member_access`): off by default.
    accept_tree_members: bool = False
    #: The root of the agent's workspace tree, which that setting reaches from.
    tree_root: str = ""
    lines: list[AccessLineOut]
    implicit: list[AccessImplicitOut]
    roles: list[AccessRoleOut]
    #: Can the caller change this agent's list (an agent admin)?
    can_edit: bool = False
    #: The agent's host sites, which a line may name; the form picks from these.
    host_sites: list[HostSiteChoiceOut] = Field(default_factory=list)


class AccessInheritIn(StrictModel):
    inherit: bool


class TreeMembersIn(StrictModel):
    on: bool


class AgentDefaultsOut(StrictModel):
    """A workspace's default lines, the roles they can give, and what the caller may do."""

    lines: list[AccessLineOut]
    roles: list[AccessRoleOut]
    can_edit: bool = False          # a workspace admin
    can_give_write: bool = False    # the workspace owner: a default that lets people drive every agent

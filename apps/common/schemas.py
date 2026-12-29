"""Cross-cutting Pydantic schemas reused across canopy-web apps.

Conventions:
- Output schemas end in `Out`, input in `In`, patches in `Patch`.
- IDs that are slugs use `str`; numeric PKs use `int`.
- All datetimes are timezone-aware ISO-8601 (Pydantic v2 default).
- Optional fields use `T | None = None`; required fields have no default.

Docstrings and `description=`s here are public API (OpenAPI, MCP tool descriptions): doc
pointers live in module docstrings. UI analytics: docs/architecture/analytics.md § UI analytics.
"""
from __future__ import annotations

import datetime as dt
from typing import Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field


#: A string already trimmed: non-blank, no whitespace at either end, no NUL.
#: "Whitespace" is exactly what pydantic's `str_strip_whitespace` removes: Unicode
#: White_Space (it strips in Rust, not with Python's `str.strip`, so U+001C-U+001F
#: are kept). That differs from a JSON Schema (ECMA) `\s` both ways — U+0085 is
#: White_Space, U+FEFF is not — so the class is spelled out. The same model
#: describes what is read back, so the pattern must match every stored value too.
_WHITE_SPACE = r"\t\n\x0b\x0c\r \x85\xa0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000"
_EDGE = rf"[^{_WHITE_SPACE}\x00]"
TRIMMED_PATTERN = rf"^{_EDGE}([^\x00]*{_EDGE})?$"


def strip_means_non_blank(schema: dict, _cls: type) -> None:
    """`str_strip_whitespace` strips BEFORE `min_length` is checked, so a field
    with a minimum length refuses a value that is all whitespace, and one that
    only reaches the minimum with its padding. Say so in the JSON Schema — a
    value already trimmed is measured as sent — or a client (and the contract
    fuzz) reads `minLength: 1` as "any one character" and is refused for
    sending a space."""
    for prop in (schema.get("properties") or {}).values():
        for node in [prop, *prop.get("anyOf", [])]:
            if (node.get("type") == "string" and node.get("minLength", 0) >= 1
                    and not any(k in node for k in ("pattern", "enum", "const", "format"))):
                node["pattern"] = TRIMMED_PATTERN


class StrictModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",  # request bodies reject unknown fields
        from_attributes=True,  # allow ORM-instance hydration
        str_strip_whitespace=True,
        json_schema_extra=strip_means_non_blank,
    )


class TimestampMixin(BaseModel):
    created_at: dt.datetime
    updated_at: dt.datetime | None = None


class UserRefOut(StrictModel):
    """Minimal user reference for embedding in other responses."""

    id: int
    email: EmailStr
    display_name: str | None = None


class UiAnalyticsOut(StrictModel):
    """Where this browser sends its page views and app events. Neither value is a secret."""

    host_url: str = Field(description="The Umami server, e.g. https://labs.connect.dimagi.com/umami.")
    website_id: str = Field(description="canopy-web's website on that server.")


class ActingForOut(StrictModel):
    """An agent working for the person this request reads as (`apps/harness/acting_through.py`)."""

    agent: str = Field(description="The agent doing the work, by slug.")
    read_as: str = Field(description="Whom its canopy tools read as: the person or agent who asked.")
    may_write: bool = Field(description="Whether those tools may change anything.")
    to_write: str = Field(description="How that agent changes something in canopy.")


class MeOut(StrictModel):
    """Response for /api/me/."""

    # Your own user id: what your member page in each workspace is addressed by
    # (/w/<ws>/members/<user_id>).
    user_id: int | None = None
    email: EmailStr
    name: str
    avatar_url: str
    can_create_workspace: bool = Field(
        default=False,
        description=(
            "Whether this caller may POST /api/workspaces/. False for an "
            "invite-admitted user holding no membership — see the F1 finding "
            "in apps.workspaces.services.can_create_workspace. The first-run "
            "screen reads this so it never offers a button that 403s."
        ),
    )
    acting_for: ActingForOut | None = Field(
        default=None,
        description="Set when an agent's turn asks this through the asker's token: `email` and `name` are then the "
                    "ASKER's, not the agent's. Null otherwise.")
    memory_enabled: bool = Field(
        default=False,
        description=(
            "Is memory (HCP) on for you yet (settings.HCP_PEOPLE)? False hides "
            "every memory surface: the Your memory page and its links, the "
            "conversation switches and grant prompts."
        ),
    )
    memory_paused: bool = Field(
        default=False,
        description=(
            "Memory is not on for you, but canopy holds some of yours: the Your "
            "memory page still shows it, to download or delete."
        ),
    )
    landing: str | None = Field(
        default=None,
        description=(
            "Where `/` and `/home` take you, when it is not Home: the one app you are in, "
            "`/w/<ws>/apps/<key>/`, when your only standing is one app-member scope with one "
            "app. Null for everyone else."
        ),
    )
    passkeys_here: bool = Field(
        default=True,
        description=(
            "Can a passkey be used on this session? False for a session minted from a "
            "token (the Canopy Runner desktop app signs in that way): a step-up or an "
            "approval is refused on one, so the app hands the passkey to the person's "
            "browser instead of asking for it."
        ),
    )
    google_only: bool = Field(
        default=False,
        description=(
            "You sign in with your organisation's Google account only, never a password: "
            "your address is at an allowlisted domain (AUTH_ALLOWED_EMAIL_DOMAIN) and Google "
            "sign-in is configured. Settings shows the password as not used."
        ),
    )
    ui_analytics: UiAnalyticsOut | None = Field(
        default=None,
        description=(
            "Where the browser sends page views and app events, as route templates "
            "with your user id and nothing else about you. Null when UI analytics is "
            "off (UMAMI_HOST_URL or UMAMI_WEBSITE_ID empty): the browser sends nothing."
        ),
    )


class PresencePreferenceOut(StrictModel):
    """Response for GET/PATCH /api/me/presence-preference/."""

    show_presence: bool


class PresencePreferenceIn(StrictModel):
    """Request body for PATCH /api/me/presence-preference/."""

    show_presence: bool


RunnerAppPage = Literal["supervisor", "ide"]


class RunnerAppChoice(StrictModel):
    value: RunnerAppPage
    label: str


class RunnerAppPreferenceOut(StrictModel):
    """Response for GET/PATCH /api/me/runner-app/."""

    opens_on: RunnerAppPage = Field(
        description="The page the Canopy Runner desktop app opens on."
    )
    choices: list[RunnerAppChoice] = Field(
        description="Every page it can open on, in menu order."
    )


class RunnerAppPreferenceIn(StrictModel):
    """Request body for PATCH /api/me/runner-app/."""

    opens_on: RunnerAppPage


class SessionWorkspaceChoice(StrictModel):
    slug: str
    display_name: str


class SessionWorkspacePreferenceOut(StrictModel):
    """Response for GET/PATCH /api/me/session-workspace/."""

    workspace: str | None = Field(
        default=None,
        description="The workspace you chose for your own emdash sessions, or null if unset.",
    )
    effective: str | None = Field(
        default=None,
        description=(
            "The workspace your new sessions are filed in right now: `workspace` while "
            "you can still edit there, else null (each runner's own workspace is used)."
        ),
    )
    choices: list[SessionWorkspaceChoice] = Field(
        default_factory=list,
        description="Workspaces you may file sessions in, or move one to (editor or better).",
    )


class SessionWorkspacePreferenceIn(StrictModel):
    """Request body for PATCH /api/me/session-workspace/. A blank or null
    `workspace` clears the default."""

    workspace: str | None = None


# --- Health ------------------------------------------------------------


class HealthOut(StrictModel):
    status: str

"""Schemas for a project's files (`apps/agents/api_project_files.py`)."""
from __future__ import annotations

from pydantic import ConfigDict, Field

from apps.common.schemas import StrictModel


class ProjectFileChangeIn(StrictModel):
    # A file's text is its bytes: a final newline is content, never trimmed like a form field.
    model_config = ConfigDict(str_strip_whitespace=False)

    path: str = Field(min_length=1, max_length=200)
    #: The file's new text, or null to delete it.
    content: str | None = Field(default=None, max_length=262_144)


class ProjectFilesDraftIn(StrictModel):
    #: The live revision these changes are made on: 0 while nothing is live yet.
    base: int = Field(ge=0)
    #: The draft already waiting, to add these changes to it. Without it a waiting draft is
    #: 409 `draft_waiting`: add to it, or discard it first.
    onto: int | None = Field(default=None, ge=1)
    changes: list[ProjectFileChangeIn] = Field(min_length=1, max_length=200)
    message: str = Field(default="", max_length=4000)


class ProjectFilesPublishIn(StrictModel):
    #: The draft's `root_sha256` as the publisher saw it: publishing a draft that changed
    #: since is 409 `changed`.
    expect_root: str = Field(default="", max_length=64)


class ProjectFilesRollbackIn(StrictModel):
    message: str = Field(default="", max_length=4000)


class ProjectFileEntryOut(StrictModel):
    path: str
    size: int
    sha256: str


class ProjectFileChangeOut(StrictModel):
    path: str
    change: str


class ProjectSkillFilesOut(StrictModel):
    name: str
    description: str
    files: list[str]


class ProjectFilesRevisionOut(StrictModel):
    number: int
    status: str
    message: str
    root_sha256: str
    commit: str
    author: str
    author_agent: str | None
    published_by: str | None
    published_at: str | None
    created_at: str
    files: list[ProjectFileEntryOut]
    #: From the revision it was made on (the live one, for a draft).
    changes: list[ProjectFileChangeOut]


class SpecialtyAgentUseOut(StrictModel):
    slug: str
    opened: int
    loaded: int


class SpecialtyUseOut(StrictModel):
    """How often a specialty was opened, and its skills loaded, over the last `days`
    (`apps/agents/specialty_upkeep.py`)."""

    days: int
    opened: int
    loaded: int
    #: Loads by skill name; a skill nobody loaded is absent.
    skills: dict[str, int]
    #: The agents on it. Anyone else is counted in the totals only.
    agents: list[SpecialtyAgentUseOut]


class ProjectFilesOut(StrictModel):
    project: str
    live: ProjectFilesRevisionOut | None
    draft: ProjectFilesRevisionOut | None
    skills: list[ProjectSkillFilesOut]
    #: What the caller may do here, so a page shows only what will work.
    may_draft: bool
    may_publish: bool
    policy: list[str]
    #: Only a person may publish (`project_files.person_publishes`): the project's own choice
    #: (`person_publishes_set`), off unless its people turn it on.
    person_publishes: bool = False
    person_publishes_set: bool | None = None
    #: May the caller change `person_publishes` (the project's lead, an admin on it, a workspace owner).
    may_set_person_publishes: bool = False
    #: Whether its agents use it. Null on an ordinary project.
    use: SpecialtyUseOut | None = None


class ProjectFilesSettingsIn(StrictModel):
    #: true or false sets it; null returns it to the default (off: its agents may publish).
    person_publishes: bool | None


class ProjectFilesRevisionSummaryOut(StrictModel):
    number: int
    status: str
    message: str
    author: str
    published_by: str | None
    published_at: str | None
    created_at: str


class ProjectFileOut(StrictModel):
    model_config = ConfigDict(str_strip_whitespace=False)

    path: str
    revision: int
    content: str

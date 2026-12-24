"""Request and response models for `/api/recipes/`."""
from __future__ import annotations

import datetime as dt
from typing import Literal

from pydantic import Field, field_validator

from apps.agent_runs.schemas import Artifact, Run, Step, StepStatus, Verdict, VerdictKind
from apps.common.schemas import StrictModel
from apps.harness.schemas import OwnershipFields

#: Path words under `/api/recipes/` that are not a recipe's slug.
RESERVED_SLUGS = frozenset({"runs", "shared"})
_SLUG = r"^[a-z0-9][a-z0-9-]{0,78}[a-z0-9]$|^[a-z0-9]$"

Scope = Literal["workspace", "project", "agent"]
Start = Literal["fresh", "builds_on"]

#: How a page writes a metric's value: `percent` reads a 0-1 share as "31%".
METRIC_FORMATS = ("percent", "count", "number")


def check_metrics(metrics: list | None) -> list | None:
    """Each metric is a name, or an object naming one by `key` (or `name`). The keys a
    page reads are checked; any other key a capture keeps (`question`, `tool`) is kept."""
    if metrics is None:
        return None
    for i, m in enumerate(metrics):
        if isinstance(m, str):
            if not m.strip():
                raise ValueError(f"metrics[{i}] is an empty name")
            continue
        if not isinstance(m, dict):
            raise ValueError(f"metrics[{i}] is a name or an object with a key")
        if not str(m.get("key") or m.get("name") or "").strip():
            raise ValueError(f"metrics[{i}] names no key")
        if "format" in m and m["format"] not in METRIC_FORMATS:
            raise ValueError(f"metrics[{i}].format is one of {', '.join(METRIC_FORMATS)}")
        if "higher_is_better" in m and not isinstance(m["higher_is_better"], bool):
            raise ValueError(f"metrics[{i}].higher_is_better is true or false")
        for text in ("label", "hint"):
            if text in m and not isinstance(m[text], str):
                raise ValueError(f"metrics[{i}].{text} is text")
    return metrics


# ---- recipes and versions ---------------------------------------------------


class RecipeVersionIn(StrictModel):
    prompt: str = Field(min_length=1, max_length=200_000)
    request_template: str = Field(default="", max_length=20_000)
    changes: str = Field(default="", max_length=20_000)


class RecipeVersionOut(StrictModel):
    number: int
    prompt: str
    request_template: str
    changes: str
    created_by: str
    created_at: dt.datetime


class RecipeCreateIn(StrictModel):
    slug: str = Field(pattern=_SLUG, max_length=80)
    title: str = Field(min_length=1, max_length=200)
    purpose: str = Field(default="", max_length=300)
    standing: str = Field(default="", max_length=5000)
    access_scope: Scope = "workspace"
    # A project's handle in the recipe's workspace, or its `<workspace>/<handle>` address.
    project: str | None = Field(default=None, max_length=130)
    agent: str | None = Field(default=None, max_length=100)
    skill: str = Field(default="", max_length=200)
    reference: dict = Field(default_factory=dict)
    metrics: list = Field(default_factory=list)
    made_from: dict = Field(default_factory=dict)
    default_retention_days: int | None = Field(default=None, ge=1, le=3650)
    # The first version, when given.
    first_version: RecipeVersionIn | None = None

    @field_validator("metrics")
    @classmethod
    def _metrics(cls, v):
        return check_metrics(v)


class RecipePatch(StrictModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    purpose: str | None = Field(default=None, max_length=300)
    standing: str | None = Field(default=None, max_length=5000)
    access_scope: Scope | None = None
    project: str | None = Field(default=None, max_length=130)
    agent: str | None = Field(default=None, max_length=100)
    skill: str | None = Field(default=None, max_length=200)
    reference: dict | None = None
    metrics: list | None = None
    made_from: dict | None = None
    default_retention_days: int | None = Field(default=None, ge=0, le=3650)

    @field_validator("metrics")
    @classmethod
    def _metrics(cls, v):
        return check_metrics(v)


class RecipeLastRunOut(StrictModel):
    """The newest run, as a recipe's row shows it."""

    ext_id: str
    # The run's own title; blank when it has none (a page then names it by number and version).
    title: str = ""
    version: int
    status: str
    headline: dict
    created_at: dt.datetime


class RecipeOut(StrictModel):
    workspace: str
    slug: str
    title: str
    purpose: str
    standing: str = ""
    access_scope: Scope
    project: str | None = None
    agent: str | None = None
    skill: str
    reference: dict
    metrics: list
    made_from: dict
    default_retention_days: int | None = None
    latest_version: int | None = None
    created_by: str
    created_at: dt.datetime
    updated_at: dt.datetime
    may_write: bool
    # Whether the caller may delete the recipe (`access.may_delete`).
    may_delete: bool
    run_count: int = 0
    last_run: RecipeLastRunOut | None = None


class RecipeDetailOut(RecipeOut):
    versions: list[RecipeVersionOut]


# ---- runs -------------------------------------------------------------------


class SkillUse(StrictModel):
    name: str = Field(min_length=1, max_length=200)
    n: int = Field(default=1, ge=0)


class UnitIn(StrictModel):
    unit: str = Field(min_length=1, max_length=300)
    session_id: str = Field(default="", max_length=200)
    skills: list[SkillUse] = Field(default_factory=list)
    note: str = Field(default="", max_length=1000)
    # The exact text this unit's agent received, when it was recorded.
    prompt: str = Field(default="", max_length=200_000)


class SharedUnit(StrictModel):
    """A unit as a share link shows it: never the session it ran in."""

    unit: str
    skills: list[SkillUse]
    note: str


class RecipeRunStartIn(OwnershipFields, StrictModel):
    version: int | Literal["latest"] = "latest"
    # Omit for the recipe's own agent.
    agent: str | None = Field(default=None, max_length=100)
    title: str = Field(default="", max_length=300)
    # The person's message, verbatim. Leave it out when no person sent one: nothing is made up.
    request_as_sent: str = Field(default="", max_length=50_000)
    request_as_sent_by: str = Field(default="", max_length=200)
    request_source: str = Field(default="", max_length=300)
    # The exact text the agent received. Omit to have it composed from the version.
    prompt: str | None = Field(default=None, max_length=200_000)
    inputs: dict = Field(default_factory=dict)
    start: Start = "fresh"
    builds_on: list[str] = Field(default_factory=list, max_length=20)
    delete_after: dt.datetime | None = None
    dispatch: bool = False


class RecipeRunCopyIn(OwnershipFields, StrictModel):
    start: Start = "fresh"
    # For builds_on: the runs whose outputs and diagnoses are fed in (default: the run copied).
    builds_on: list[str] | None = Field(default=None, max_length=20)
    version: int | Literal["latest"] = "latest"
    title: str = Field(default="", max_length=300)
    # Edited request; default the copied run's.
    request_as_sent: str | None = Field(default=None, max_length=50_000)
    # Overrides merged over the copied run's inputs.
    inputs: dict = Field(default_factory=dict)
    delete_after: dt.datetime | None = None
    dispatch: bool = False


class StepWrite(StrictModel):
    key: str = Field(min_length=1, max_length=120)
    title: str | None = Field(default=None, max_length=300)
    ordinal: int | None = None
    status: StepStatus | None = None
    error: str | None = Field(default=None, max_length=5000)


class ArtifactWrite(StrictModel):
    step_key: str = Field(min_length=1, max_length=120)
    name: str = Field(min_length=1, max_length=300)
    url: str = Field(default="", max_length=1000)
    mime_type: str = Field(default="", max_length=120)
    size: int | None = Field(default=None, ge=0)
    role: str = Field(default="", max_length=120)


class VerdictWrite(StrictModel):
    step_key: str = Field(min_length=1, max_length=120)
    kind: VerdictKind
    score: float | None = None
    passed: bool | None = None
    criteria: dict = Field(default_factory=dict)
    rationale: str = Field(default="", max_length=20_000)


class RecipeRunPatch(StrictModel):
    title: str | None = Field(default=None, max_length=300)
    request_as_sent: str | None = Field(default=None, max_length=50_000)
    request_as_sent_by: str | None = Field(default=None, max_length=200)
    request_source: str | None = Field(default=None, max_length=300)
    # The exact text the agent received; recorded as exact (`prompt_exact`).
    prompt: str | None = Field(default=None, max_length=200_000)
    units: list[UnitIn] | None = Field(default=None, max_length=500)
    diagnosis: str | None = Field(default=None, max_length=50_000)
    next_change: str | None = Field(default=None, max_length=20_000)
    headline: dict | None = None
    delete_after: dt.datetime | None = None
    clear_delete_after: bool = False
    # The run's state document; `base_version` as on run documents (409 on a mismatch).
    state: dict | None = None
    base_version: int | None = None
    status: str | None = Field(default=None, max_length=40)
    # Mirrored onto the run's steps, artifacts and verdicts (upserted by key / name).
    steps: list[StepWrite] = Field(default_factory=list, max_length=200)
    artifacts: list[ArtifactWrite] = Field(default_factory=list, max_length=500)
    verdicts: list[VerdictWrite] = Field(default_factory=list, max_length=200)


class RecipeRunShareIn(StrictModel):
    action: Literal["rotate", "revoke"] = "rotate"


class RecipeRunShareOut(StrictModel):
    shared: bool
    share_token: str | None = None
    # The anonymous read of this one run (`recipes_run_shared`).
    api_url: str | None = None
    # The page a person opens: `/w/<ws>/recipe-share/<token>`, the public viewer.
    page_url: str | None = None


class RecipeRunSummaryOut(StrictModel):
    ext_id: str
    # The run's own title; blank when it has none (a page then names it by number and version).
    title: str = ""
    workspace: str
    recipe: str
    version: int
    agent: str
    start: Start
    builds_on: list[str]
    forked_from: str | None = None
    request_as_sent: str
    request_as_sent_by: str
    request_source: str = ""
    status: str
    headline: dict
    # One line for a run strip: the first line of its diagnosis, else of its next change.
    summary_line: str = ""
    next_change: str = ""
    skills: list[SkillUse]
    delete_after: dt.datetime | None = None
    shared: bool
    turn_id: str | None = None
    created_by: str
    created_at: dt.datetime
    updated_at: dt.datetime


class RecipeRunOut(RecipeRunSummaryOut):
    inputs: dict
    prompt: str
    # Whether `prompt` is exactly what the agent received, or was composed from the version.
    prompt_exact: bool = False
    units: list[UnitIn]
    diagnosis: str
    state: dict
    state_version: int
    share_token: str | None = None
    # What the caller may do with this run: copy, record or share it (`access.may_write_run`),
    # and delete it (`access.may_delete`).
    may_write: bool
    may_delete: bool
    # Steps, artifacts and verdicts: the agent-run read model.
    run: Run


class RecipeRunSharedOut(StrictModel):
    """One run's page for whoever holds its share link: no session, no state, no prompt."""

    workspace: str
    recipe: str
    recipe_title: str
    version: int
    ext_id: str
    title: str = ""
    request_as_sent: str
    request_as_sent_by: str
    request_source: str = ""
    status: str
    steps: list[Step]
    artifacts: list[Artifact]
    verdicts: list[Verdict]
    skills: list[SkillUse]
    units: list[SharedUnit]
    diagnosis: str
    next_change: str
    headline: dict
    # The recipe's metrics, for labelling and formatting `headline`.
    metrics: list = Field(default_factory=list)
    created_at: dt.datetime

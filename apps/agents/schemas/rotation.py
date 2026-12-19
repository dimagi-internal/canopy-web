"""Rotation campaigns (`credentials/rotation_campaigns.py`)."""
from __future__ import annotations

import datetime as dt
from typing import Any, Literal

from pydantic import Field

from apps.common.schemas import StrictModel


class RotationScopeIn(StrictModel):
    #: "all" (every agent, workspace and runner vault), "none", or a list of vault ids.
    vaults: Literal["all", "none"] | list[str] = "all"
    #: "none", "all" (every sensitive conversation with a key) or a list of session ids.
    conversations: Literal["all", "none"] | list[str] = "none"


class RotationCampaignIn(StrictModel):
    reason: str = Field(min_length=1, max_length=300)
    mode: Literal["when_ready", "immediate"]
    scope: RotationScopeIn = Field(default_factory=RotationScopeIn)
    #: "target" (`TARGET_POLICY`: RSA-4096 for everyone, the default), "current" (the policy in
    #: force: a rotation that is not an algorithm move), or `{"kem": {principal: [alg, …]}}`.
    target_policy: Literal["target", "current"] | dict[str, Any] = "target"
    #: `when_ready` only: every item not done by then turns `immediate`.
    deadline: dt.datetime | None = None


class RotationLackOut(StrictModel):
    kind: str
    target: str
    label: str = ""
    reason: str
    detail: str = ""
    #: Dropped holders only: how they get back in.
    restore: str = ""


class RotationReissueOut(StrictModel):
    #: `agent_pat`, `delegated`, `sign_in`, `aws_key`, `aws_iam_key`, `secret`.
    kind: str
    name: str
    action: str
    #: `done` (canopy-web reissued it) or `todo` (a task asks a person to).
    status: str
    detail: str = ""
    #: The board task's key (`DIM-12`), when one was filed.
    task: str = ""


class RotationEntryOut(StrictModel):
    id: str
    kind: Literal["vault", "conversation"]
    vault: str = ""
    session: str = ""
    label: str = ""
    state: Literal["waiting", "ready", "rotating", "done", "failed"]
    required: bool
    escalated: bool
    start_version: int
    done_version: int
    lacking: list[RotationLackOut] = Field(default_factory=list)
    dropped: list[RotationLackOut] = Field(default_factory=list)
    reissue: list[RotationReissueOut] = Field(default_factory=list)
    reseal: list[str] = Field(default_factory=list)
    claimed_by: str = ""
    claimed_at: dt.datetime | None = None
    executed_by: str = ""
    error: str = ""
    note: str = ""
    checked_at: dt.datetime | None = None
    done_at: dt.datetime | None = None


class RotationProgressOut(StrictModel):
    total: int
    waiting: int
    ready: int
    rotating: int
    done: int
    failed: int
    #: Holders left out across every rotated item, and reissues still to do.
    dropped: int
    reissue_open: int


class RotationCampaignOut(StrictModel):
    id: str
    reason: str
    mode: Literal["when_ready", "immediate"]
    status: Literal["active", "finished", "cancelled"]
    target_policy: dict[str, Any]
    scope: dict[str, Any]
    deadline: dt.datetime | None = None
    escalated_at: dt.datetime | None = None
    created_by: str = ""
    created_at: dt.datetime
    finished_at: dt.datetime | None = None
    progress: RotationProgressOut
    #: Every vault and conversation in it (or those in `?state=`), on the one-campaign read only.
    entries: list[RotationEntryOut] | None = None


class RotationReportIn(StrictModel):
    #: `started`: this client is rotating it now; `failed`: it could not (`detail` says why).
    outcome: Literal["started", "failed"]
    detail: str = Field(default="", max_length=400)


class DowngradeReadinessRunnerOut(StrictModel):
    runner: str
    name: str
    status: str
    canopy_version: str = ""
    # When the box last reported its version (ISO), and why it is listed, in words — a
    # weeks-old report reads "version unknown", not "behind" (`canopy_release.rsa_writer`).
    reported_at: str = ""
    note: str = ""
    state: Literal["behind", "unknown", "no_cli"] = "behind"
    # The box's owner: the person who can run `canopy update` on it.
    owner_name: str = ""
    owner_email: str = ""


class DowngradeReadinessOut(StrictModel):
    """The downgrade guard's health: whether every active runner reports a canopy CLI that
    writes RSA (`min_cli`). `on` is whether the guard is enforcing; `behind` are the boxes
    whose copies it refuses (or may); `no_cli` keep no vault keys and are not counted."""
    min_cli: str
    on: bool
    runners: int
    current: int = 0
    behind: list[DowngradeReadinessRunnerOut]
    no_cli: list[DowngradeReadinessRunnerOut] = []
    ready: bool

"""Schemas for /api/approvals."""
from __future__ import annotations

import datetime as dt
from typing import Any, Literal

from pydantic import Field

from apps.common.schemas import StrictModel

Status = Literal["pending", "done", "failed", "declined", "cancelled", "expired"]


class ApprovalEvidenceIn(StrictModel):
    quote: str = Field(min_length=1, max_length=1500)
    who: str = Field(default="", max_length=200)
    source_url: str = Field(default="", max_length=500)


class ApprovalFileIn(StrictModel):
    kind: str = Field(description="One of GET /api/approvals/kinds, e.g. `workspace.member.add`.")
    params: dict = Field(description="That kind's typed params (see its `params_schema`).")
    reason: str = Field(default="", max_length=4000,
                        description="Why you are asking, in your own words. Shown as yours, apart from the preview.")
    evidence: list[ApprovalEvidenceIn] = Field(default_factory=list, max_length=5,
                                               description="What a person actually said, verbatim.")
    source_url: str = Field(default="", max_length=500)
    for_email: str = Field(default="", max_length=254,
                           description="Send it to this one person (they must be able to approve it).")
    expires_in_hours: int | None = Field(default=None, ge=1, le=720)
    idempotency_key: str = Field(default="", max_length=128,
                                 description="A replay with the same key returns the original request.")


class ApprovalDecideIn(StrictModel):
    decision: Literal["approve", "decline"]
    comment: str = Field(default="", max_length=2000)


class ApprovalPasskeyIn(StrictModel):
    #: The WebAuthn assertion made for this request (`approve/begin`'s options).
    credential: dict[str, Any]
    comment: str = Field(default="", max_length=2000)
    #: One of the card's `choices`, for a kind that has them.
    choice: str = Field(default="", max_length=32)
    #: What only your browser can supply with this approval, for a kind that takes it (the card's
    #: `client_step` says which): e.g. a sealed AWS session, `{"value_zk", "expires_at"}`.
    attachment: dict[str, Any] | None = None


class ApprovalEvidenceOut(StrictModel):
    quote: str
    who: str
    source_url: str


class ApprovalDecidedOut(StrictModel):
    by: str
    via: str
    at: dt.datetime | None = None
    comment: str


class ApprovalHistoryOut(StrictModel):
    kind: str
    by: str
    at: dt.datetime


class ApprovalChoiceOut(StrictModel):
    value: str
    label: str


class ApprovalReplacesOut(StrictModel):
    url: str = Field(description="The earlier request's page, app-relative.")
    status: Status
    names: list[str] = Field(description="What both requests are about, e.g. the names both set.")
    at: dt.datetime = Field(description="When it was decided; when it was asked, if it is still waiting.")
    by: str = Field(description="Who decided it; empty while it is waiting.")
    by_you: bool


class ApprovalCardOut(StrictModel):
    id: int
    key: str
    kind: str
    kind_label: str
    needs: str
    title: str
    summary: str
    status: Status
    workspace: str
    url: str = Field(description="The request's page, app-relative.")
    page_url: str = Field(description="The request's page, absolute: the link to give a person.")
    step_up: bool = Field(description="Approving needs the approver's passkey, so only the request's page "
                                      "(`page_url`), in a browser, can approve it; Slack, an alert, a token and "
                                      "an agent can only decline it.")
    choices: list[ApprovalChoiceOut] = Field(default_factory=list, description=(
        "What the approver picks between when approving (send the `value` as `choice`), first offered "
        "first; empty when approving is one yes."))
    client_step: dict[str, Any] | None = Field(default=None, description=(
        "Work the request's page does in the approver's browser as they approve (`name`, plus the kind's "
        "ids), e.g. `aws.sealed_session`: make a sealed AWS session. Null for most kinds."))
    replaces: ApprovalReplacesOut | None = Field(default=None, description=(
        "An earlier request for the same thing, approved or still waiting, that this one follows. Its approval "
        "does not cover this one."))
    requested_by: str
    session_url: str = Field(default="", description=(
        "The session it was asked from, app-relative: open it to redirect the agent. Empty when canopy does "
        "not know the session, or you may not read it."))
    reason: str
    evidence: list[ApprovalEvidenceOut]
    plan: list[str]
    if_declined: str
    source_url: str
    created_at: dt.datetime
    expires_at: dt.datetime | None = None
    sent_to: list[str]
    decided: ApprovalDecidedOut | None = None
    outcome: str
    result: dict
    error: str
    can_decide: bool
    why_not: str = Field(default="", description="Why you can't decide it, when it is waiting and you can't.")
    history: list[ApprovalHistoryOut]


class ApprovalKindOut(StrictModel):
    key: str
    label: str
    needs: str
    does: str
    params_schema: dict

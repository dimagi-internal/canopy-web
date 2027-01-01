"""Failure investigation schemas."""
from __future__ import annotations

import datetime as dt
import uuid
from typing import Literal

from ninja import Schema
from pydantic import Field

from apps.attention.schemas import AlertQuestionOut

InvestigationStatus = Literal["open", "held", "debugger_failed", "resolved", "pending_deploy", "escalated"]


class FailureInvestigationOut(Schema):
    """One kind of turn failure and what the debugger agent did about it."""

    id: int
    workspace_slug: str
    fingerprint: str
    status: str
    normalized_note: str
    sample_note: str
    occurrences: int
    first_seen: dt.datetime
    last_seen: dt.datetime
    turn_ids: list[str]
    agents: list[str]
    runners: list[str]
    recurred_after_resolve: bool
    debug_turn_id: uuid.UUID | None
    triggers: int
    resolved_at: dt.datetime | None
    resolution_note: str
    fix_commit: str = ""
    fix_committed_at: dt.datetime | None = None
    fix_pr: str = ""
    # The person it is with (status escalated), and what they are asked.
    handler_email: str = ""
    ask: str = ""
    found: str = ""
    # The failing runner as canopy saw it (machine-reported fields only).
    evidence: dict = Field(default_factory=dict)

    @staticmethod
    def resolve_workspace_slug(obj) -> str:
        return obj.workspace_id

    @staticmethod
    def resolve_handler_email(obj) -> str:
        return obj.handler.email if obj.handler_id and obj.handler else ""


class FailedTurnOut(Schema):
    """One failed turn of an investigation, as the people who debug it may see it:
    WHAT failed and in what kind of turn, never what anyone said. No prompt, no
    messages, no result text (the investigation's own note carries the error), no
    person's name or address. A private chat's turn is otherwise readable only by
    the people in that chat (`turn_queries.visible_turns_qs`), so without this the
    debugger could not tell a confined caller's chat from a full owner turn."""

    id: str
    agent: str = ""
    origin: str = ""
    #: The turn ran in a chat session (`private_chat`: someone's own conversation,
    #: whose content stays with its people) rather than as the agent's own turn.
    chat: bool = False
    private_chat: bool = False
    #: Who it was for, as a kind (user / contact / agent / system), how it came in,
    #: and how sure canopy was — never who.
    initiator_kind: str = ""
    initiator_via: str = ""
    initiator_assurance: str = ""
    #: The profile the claim ran it under (`Turn.capability`) and its turn mode.
    profile: str = ""
    turn_mode: str = ""
    runner: str = ""
    cli: str = ""
    status: str = ""
    created_at: dt.datetime | None = None
    finished_at: dt.datetime | None = None


class FailureInvestigationDetailOut(FailureInvestigationOut):
    """One investigation, with each of its recent failed turns' metadata."""

    failed_turns: list[FailedTurnOut] = Field(default_factory=list)
    # Set: a person has already been asked about its alert (`AlertOut.question`, for who may read that alert).
    question: AlertQuestionOut | None = None


class InvestigationSessionOut(Schema):
    """One session the investigation is about that the caller may read: where, which agent,
    the message that went wrong and whether canopy retried it."""

    id: uuid.UUID
    workspace: str
    #: Its title, or "a private conversation" when it is sensitive.
    title: str
    agent: str = ""
    agent_slug: str = ""
    #: When the message was sent, and when it ended (null while it is still going).
    sent_at: dt.datetime | None = None
    ended_at: dt.datetime | None = None
    #: How it ended, in words ("failed", "its computer stopped responding", …).
    outcome: str = ""
    #: What canopy recorded about it: the error, for a message that failed. "" for a private one.
    recorded: str = ""
    #: Canopy queued it again by itself, once: "retried" | "reoffered" | "".
    retried: str = ""
    #: Times it was started, retries included.
    attempts: int = 0


class InvestigationAlertActionOut(Schema):
    id: str
    label: str
    closes: bool
    #: Set → a link: the fix is done on that page.
    href: str = ""


class InvestigationAlertEventOut(Schema):
    """One step of the alert's life (`AlertEvent`): raised, assigned, notified, acted,
    dismissed, reopened, resolved…"""

    at: dt.datetime
    kind: str
    #: Who did it ("" for canopy). Named only to viewers offered an action on the alert, the
    #: framework's own rule for its history.
    who: str = ""
    action_id: str = ""
    #: In words: "Raised", "Handed to Bo: …", "Bo was told", "Resolved by Ann"…
    words: str = ""


class InvestigationAlertOut(Schema):
    """The investigation's `turn_failure` alert: its lifecycle, who has it, and what the
    viewer may do on it (run through `POST /api/me/alerts/{id}/act`)."""

    id: int
    #: open | dismissed | resolved.
    status: str
    #: Who has it: the debugger agent's name, the person it was handed to, or "" for nobody.
    handler: str = ""
    resolved_reason: str = ""
    closed_at: dt.datetime | None = None
    actions: list[InvestigationAlertActionOut] = Field(default_factory=list)
    events: list[InvestigationAlertEventOut] = Field(default_factory=list)


class InvestigationViewOut(Schema):
    """A failure investigation as a person reads it (`/w/<ws>/investigations/<id>`): what went
    wrong, who has it, and what came of it — in words, with the sessions the caller may read.

    Anyone who can read one of its sessions sees this; so do the people who handle
    investigations in its workspace and the person it was handed to (`can_handle`: they
    also get its raw note and fingerprint through `get_failure_investigation`). Anyone else
    gets the uniform 404."""

    id: int
    #: open | held | debugger_failed | resolved | pending_deploy | escalated.
    status: str
    #: The status in a sentence: "Ada is investigating it.", "Fixed.", "With Bo.".
    status_words: str
    #: Who holds it now: the debugger agent, the person it was handed to, or "" for nobody.
    handled_by: str
    #: failed | lost | stalled | unpicked | stopped | product | other.
    kind: str
    #: What went wrong, in words.
    what_went_wrong: str
    #: When it was first and last seen, and how many times it happened (across every
    #: session it hit, those the caller cannot read included).
    first_seen: dt.datetime
    last_seen: dt.datetime
    occurrences: int
    #: Times the investigator was started on it.
    investigator_runs: int
    #: Handed to a person: who, and the one line they were asked.
    with_person: str = ""
    asked_for: str = ""
    #: It is with the caller.
    yours: bool = False
    #: What the investigator found, for the person it was handed to and those who handle it here.
    found: str = ""
    #: The product whose problem it is, by name; "" for a failed message.
    product: str = ""
    #: The investigator's notes: what was wrong and what changed, once resolved.
    resolution_note: str = ""
    resolved_at: dt.datetime | None = None
    resolved_by: str = ""
    fix_pr: str = ""
    #: Computers a pending fix is not live on yet.
    waiting_for_fix_on: list[str] = Field(default_factory=list)
    #: The caller may handle investigations here (resolve, hand off, read the raw note).
    can_handle: bool = False
    sessions: list[InvestigationSessionOut] = Field(default_factory=list)
    #: Sessions it names that the caller may not read: counted, never shown.
    other_sessions: int = 0
    #: Its alert (the face of the investigation in canopy's one alert system), or null when
    #: none was ever raised for it.
    alert: InvestigationAlertOut | None = None


class ResolveInvestigationIn(Schema):
    note: str = Field(min_length=1, max_length=10000,
                      description="What was wrong and what you changed to fix it.")
    fix_commit: str = Field(default="", pattern=r"^([0-9a-fA-F]{7,40})?$",
                            description="The commit that fixes it, when the fix is to the runner "
                                        "code that failed. A recurrence on a runner without it "
                                        "only counts.")
    fix_committed_at: dt.datetime | None = Field(
        default=None, description="That commit's committer time (`git log -1 --format=%cI`). "
                                  "Lets canopy tell a runner whose code is newer than the fix.")
    pr: str = Field(default="", max_length=300, description="The PR that carries the fix.")
    merged: bool | None = Field(default=None, description="Is that PR merged?")
    still_broken: str | None = Field(
        default=None, max_length=300, pattern=r"^[^\n]*$",
        description="What the fix leaves broken for someone and what the person must do about it, in one line of "
                    "everyday words: work that was lost, a message nobody answered, a step only a person can do. "
                    "They are told once. \"\" when nothing is. An agent must give it.")
    still_broken_with: str = Field(
        default="", max_length=254,
        description="The email of the person `still_broken` is for: someone who handles investigations in its "
                    "workspace. Default: the investigating agent's owner.")
    could_repeat: str | None = Field(
        default=None, max_length=300, pattern=r"^[^\n]*$",
        description="What could make it happen again, in one line: your own check run once more, the same input. \"\" "
                    "when nothing can. An agent must give it for a product's error it names no `pr` or `fix_commit` for, "
                    "and can resolve a product's error only when it is \"\" or, with a fix, left out.")
    also: list[int] = Field(default_factory=list, max_length=50,
                            description="Other investigations with the same cause: each is resolved with the same "
                                        "note and fix. If one cannot be, none is.")


class HandOffInvestigationIn(Schema):
    ask: str = Field(min_length=1, max_length=300, pattern=r"^[^\n]*$",
                     description="One line: only what the person must do, starting with the verb.")
    found: str = Field(default="", max_length=1200,
                       description="What they need to know to do it, in plain words: what happened, what it affects "
                                   "and what is not certain. Empty keeps what was said before.")
    to: str = Field(default="", max_length=254,
                    description="The person's email. Default: the debugger agent's owner.")


# ---- Runner device keys (Canopy Vault) -------------

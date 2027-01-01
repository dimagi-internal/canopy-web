import datetime as dt
from typing import Literal

from ninja import Field, Schema

# Mirrors `types.STATES`; `tests/test_attention.py` keeps the two equal.
State = Literal["asking", "your_move"]


class AttentionRowOut(Schema):
    key: str
    kind: str
    # What it asks of you — branch on this, never on `reason`, which is display text.
    state: State
    reason: str
    title: str
    body: str = ""
    workspace: str
    # The top of `workspace`'s tree: a user-level read spans organisations and
    # labels each row with its own.
    organisation: str = ""
    agent_slug: str = ""
    project: str = ""
    url: str
    last_activity_at: dt.datetime
    actions: list[str] = Field(default_factory=list)
    target: dict[str, str] = Field(default_factory=dict)
    # A private (sensitive) conversation: the title names who started it, never
    # what it says, and a client draws it locked.
    private: bool = False


class AttentionOut(Schema):
    # Something happened on it in the last few days, newest first.
    now: list[AttentionRowOut]
    # Still waiting, but nothing has happened on it for a while.
    quiet: list[AttentionRowOut]
    # Hidden by this person; each comes back when something new happens on it.
    hidden: list[AttentionRowOut]


class HideIn(Schema):
    keys: list[str] = Field(min_length=1, max_length=500)
    # Hide for this many days instead of until something new happens.
    days: int | None = Field(default=None, ge=1, le=90)


class HideOut(Schema):
    count: int


class AlertActionOut(Schema):
    id: str
    label: str
    closes: bool
    # Set → a link: the fix is done on that page, never acted on here.
    href: str = ""
    # Only the person, at a browser, confirming with their passkey. An agent gives them `page`.
    passkey: bool = False


class AlertQuestionOut(Schema):
    """A question about the alert that a person has already been asked, and has not answered."""
    asked_at: dt.datetime
    # The agent that asked.
    agent: str = ""
    # What they were asked, and the conversation that asked. Both empty for a reader who may not read them.
    words: str = ""
    url: str = ""


class AlertOut(Schema):
    id: int
    kind: str
    severity: Literal["blocking", "action", "setup"]
    title: str
    # What happened and what to do, in everyday words.
    body: str = ""
    # The technical side (versions, ids, error text, commands): for whoever fixes it.
    details: str = ""
    url: str = ""
    # The alert's own page: its words and its buttons. The link to give a person.
    page: str = ""
    workspace: str
    # The top of `workspace`'s tree, like an attention row's.
    organisation: str
    scopes: list[str]
    status: Literal["open", "resolved", "dismissed"]
    first_seen_at: dt.datetime
    last_seen_at: dt.datetime
    occurrences: int
    closed_by_email: str = ""
    closed_at: dt.datetime | None = None
    # What THIS viewer may do now; empty for a closed alert.
    actions: list[AlertActionOut]
    # Display line of the latest `notified` event ("Ann asked Bob at 14:02"); "" if none.
    last_notify: str = ""
    # Who has it: an agent working it (silent — nobody is notified) or the person it
    # was handed to. Both empty: unassigned, the people who can close it.
    handler_agent: str = ""
    handler_email: str = ""
    # Set: a person has already been asked about it. Do not ask them again.
    question: AlertQuestionOut | None = None
    # Whether it needs THIS viewer (`alerts.needs_you`): `now` (handed to you, or nobody has
    # it and it is blocking or your decision), `later` (nobody has it, nothing is stopped),
    # `no` (someone else has it, or it is closed).
    needs_you: Literal["now", "later", "no"] = "no"
    # The agent that has it has not started, or not finished, in time (`alerts.overdue`).
    overdue: bool = False


class AlertEventOut(Schema):
    at: dt.datetime
    kind: str
    actor_email: str = ""
    action_id: str = ""
    payload: dict


class AlertActIn(Schema):
    action: str


class AlertHandOffIn(Schema):
    # The one thing the person is asked to do, in a sentence.
    what_to_do: str = Field(min_length=1, max_length=300)
    to_email: str = ""

"""Pydantic schemas for /api/canopy-sessions."""
from __future__ import annotations

from typing import Annotated, Literal

import datetime as dt
import uuid

from ninja import Schema
from pydantic import AliasChoices, Field, field_validator

from apps.harness import clis
from apps.harness.schemas import (
    ChatSendOrigin,
    ClosingFields,
    Ownership,
    OwnershipFields,
    ParentIn,
    TurnOut,
    chat_send_origin,
)

from . import transcript_read


class ConversationKeyWrapIn(Schema):
    """A conversation key's private half wrapped to a vault key, a registry envelope:
    `{alg: "rsa-oaep-4096", kid, wk, n, ct}` to the person's RSA-4096 key (chat-v3 §2), or
    `{alg: "ecdh-es", epk, n, ct}` to their P-256 key."""
    alg: Literal["rsa-oaep-4096", "ecdh-es", "ecdh-es+mlkem1024"]
    #: The ephemeral P-256 point of an "ecdh-es" (or hybrid) wrap.
    epk: str | None = None
    #: The ML-KEM-1024 ciphertext of a hybrid wrap (`alg` "ecdh-es+mlkem1024",
    #: docs/vault/zk-v2/zk_v2_reference.py §1); absent otherwise.
    kct: str | None = None
    #: An "rsa-oaep-4096" wrap: the person's RSA key's kid, and the 512-byte OAEP ciphertext.
    kid: str | None = None
    wk: str | None = None
    n: str
    ct: str


class ConversationKeyIn(Schema):
    """A key pair for this conversation, made in your browser: its public half, and its
    private half wrapped to YOUR current vault key (info `canopy-chat/v1/wrap|<conversation>|<your
    user id>`). If the conversation is, or later becomes, sensitive its words are sealed
    to this key, and canopy-web never sees the private half. Sent by canopy's own chat
    surfaces; leave it out otherwise."""
    #: A fresh UUID the browser chose: bound into the wrap and every envelope as the
    #: conversation's id (`SealedKeyOut.conversation`).
    conversation: uuid.UUID
    public_jwk: dict
    wrap: ConversationKeyWrapIn
    #: Thumbprint of the vault key `wrap` is for.
    recipient_jkt: str


class SessionCreateIn(OwnershipFields, ClosingFields):
    agent_slug: str | None = None
    # An agentless PROJECT chat: the repo checkout to drive. Mutually exclusive
    # with agent_slug.
    project: str = ""
    title: str = ""
    metadata: dict = {}
    # Directed placement at creation time: the runner this new chat should run
    # on. Stashed on session.metadata["requested_runner_id"] and consumed by the
    # session's FIRST send (as long as the session is still unbound) — see
    # send.send_message.
    runner_id: uuid.UUID | None = None
    # Directed placement on a runner FLEET (`harness.fleets`) rather than one of its
    # machines: the server picks the machine by the fleet's own rules
    # (`placement.fleet_member_for`) and the chat stays on it. Ignored with `runner_id`.
    fleet_id: uuid.UUID | None = None
    # What this session was opened from (apps/harness/schemas.ParentIn) — the
    # same as the X-Canopy-Parent-* headers. Optional, never checked.
    parent: ParentIn | None = None
    # A key pair the starter's browser made (`conversation_keys.check_offer`).
    conversation_key: ConversationKeyIn | None = None
    # The agent CLI this conversation runs on, for its whole life (one the agent is
    # set up for, `clis.refusal`). None = its first turn's claim picks the agent's
    # default.
    cli: clis.CliName | None = None


class SendIn(Schema):
    text: str
    # Optional client-generated nonce for idempotent (double-submit-safe) sends.
    client_id: str = ""
    # Directed placement for the turn this send enqueues: "wait" pins to the
    # session's currently bound runner, or a runner UUID string pins to that
    # runner outright. None leaves normal routing/stickiness in charge.
    placement: str | None = None
    # What KIND of work this send is, for source-aware routing.
    # None = the default `canopy_web_chat` (a human typing in the web UI), which
    # a caller cannot spell for itself: `ChatSendOrigin` admits only `api` and `ace_web`,
    # so the server-only sources keep exactly one producer each. ace-web sets
    # `ace_web` here — without it, a delegated run enqueues as `canopy_web_chat`
    # and an `ace_web` routing rule has nothing to match.
    origin: ChatSendOrigin | None = None
    # What this send was made from (ParentIn); recorded on the turn it enqueues.
    parent: ParentIn | None = None
    # "Clear & send": if the session's prompt already holds unsent text, the
    # runner deletes it and delivers this message instead of putting up its
    # collision dialog on a box the sender may not be sitting at. Carried to the
    # runner as `origin_ref["clear_prompt"]`.
    clear_prompt: bool = False
    # Carried as `origin_ref["before_turn_ends"]`; who it works for is `harness.rider_standing`'s.
    before_turn_ends: bool = Field(default=False, description=(
        "For an agent's message only: the working agent needs it before its running turn ends. It then reads it at its "
        "next step, as another agent's words, also in a scheduled turn when you run that agent and both answer to one person. "
        "`queued_behind` in the answer says when it waits all the same."))

    _norm_origin = field_validator("origin")(staticmethod(chat_send_origin))


class PlaceIn(Schema):
    """Body for POST /{session_id}/place — the chat banner's after-the-fact
    directed-placement decision on an already-queued turn."""
    placement: str


class TransferIn(Schema):
    """Body for POST /{session_id}/transfer — move a LIVE session onto another
    runner, history and all.

    Distinct from `place`, which only re-pins a queued turn and leaves the
    binding (and so the next ship, and the next send's stickiness) on the old
    box. This moves the session."""
    # The target runner's UUID. No "wait" spelling here — `place`'s "wait" means
    # "pin to where this session already is", which is the one thing a transfer
    # can never mean.
    runner: str = ""
    # Or a runner FLEET: the server picks its machine (`placement.fleet_member_for`),
    # never the one the session is on. One of `runner` and `fleet` is required.
    fleet: uuid.UUID | None = None
    # What the new box should know beyond the work itself. The source's branch,
    # commits and uncommitted files travel as a snapshot (`handoff.py`) and the
    # prompt describes them server-side, so this carries only what no checkout
    # holds: what shipped, what is still open, what to do next.
    brief: str = ""
    # Continue on another agent CLI its agent is set up for (`harness.clis`): the
    # target starts it fresh from the handoff, never resuming the old CLI's session.
    # The way to move a conversation off a box whose CLI ran out — Claude to Codex
    # or back. None = stay on its own CLI (the target must have it).
    cli: clis.CliName | None = None
    # A turn is running: keep the move and make it when that turn ends, instead of a
    # 409. The session's own agent gets this without asking for it.
    after_turn: bool = False


class HandoffOut(Schema):
    """The work half of a transfer: what the source packed, whether the target
    restored it, and whether the source's task was closed."""
    id: str
    session_id: str
    source_runner: str
    target_runner: str
    # pending (the source is packing) | captured | failed | unreachable (the
    # source was not answering: NO SNAPSHOT) | timed_out | not_asked
    capture_status: str
    capture_note: str = ""
    branch: str = ""
    head: str = ""
    local_commits: int = 0
    staged_files: list[str] = []
    unstaged_files: list[str] = []
    untracked_files: list[str] = []
    # Untracked files deliberately not carried, each with why (a secret's name, too big).
    skipped: list[dict] = []
    snapshot_bytes: int = 0
    # The Claude transcript travelled, and the target was told it resumes it.
    transcript_carried: bool = False
    resume_planned: bool = False
    # The transfer turn: empty while the source is still packing.
    turn_id: str = ""
    # "" (nothing to restore) | pending | restored | mismatch | failed
    restore_status: str = ""
    restore_report: dict | None = None
    # "" (nothing to close) | pending | closed | kept (left open: it holds the
    # only copy of work) | failed
    close_status: str = ""
    close_error: str = ""
    created_at: dt.datetime
    settled_at: dt.datetime | None = None


class HandoffLatencyOut(Schema):
    """Seconds from a transfer's start (`created_at`), over the transfers that got that far. An idle
    session is packed at once and put back when somebody writes: the time between is not counted."""
    count: int
    median_seconds: float | None = None
    p90_seconds: float | None = None


class HandoffProblemOut(Schema):
    """One transfer that lost or risked its work (`handoff_report.problems_of`)."""
    handoff_id: str
    session_id: str
    # The session's workspace (slug), for a link to it.
    workspace: str
    # "" for a sensitive conversation or one whose words its person deleted.
    session_title: str = ""
    source_runner: str = ""
    target_runner: str = ""
    created_at: dt.datetime
    # `handoff_report.PROBLEM_KINDS`, in step order.
    problems: list[str]
    capture_status: str
    restore_status: str = ""
    close_status: str = ""
    # The rows' own words: the capture note, the restore report's error or
    # mismatch, the close error.
    reason: str = ""


class StoppedMovesOut(Schema):
    """Moves of runs that were stopped part way, and how many lost nothing: every file, scratch files
    too, or none to bring."""
    total: int
    whole: int
    #: Of the newest, with none in between that lost something.
    whole_in_a_row: int
    #: How many in a row it takes to stop runs only to free a machine.
    trusted_after: int


class HandoffReportOut(Schema):
    """How transfers went over a window, across the sessions the caller may read.

    `capture`, `restore` and `close` each count every transfer once, so each adds
    up to `total`. Keys: `handoff_report.build`."""
    since: dt.datetime
    until: dt.datetime
    source_runner: str = ""
    target_runner: str = ""
    total: int
    # packed | packing | no_snapshot | superseded
    capture: dict[str, int]
    # The no_snapshot transfers by why: `handoff_report.NO_SNAPSHOT_REASONS`.
    no_snapshot_reasons: dict[str, int]
    # verified | mismatch | failed | pending | none (nothing to restore)
    restore: dict[str, int]
    # closed | pending | failed | kept | none (nothing to close)
    close: dict[str, int]
    time_to_settle: HandoffLatencyOut
    time_to_restore: HandoffLatencyOut
    stopped: StoppedMovesOut
    problem_total: int
    problem_counts: dict[str, int]
    problems: list[HandoffProblemOut]
    problems_truncated: bool = False


class TransferAllIn(Schema):
    """Body for POST /transfer-all — move every open session on one runner to another."""
    # Runner ids or names.
    from_runner: str
    to_runner: str
    # Given to every session's transfer turn, after what its snapshot holds.
    brief: str = ""
    # Only these sessions (ids); empty = every open session on `from_runner` you can write.
    session_ids: list[uuid.UUID] = []
    # List what would move, and why anything would not, without moving it.
    dry_run: bool = False
    # Continue every session on this agent CLI (see `TransferIn.cli`).
    cli: clis.CliName | None = None


class TransferAllResult(Schema):
    session_id: str
    title: str
    session_key: str
    # moved | pending (waiting on the target's admin) | refused (see error) | would_move (dry run)
    status: str
    error: str = ""
    turn_id: str = ""
    handoff: HandoffOut | None = None


class TransferAllOut(Schema):
    from_runner: str
    to_runner: str
    results: list[TransferAllResult]


class ContinueIn(Schema):
    """Body for POST /{session_id}/continue."""
    # What you want done. Blank carries on from where the conversation stands.
    text: str = ""


class ForkIn(OwnershipFields):
    """Body for POST /{session_id}/fork. A person's own fork is theirs; an agent says who owns it."""
    # The message to fork at (`MessageOut.turn_index`). The fork keeps everything
    # up to the end of the turn this message belongs to.
    turn_index: int


class TransferOut(Schema):
    session_id: str
    runner: str
    transferred_from: str
    # The epoch base the target's ordinals now land above — surfaced because it is
    # the observable proof the history was carried rather than dropped.
    index_offset: int
    turn_id: str
    # "moved" — it happened now (the fields above describe it). "pending" — the
    # target belongs to someone else, so a request now waits for one of
    # `approvers`; runner/turn_id are empty until they approve. "after_turn" — a turn
    # is running, so the move is kept and made when it ends; nobody has to do anything.
    status: str = "moved"
    request_id: uuid.UUID | None = None
    approvers: list[str] = []
    # The work: whether the source is packing it (turn_id is empty until it has,
    # at most `handoff.CAPTURE_WAIT`), and what came — or NO SNAPSHOT and why.
    handoff: HandoffOut | None = None


class TransferDecisionIn(Schema):
    note: str = ""


class JoinRequestOut(Schema):
    """A request to be added to a private conversation. Who asked and how it was
    decided; never anything the conversation said."""
    id: uuid.UUID
    session_id: uuid.UUID
    requested_by: str
    requested_by_name: str
    status: str
    decided_by: str = ""
    decided_at: dt.datetime | None = None
    created_at: dt.datetime


class TransferRequestOut(Schema):
    id: uuid.UUID
    session_id: uuid.UUID
    session_title: str
    agent_slug: str
    to_runner: str
    to_runner_id: uuid.UUID
    from_runner: str
    requested_by: str
    brief: str
    # pending | after_turn | approved | declined | cancelled | expired
    status: str
    decided_by: str
    decided_at: dt.datetime | None
    note: str
    created_at: dt.datetime
    # Set when this call carried the move out: an approval, or a request from
    # someone who already administers the target. LAUNCHED, not done — a pinned
    # turn lands within seconds, and the agent picking the thread up is separate.
    transfer: TransferOut | None = None
    # The people who may approve — so a requester knows whom to nudge.
    approvers: list[str] = []


class TurnOutMinimal(Schema):
    """Just enough of a Turn for the /place response — the caller only needs to
    confirm the pin took, not the full harness TurnOut shape."""
    id: uuid.UUID
    status: str
    pinned_runner_id: uuid.UUID | None = None


class MessageAppOut(Schema):
    """MCP Apps: the View a tool result carries."""
    tool_call_id: str
    site: str
    tool: str
    resource_uri: str
    path: str = ""


class MessageSecretRequestOut(Schema):
    """An agent's request for one of its declared secrets (no value — ever)."""
    id: str
    agent: str
    name: str


class MessageOut(Schema):
    #: The row's id — the same id the session socket's snapshot and live frames
    #: carry for it, so a row loaded here and one that arrived live are one row.
    id: str
    turn_index: int
    role: str
    plaintext: str
    content: dict
    author: dict | None = None
    created_at: dt.datetime
    #: MCP Apps: set on a tool_result whose call has a View
    #: — `{tool_call_id, site, tool, resource_uri, path}`. Decided server-side;
    #: a client never guesses which tools have Views.
    app: MessageAppOut | None = None
    #: Set on a tool_result that opened a request for one of the agent's
    #: secrets (`agents.secret_requests.annotate`): the chat shows the seal card.
    secret_request: MessageSecretRequestOut | None = None
    #: A SENSITIVE conversation's words, sealed to the conversation's key (a `cc1:`
    #: envelope, `conversation_keys`): `plaintext` and `content` are metadata, and the
    #: reader's browser decrypts this with `SessionDetailOut.sealed_key`. Only for the
    #: conversation's own people on its chat surfaces (`sensitivity.readable`); null
    #: for every other reader and every ordinary conversation.
    sealed: str | None = None
    #: A line on the person's side of the transcript that no person typed — an
    #: agent's scheduled wake-up, a skill's instructions, a command a trigger ran
    #: (`Message.typed`, the `transcript_read.is_human_input` rule). The chat shows
    #: it on the person's side but not as their words. True or null, never false:
    #: null whenever unsure, so an unjudged line stays the person's.
    automatic: bool | None = None

    @staticmethod
    def resolve_id(obj) -> str:
        if isinstance(obj, MessageOut):  # already built (a response re-validates it)
            return obj.id
        return str(obj.pk)

    # Read off the gate's own attribute, never the row's column: a route that forgot
    # `sensitivity.readable` hands out nothing rather than the ciphertext.
    @staticmethod
    def resolve_sealed(obj) -> str | None:
        if isinstance(obj, MessageOut):  # already built (a response re-validates it)
            return obj.sealed
        return getattr(obj, "readable_sealed", None)

    @staticmethod
    def resolve_automatic(obj) -> bool | None:
        if isinstance(obj, MessageOut):  # already built (a response re-validates it)
            return obj.automatic
        return True if transcript_read.is_automatic(obj) else None


class SealedKeyWrapOut(Schema):
    """The conversation's private key, wrapped to one person's vault key: `{alg:
    "rsa-oaep-4096", kid, wk, n, ct}` to their RSA key, or `{alg: "ecdh-es", epk, n, ct}`
    to their P-256 key (`registry.ts::unwrapKey`)."""
    alg: Literal["rsa-oaep-4096", "ecdh-es", "ecdh-es+mlkem1024"]
    epk: str | None = None
    #: The ML-KEM-1024 ciphertext of a hybrid wrap (`alg` "ecdh-es+mlkem1024",
    #: docs/vault/zk-v2/zk_v2_reference.py §1); absent otherwise.
    kct: str | None = None
    kid: str | None = None
    wk: str | None = None
    n: str
    ct: str


class PreviousKeyOut(Schema):
    """An older version of the conversation's key, kept while a rotation is unfinished: its
    public half and YOUR copy of it (null when you hold none), to open the rows still sealed
    to it."""
    version: int
    public_jwk: dict
    wrap: SealedKeyWrapOut | None = None
    recipient_jkt: str = ""


class SealedKeysetOut(Schema):
    """The reader's own vault keyset — its public half and its seals, never a private
    key — so a surface with no browser session (the embedded panel) can unlock it."""
    user_id: str
    prf_input: str
    exists: bool = True
    public_jwk: dict
    seals: list[dict]


class CampaignRotationOut(Schema):
    """`SealedKeyOut.campaign_rotation` (`agents/credentials/rotation_campaigns.py`)."""
    campaign: str
    reason: str
    required: bool = False
    #: A rotation of this conversation is already under way (its re-seal continues).
    pending: bool = False


class SealedKeyOut(Schema):
    """What the reader's browser needs to read a sensitive conversation
    (`conversation_keys.reader_key`): unlock your vault key, unwrap `wrap`
    (info `canopy-chat/v1/wrap|<conversation>|<your user id>`), then open each
    message's `sealed` with the conversation key."""
    conversation: str
    public_jwk: dict
    #: Your copy of the conversation key; null when nobody has given you one.
    wrap: SealedKeyWrapOut | None = None
    recipient_jkt: str = ""
    #: False when `wrap` was made for a vault key you have since replaced.
    current: bool = False
    keyset: SealedKeysetOut | None = None
    #: How far a fork's copied rows sit below the index their envelopes name: an
    #: envelope at row `turn_index` must say `i == turn_index + d` for d in [0, *these].
    #: Null for a fork made before this was recorded.
    index_offsets: list[int] | None = []
    #: Which version of the conversation's key this is (1 until it is first rotated).
    version: int = 1
    #: What the policy lets a conversation key be, preferred first: a rotation makes the first.
    kem_algs: list[str] = []
    #: Older versions still kept while a rotation is unfinished (oldest first): a row sealed
    #: to one opens with it — a `cc3` RSA row by its `kid`, a `cc1` / `cc2` / ecdh-es row with
    #: the P-256 key. Empty otherwise.
    previous: list[PreviousKeyOut] = []
    #: A rotation campaign wants this conversation's key changed now: the reader's browser,
    #: holding a copy, starts the rotation on open (`conversationRotation.rotateKey`).
    #: `required`: nothing new is taken until it has. Null otherwise.
    campaign_rotation: CampaignRotationOut | None = None


class MessagePageOut(Schema):
    """One backward page of transcript for scroll-back ("Load earlier")."""
    messages: list[MessageOut]
    has_more_before: bool


class AskedSessionPageOut(Schema):
    """One backward page of the one session a review chat was asked about."""
    session_id: uuid.UUID
    messages: list[MessageOut]
    has_more_before: bool


class HumanInputPageOut(Schema):
    """One forward page of what PEOPLE typed into a session, oldest first."""
    messages: list[MessageOut]
    #: Pass back as `?after=` for the next page; null when there is no more.
    next_cursor: int | None = None
    #: "transcript" — canopy's durable rows. "tail" — the session has no durable
    #: rows yet (a local runner session before its backfill), so these come from
    #: the runner's rolling tail: recent only, and never paged.
    source: Literal["transcript", "tail"] = "transcript"


class SlackBindingOut(Schema):
    """The Slack thread a session is connected to (apps/slack/share.py::binding_of)."""
    channel: str
    #: The channel's name (no `#`), when canopy has looked it up; "" otherwise. Show this, not `channel`.
    channel_name: str = ""
    #: A direct message: there is no channel name to show.
    is_dm: bool = False
    thread_ts: str = ""
    #: Opens the thread in Slack's web client; "" when canopy can't build one.
    url: str = ""
    #: Opens the thread in the Slack desktop app (`slack://`); "" likewise.
    app_url: str = ""
    #: True when the session was SHARED into the thread (bind), False for a
    #: thread Slack itself started.
    shared: bool = False


class NoiseSampleOut(Schema):
    session_id: str
    workspace: str | None = None
    turn_index: int
    text: str


class NoiseReportOut(Schema):
    #: Rows matched, and the sessions they sit in.
    matched: int
    sessions: int
    sample: list[NoiseSampleOut]


class NoisePurgeIn(Schema):
    #: Restrict to one session. Omit for all your sessions.
    session_id: uuid.UUID | None = None
    #: Actually delete. Default False: a dry run that deletes nothing.
    apply: bool = False
    #: Example rows to include (clamped to 50).
    sample: int = 5


class NoisePurgeOut(NoiseReportOut):
    applied: bool
    deleted: int


class SessionContentDeletedOut(Schema):
    deleted_at: dt.datetime
    messages: int
    attachments: int
    turns: int


class SessionRunnerFleetOut(Schema):
    """The runner fleet a session runs on, and which of its machines."""
    id: uuid.UUID
    name: str
    #: The fleet's own workspace: where its page is (`/settings/topology/fleets/{id}`).
    workspace: str
    #: The machine (EC2 instance) the session is on.
    instance_id: str
    #: The workspace tree the bound runner serves (a machine runs one runner per tree).
    tree: str


class SessionDelayOut(Schema):
    """A fault the fleet owns on a `working` session (canopy_sessions.feed `delayed`): never
    the person's move, never on their feed or phone; /ide shows it as a muted marker."""
    #: failed | stalled | unpicked.
    kind: str
    #: In a few words: "last turn failed", "no output for 30+ min", "your message was never
    #: picked up".
    why: str
    #: Who holds its failure investigation (the debugger agent's name, or the person it was
    #: handed to); "canopy" when none could be opened.
    handled_by: str
    #: That investigation, or null. A person opens it at `/w/<workspace>/investigations/<id>`
    #: (`GET /api/harness/failure-investigations/{id}/view`).
    investigation_id: int | None = None


class SessionAttentionOut(Schema):
    """Whose move a session is, for one person (canopy_sessions.feed.attention)."""
    #: working | yours | done.
    move: str
    #: Why, in a few words, when it says more than the move: "waiting for <runner>", "your
    #: message is held: …", "stopped partway: send a message to continue", "picking up where
    #: it stopped", "queued", "closed", …; "" otherwise.
    why: str = ""
    #: On `yours`: `asks` (needs an answer or decision) | `finished` (reports work done) | ""
    #: (unknown — never guessed as finished).
    qualifier: str = ""
    #: `yours` because the person must act first: a dialog holds the agent, or their own
    #: unsent text is in the prompt box.
    blocking: bool = False
    #: Something is running right now. False on a `working` session that is only queued,
    #: waiting for a computer, about to be picked up, or delayed.
    running: bool = False
    #: On `working`: a fault the fleet owns, or null.
    delayed: SessionDelayOut | None = None
    #: The agent has said something since the caller last opened it.
    unseen: bool = False


class SessionBundleOut(Schema):
    """One email to a team's address, as the sessions it started share it."""

    key: str
    #: The team's address the email came through, and the team's name.
    address: str
    team: str


class SessionOut(Schema):
    # Set once its person deleted this session's words: the row stays and takes no more.
    content_deleted_at: dt.datetime | None = None
    # A requested full-history ship is still outstanding (the runner has not sent
    # its final chunk). Lets "Load full session" wait on an exact signal rather
    # than on a timer or on rows-stopped-growing, neither of which can tell "still
    # arriving" from "there was nothing more to send".
    backfill_pending: bool = False
    id: uuid.UUID
    agent_slug: str | None
    project: str
    workspace: str
    title: str
    #: The workspace app this conversation belongs to, `"<workspace>/<key>"`: stamped by the
    #: server (never the body) when canopy's own panel on that app's page started it, and it
    #: selects the agent's entry for that app. "" for every other conversation.
    workspace_app: str = ""
    #: The start of the first thing the person typed — what a widget names a
    #: conversation by, since its title is canopy's (`transcript_read.opening_of`).
    #: Empty on a single-session read, which does not annotate it.
    opening: str = ""
    status: str
    created_at: dt.datetime
    # When the session last DID something (binding.last_interacted_at > newest
    # message > created_at). created_at is when canopy first NOTICED a discovered
    # session, which is identical across a report sweep — useless as an age.
    last_activity_at: dt.datetime
    # Liveness (Plan 4) — computed from the RunnerBinding; a web session with no
    # binding is origin="web", running=False, runner_name=None.
    origin: str = "web"
    running: bool = False
    #: A turn that drives it is claimed or running on a reachable runner
    #: (`session_state.turn_in_flight`): a run is in flight, however long it has
    #: been quiet. `running` without it is only the engine's own flag.
    turn_in_flight: bool = False
    #: Turns that drive it still waiting to be claimed: a message sent while it works,
    #: or one waiting for a runner (`session_state.queued_turns`).
    queued_turns: int = 0
    #: Its subagents the runner reports running, counted only while it is running
    #: (`session_state.subagents_running`).
    subagents_running: int = 0
    runner_name: str | None = None
    #: The bound runner's id — a stable key to filter by, where names can repeat.
    runner_id: uuid.UUID | None = None
    #: The macOS user@host the live session belongs to ("" when unbound or unreported,
    #: and for a reader who neither owns the runner nor operates the workspace,
    #: `harness.whose_machine`).
    runner_host: str = ""
    runner_location: str | None = None
    #: The runner fleet the bound runner is a machine of, None for any other runner
    #: or none (`session_row._runner_fleet`): from the binding's current runner, so
    #: it follows the session when a replacement moves it to another machine.
    runner_fleet: SessionRunnerFleetOut | None = None
    #: Whose computer the bound runner is ("" for a cloud runner or none): what
    #: "Runs in" names (`Runner.owner_name`). Told only to the runner's owner and the
    #: workspace's operators (`harness.whose_machine`), "" for every other reader.
    runner_owner_name: str = ""
    #: The runner chosen when the chat was started, until its first turn binds it
    #: there (then `runner_name` says it). None once bound, or when none was chosen.
    requested_runner_name: str | None = None
    #: The emdash project its worktree lives under — the repo for a project chat,
    #: the agent's own repo (its slug) for an agent chat. What /ide groups by.
    emdash_project: str = ""
    # Is the bound runner reachable right now? Carried on the session because a
    # session's own payload is the only place a caller who can see the session is
    # guaranteed to learn this: GET /api/harness/runners/ is scoped to runners the
    # caller PAIRED (apps/harness/api.py::_runner_visibility_q), so an embedder's
    # delegated user sees an empty fleet and could not otherwise tell a stalled
    # chat ("bound runner offline, turn waiting") from a slow one. None = no
    # binding, so there is nothing to be offline.
    runner_online: bool | None = None
    # WHY it is not reachable — `Runner.live_status` verbatim (online / paused /
    # stale / degraded / disconnected / retired), None when unbound. Served beside
    # `runner_online` for the same reason RunnerOut serves `paused` beside
    # `status`: a client that only reads the bool still behaves correctly, but it
    # cannot tell a box a human PARKED from one that fell over — and those want
    # opposite things from the reader (unpause it vs go find out what broke).
    runner_status: str | None = None
    # The bound runner is a laptop parked at its Claude usage cap and this session
    # could not move off it (`cap_pause.held_why`): why, for the runner banner. ""
    # otherwise — a session that moved is no longer bound there.
    held_why: str = ""
    # The bound runner is online but says Claude is not signed in on it
    # (`Runner.signed_out`): it takes no turns, and `runner_online` alone reads
    # it as fine.
    runner_signed_out: bool = False
    # The model the conversation runs on (`opus[1m]`): the one it holds from its
    # first claim (`Session.cli_model`), else its agent's `cli_models`,
    # else the bound box's reported setting, else the server's DEFAULT_CLI_MODELS
    # (`session_row._session_model`) — what the chat sizes the context window by.
    # "" when unbound.
    runner_model: str = ""
    session_key: str = ""
    #: The agent CLI this conversation runs on ("claude-code", "codex"), chosen by its
    #: first claim and never changed; "" until then.
    cli: str = ""
    #: Moved onto `runner_name` and not reported there yet (`staleness.TRANSFER_WINDOW`):
    #: listed, but nothing to drive until the new box picks it up.
    transferring: bool = False
    # This session is blocked on a dialog somebody has to answer. A bool here
    # and the dialog itself on the detail read: the list needs to RANK and badge
    # a waiting session, not render its options. Without it a blocked agent and
    # an idle one are indistinguishable in the list — the "it looks like the
    # session stopped" case.
    waiting_on_you: bool = False
    #: Feed rows only (`?reply=true`): the last message did not reach this emdash
    #: session because its prompt holds unsent text on that box. The card offers
    #: "Discard it and send" (`SendIn.clear_prompt`) only then.
    prompt_blocked: bool = False
    # The runner tried to close this session and could not — why, in a short
    # sentence, and when. "" when no failed close is outstanding. Shown as
    # "Close failed: <reason>" with a Retry (which re-requests the close).
    close_error: str = ""
    #: A runner is reporting an emdash task for this session right now, so a
    #: close deletes that task. False for a cloud session or an unbound web chat,
    #: where a close cancels its turns and archives it.
    runner_reported: bool = False
    close_error_at: dt.datetime | None = None
    # Push on every finished turn, rather than once the chat has gone quiet.
    notify_every_completion: bool = False
    #: It holds a host's sensitive data (`harness.sensitivity`): read back only by
    #: its own people, never shared, exported, mirrored or reviewed.
    sensitive: bool = False
    #: A sensitive conversation only: whether you are one of its people (its
    #: starter, a participant, its contact) — `sensitivity.is_conversation_person`.
    #: Someone else who can list it sees that it exists, never what it says, and
    #: may ask to be added. Null for an ordinary conversation.
    you_are_in_it: bool | None = None
    #: May you move it to another RUNNER (`access.may_move`): you may write in it,
    #: or you administer the box it is on. What a list shows Transfer by. Not
    #: `can_move` (the detail's: may you file it in another workspace or project).
    can_transfer: bool = False
    #: Who started it, by name ("" when a runner or an agent did): a list shows a
    #: private conversation by this, since it keeps no title. Not content.
    started_by_name: str = ""
    #: The session is the reader's own: they started it, it was found on their own
    #: box and is not an agent's own work (`access.sessions_of_q`), a schedule they set
    #: up fired it, an email they sent an agent started it, or an agent dispatched it from one of those (`access.started_by_you_among`).
    started_by_you: bool = False
    #: Who "you" is in `started_by_you` and every other "you" here: the login that made this read, by email. An
    #: agent reads as itself, so false says nothing about the person it works for; who started a session is
    #: `started_by` on `GET /{id}/info`.
    started_by_you_is_about: str = ""
    #: The page it was started on: the `resource` its page first declared, set once
    #: (`Session.origin_resource`). "" when it was not started on a page that names one.
    origin_resource: str = ""
    # The supervisor feed's two fields, filled only when the list is asked for
    # them (`?reply=true`) — every other list caller would pay for text it never
    # shows. The agent's most recent reply, WHOLE — sent only when it is the
    # person's turn (agent spoke last, or a dialog is waiting), which is all the
    # feed renders — and whether the agent had the last word.
    last_reply: str = ""
    agent_spoke_last: bool = False
    # The mode (`manual` / `auto`) and origin of the FIRST claimed turn that drove
    # this session, on every row; "" when no turn has been claimed. Lets the feed
    # hold back work an agent did on its own, and the list label each card.
    turn_mode: str = ""
    turn_origin: str = ""
    # The team email this session answers, on list rows only: the sessions with the same
    # `bundle.key` are one email to a team's address, one session per agent, and a list
    # shows them as one bundle (canopy_sessions/team_mail.py).
    bundle: SessionBundleOut | None = None
    # The box that claimed the newest turn driving this session; None before any
    # claim. A caller's confined turn is never bound to its box (the cloud runner
    # skips record-session so nothing resumes into it), so such a session has no
    # `runner_name`: a list reads this instead of printing a placeholder.
    turn_runner_name: str | None = None
    # Is this session on the CALLER's supervisor feed — `?reply=true` reads only, read off
    # `attention` (canopy_sessions.feed.on_feed). "waiting" = it is (its move is `yours`);
    # "parked" = it waits on the CALLER's own paused/offline runner (grouped into one notice
    # per runner, never a card); "not_yours" = it is `yours`, but the caller may not act in
    # it (someone else's runner or conversation); "" = otherwise.
    feed_status: str = ""
    # Whose move it is, for the caller — `?reply=true` reads only (null otherwise). The ONE
    # status /ide, the session panel, the feed and every push read (canopy_sessions.feed).
    attention: SessionAttentionOut | None = None
    # What the agent said when it last handed back (`asks` | `finished` | ""): the raw
    # signal `attention.qualifier` reads, which counts only for the turn it was set in.
    handback: str = ""
    # Whether it closes itself when its work is finished (`close_policy`): true, false (it
    # stays open until a person closes it), or null when nobody said.
    close_when_finished: bool | None = None
    # What this conversation's host requires of the runner it runs on (e.g.
    # `sensitive_data`), so placement offers only runners whose `flags` include every one.
    # A malformed stored value comes back as an entry no runner can declare.
    runner_requirements: list[str] = []
    # Who opened it (a member's email; null for a contact's or a runner-discovered
    # session) and WHAT created it — the same record as TurnOut.provenance.
    created_by: str | None = None
    provenance: dict = {}
    parent_turn_id: uuid.UUID | None = None
    parent_session_id: uuid.UUID | None = None
    parent_task: str = ""
    parent_claude_session: str = ""
    #: How it stands to `parent_session`: dispatch | branch | fork, "" for none (lineage.py).
    relation: str = ""
    #: Who drives it to done (apps/canopy_sessions/ownership.py): `managed` by an agent
    #: (`owner_agent_slug`'s; it reports back to its parent), `handoff` to `handoff_to` (an
    #: email) for `handoff_reason`, `own` (work canopy started: `owner_agent_slug`'s own),
    #: or "" (a person's own conversation, or older than the rule).
    ownership: str = ""
    handoff_to: str | None = None
    handoff_reason: str = ""
    #: The agent that drives it: its parent turn's, or for `own` the one running it.
    owner_agent_slug: str | None = None
    #: What the orphan reaper or the turn-end settle decided: "" | reaped | needs_judgment |
    #: settled; and when.
    reap_state: str = ""
    reaped_at: dt.datetime | None = None
    # What the session DID, folded from its transcript as it was ingested: cwd(s),
    # repos, remotes, branches, PRs created/merge-requested, edited directories,
    # MCP tool counts. Shape and limits: apps/canopy_sessions/activity.py. The
    # list filters `?repo=`, `?branch=`, `?pr=` read it.
    activity: dict = {}
    # The Slack thread this session talks to — replies there reach it and its
    # replies post there — or null. Cleared by POST /slack/detach.
    slack: SlackBindingOut | None = None


class SessionSearchPageOut(Schema):
    """One page of a newest-activity-first walk over every visible session."""
    sessions: list[SessionOut]
    #: Opaque. Pass back as `?cursor=` (with the same filters) for the next
    #: page; null when the walk is complete.
    next_cursor: str | None = None


class SessionAudienceOut(Schema):
    """Who can see this session, in one line, from the same pieces as the session ACL."""
    label: str = Field(description='Who it is visible to, e.g. "Only you", "Everyone on this email thread (4)".')
    extras: list[str] = Field(default_factory=list,
                              description='Who else may, e.g. "Trellis may review (coaching)".')
    count: int = Field(description="How many people in the workspace can read it.")


class SessionMoveOut(Schema):
    """What the chat says about moving it to another machine (`transfer_requests.shown_in_chat`)."""

    # `waiting`: made when the running turn ends. `not_moved`: the last one asked for was not made; `text` says why.
    state: Literal["waiting", "not_moved"]
    text: str
    # For `cancel_transfer_request`, when `can_cancel`.
    request_id: uuid.UUID
    can_cancel: bool


class SessionDetailOut(SessionOut):
    messages: list[MessageOut]
    move: SessionMoveOut | None = None
    # A fault the fleet owns on this session, for the caller (`feed.move_of`'s `delayed`,
    # the same fact the list row's `attention.delayed` and the /ide marker show), or null.
    # The session page links its investigation from here.
    delayed: SessionDelayOut | None = None
    # The dialog itself, when `waiting_on_you`. Same payload shape whichever
    # half found it (transcript or screen read), so a client never grows two
    # readers — see canopy_transcript.questions.
    menu: dict | None = None
    # What the session's subagents are doing, one per `Agent` call
    # (`RunnerBinding.subagents`), from the same reader as the socket snapshot.
    subagents: list[dict] = []
    # Where the ask this session is waiting on currently stands — the same
    # projection Slack renders as a thread line and the chat kit as a status
    # (apps/harness/turn_status.py). Carried here as well as on the socket for
    # the same reason `menu` is: a client that reconnects, or one that only
    # reads over REST, still has to be able to tell "queued behind an offline
    # runner" from "working on it". Null when nothing has been asked yet.
    turn_status: dict | None = None
    # Your role here (owner / editor / viewer), from the one ACL
    # (canopy_sessions.access). The page reads it to decide whether to offer
    # sharing and the composer — the server enforces both regardless.
    my_role: str | None = None
    # Whether you may bring someone new in (`access.can_add_people`): the chat's
    # owner, or the agent's owner when they are in it.
    can_add_people: bool = False
    # Who can see this, from the same pieces as the ACL (`canopy_sessions.audience`).
    audience: SessionAudienceOut | None = None
    #: A private conversation you are not in: your latest request to be added
    #: (`pending` / `declined` / …), or "" when you have not asked.
    your_join_request: str = ""
    # May YOU move this session to another workspace (`POST /{id}/move`)? The
    # person whose session it is — its creator, or for a runner-discovered one
    # the runner's owner — and never an agent's session (canopy_sessions.filing).
    # The page offers "Move to workspace…" only when this is true and you can
    # edit in more than one workspace; the server enforces it regardless.
    can_move: bool = False
    # Is this session's content yours to delete (`DELETE /{id}/content`)? The person whose
    # session it is (`access.owns_words`). The page offers the action on this alone; other
    # refusals (a live turn, someone else in the conversation) come back from the route.
    can_delete_content: bool = False
    # Tail-first cursor: the transcript ships the last N messages by default;
    # these tell the client whether earlier history exists and where the loaded
    # window starts, for scroll-back / "load full". See transcript_read.SESSION_TAIL_DEFAULT.
    has_more_before: bool = False
    oldest_loaded_turn_index: int | None = None
    # A SENSITIVE conversation's key, as you read it: null for an ordinary one, and
    # for anyone not in it (`sensitivity.sealed_key_for`).
    sealed_key: SealedKeyOut | None = None


class SessionBindingInfoOut(Schema):
    """The runner side of a session, for Session info: where it lives right now
    and how the runner names it. Every field is the binding's own, unprocessed."""
    runner_id: uuid.UUID | None = None
    runner_name: str | None = None
    runner_kind: str | None = None
    #: The macOS user@host whose emdash holds the session.
    host: str = ""
    #: The emdash project and task — the pair the runner resolves a transcript by.
    emdash_project: str = ""
    session_key: str = ""
    #: The reuse key a turn is matched to this session by (`<target>:<turn>`, a
    #: chat's own id, a phone topic).
    thread_key: str = ""
    #: The Claude session (the .jsonl stem) the transcript rows came from.
    transcript_id: str = ""
    task_uid: str = ""
    agent_task_ext_id: str = ""
    status: str = ""
    agent_status: str = ""
    summary: str = ""
    transferred_at: dt.datetime | None = None
    transferred_from_name: str | None = None
    reported_at: dt.datetime | None = None
    live_seen_at: dt.datetime | None = None
    last_interacted_at: dt.datetime | None = None
    updated_at: dt.datetime | None = None


class SlashCommandOut(Schema):
    """A command the composer offers as `/name`."""

    name: str
    description: str = ""
    # What the command takes, shown after the name while it is typed.
    args_hint: str = ""
    # agent (the agent's launchable skill), user, plugin or acp (what the box found).
    source: str = ""


class GithubIdentityOut(Schema):
    """Whose GitHub identity this session's turns borrow (`delegations.session_identity`)."""
    #: The agent's slug; "" when none.
    agent: str = ""
    #: `agent` (an agent chat), `repo_default` (an agentless repo chat; the repo's default
    #: agent, `RepoIdentity`) or `none` (turns get no GitHub token).
    source: Literal["agent", "repo_default", "none"] = "none"
    #: The repo whose default it is, for `repo_default` and `none`.
    repo: str = ""


class OwnershipEventOut(Schema):
    """One entry of a session's ownership log: who (`actor`: an email, an agent's slug,
    or `canopy` for the reaper), what (`kind`: created, take_over, hand_off, hand_back,
    closed, reaped, needs_judgment), from and to which mode, to whom, why, when."""
    kind: str
    at: dt.datetime
    actor: str
    from_ownership: str = ""
    to_ownership: str = ""
    handoff_to: str | None = None
    reason: str = ""


class ChildSessionOut(Schema):
    """A child session of this one that you can read."""
    id: uuid.UUID
    title: str
    status: str
    relation: str = ""
    ownership: str = ""
    handoff_to: str | None = None
    owner_agent_slug: str | None = None
    reap_state: str = ""
    created_at: dt.datetime


class CarriedApprovalOut(Schema):
    """A turn an agent dispatched from this session carrying the yes of the person in it
    (`harness.dispatch_approval`): to which agent, whose yes, for what, when."""
    turn_id: uuid.UUID
    agent_slug: str = ""
    approved_by: str = ""
    dispatched_by: str = ""
    scope: str = ""
    at: dt.datetime


class OwnershipIn(Schema):
    """Take over (`handoff` to yourself, from a `managed` child), hand off (`handoff` to
    `handoff_to`, an email or user id, with a one-line `reason`), or hand back
    (`managed`, by the person it was handed to)."""
    ownership: Ownership
    handoff_to: str | int | None = None
    reason: str | None = Field(default=None, max_length=300)


class LineageStatsRowOut(Schema):
    """One owning agent's child sessions: dispatched (by mode) and take-overs since `since`;
    closed by the parent's own agent, reaped, refused for ownership or the spawn caps since
    `since`; and, now, the orphans still open, those waiting on a judgment, and the handoffs
    open longer than `SESSION_HANDOFF_STALE`."""
    agent_slug: str
    dispatched_managed: int = 0
    dispatched_handoff: int = 0
    closed_by_parent: int = 0
    orphaned: int = 0
    reaped: int = 0
    needs_judgment: int = 0
    handoffs_open_stale: int = 0
    take_overs: int = 0
    #: Unattended top-level sessions the turn-end settle archived, and handed to a person.
    settled: int = 0
    settle_handoffs: int = 0
    #: Stale handoffs nudged (one each).
    nudges: int = 0
    spawn_cap_refusals: int = 0
    ownership_refusals: int = 0


class SweepRunIn(Schema):
    """Run the orphan reaper by hand. `dry_run` says what it would do and changes nothing.
    `session_ids` narrows it; `ignore_ttl` takes an orphan however briefly idle (its parent
    turn must still be over and nothing running)."""
    dry_run: bool
    session_ids: list[uuid.UUID] | None = Field(default=None, max_length=500)
    ignore_ttl: bool = False


class PullRequestIn(Schema):
    repo: str = Field(max_length=200, description="owner/name; a public repository")
    number: int = Field(ge=1, le=2_000_000_000)


class PullRequestWatchIn(PullRequestIn):
    until: Literal["merged", "deployed"] = Field(
        default="merged", description="`deployed` goes on after the merge, until a deploy that began later finished")
    workflow: str = Field(default="deploy-labs.yml", max_length=100,
                          description="The deploy workflow's file name, for `deployed`")
    hours: int = Field(default=6, ge=1, le=24, description="Start the conversation again after this long whatever "
                                                           "happened")


class PullRequestSeenIn(PullRequestIn):
    until: Literal["merged", "deployed"] = Field(description="What you read: it is merged, or a deploy of it went well")
    workflow: str = Field(default="deploy-labs.yml", max_length=100,
                          description="The deploy workflow's file name, for `deployed`")


class PullRequestWatchOut(Schema):
    """`watching: true`: end your turn, and canopy starts this conversation's next one. `false`: there is nothing to
    wait for, and `outcome` says how it stands (merged | closed | conflict | check_failed)."""
    watching: bool
    outcome: str = ""
    link: str
    until: str
    expires_at: dt.datetime | None = None
    note: str


class WorkflowRunWatchIn(Schema):
    repo: str = Field(max_length=200, description="owner/name; a public repository")
    run_id: int = Field(ge=1, lt=2**63, description="The run's number, as in its address: /actions/runs/<run_id>")
    hours: int = Field(default=6, ge=1, le=24, description="Start the conversation again after this long whatever "
                                                           "happened")


class WorkflowRunWatchStopIn(Schema):
    repo: str = Field(max_length=200)
    run_id: int = Field(ge=1, lt=2**63)


class WorkflowRunWatchOut(Schema):
    """`watching: true`: end your turn, and canopy starts this conversation's next one. `false`: the run is over, and
    `outcome` says how (run_passed | run_failed)."""
    watching: bool
    outcome: str = ""
    link: str
    expires_at: dt.datetime | None = None
    note: str


class WakeUpIn(Schema):
    #: The gap from 0 to 5 is in the schema, so a caller sees it before asking (and the contract fuzz honours it).
    minutes: Annotated[int, Field(ge=0, le=0)] | Annotated[int, Field(ge=5, le=24 * 60)] = Field(
        description="How long from now, 5 minutes to 24 hours; wait for less than that in this turn. 0 takes back the "
                    "time you set")

    @field_validator("minutes", mode="before")
    @classmethod
    def _false_is_not_zero(cls, value):
        # Not `strict`: that also refuses 5.0, which JSON Schema calls an integer.
        if isinstance(value, bool):
            raise ValueError("a number of minutes")
        return value


class WakeUpOut(Schema):
    #: Null when none is set (0 minutes).
    at: dt.datetime | None = None
    note: str


class PullRequestWatchStoppedOut(Schema):
    stopped: bool


class OwnChatNoteIn(Schema):
    session_id: uuid.UUID = Field(description="Your other chat, the one to leave the note in")
    text: str = Field(description="What it needs to know, in at most 1000 characters. Kept as data: it asks for "
                                  "nothing and approves nothing")


class OwnChatNoteAskedOut(Schema):
    #: Nothing is passed on yet: the person has been asked.
    status: Literal["waiting_for_their_yes"]
    #: The page the person reads it on and answers. Canopy has sent it to them too.
    approve_url: str
    secrets_removed: int = 0
    note: str


class OwnChatNoteOut(Schema):
    """A note from another chat of the same agent with you, which you passed on. `state`: waiting (its agent has not
    been given it), shown, or expired (it waited too long and is no longer given to it)."""
    id: int
    text: str
    written_at: dt.datetime
    passed_on_at: dt.datetime
    shown_at: dt.datetime | None = None
    state: Literal["waiting", "shown", "expired"]
    #: Null when you may not open it any more.
    from_session_id: uuid.UUID | None = None


class OwnChatNoteToAnswerOut(Schema):
    """A note for this chat that waits for your yes. Its words are on its approval's page only."""
    id: int
    written_at: dt.datetime
    approval_id: int


class ScheduleResultIn(Schema):
    text: str = Field(description="The result, in at most 4000 characters: what you found or did, in plain words")


class ScheduleResultPostedOut(Schema):
    status: Literal["posted"]
    secrets_removed: int = 0
    note: str


class ScheduleResultOut(Schema):
    """What a run of a schedule you set up in this chat posted here: automatic, written by the agent."""
    id: int
    schedule_name: str
    text: str
    posted_at: dt.datetime
    #: When the chat's agent was first given it. Null: not yet.
    shown_at: dt.datetime | None = None


class OwnChatNotesOut(Schema):
    #: The ones you passed on, newest first.
    notes: list[OwnChatNoteOut]
    #: The ones that wait for you. Only ever filled for you in your own browser: a token gets an empty list.
    waiting_for_you: list[OwnChatNoteToAnswerOut] = []
    #: What runs of the schedules you set up in this chat posted here, newest first.
    schedule_results: list[ScheduleResultOut] = []


class SettleRunIn(Schema):
    """Settle the finished unattended top-level sessions active since `since` (default 24h
    ago), optionally one agent's (`agent`, a slug)."""
    dry_run: bool
    since: dt.datetime | None = None
    agent: str = Field(default="", max_length=100)


class DryRunIn(Schema):
    dry_run: bool


class SweepRowOut(Schema):
    """One session a sweep looked at. `title` is blank unless you may read the session.
    `action`: reaped | needs_judgment | settled | handed_off | investigated | left_open | skipped |
    nudged."""
    id: uuid.UUID
    title: str = ""
    agent: str = ""
    action: str
    why: str = ""


class SweepRunOut(Schema):
    dry_run: bool
    counts: dict[str, int] = {}
    rows: list[SweepRowOut] = []


class SweepStateIn(Schema):
    enabled: bool
    reason: str = Field(default="", max_length=300)


class SweepStateOut(Schema):
    """A sweep's kill switch. `configured`: whether this deployment runs it at all (its
    setting), apart from the switch."""
    sweep: str
    enabled: bool
    reason: str = ""
    changed_by: str | None = None
    changed_at: dt.datetime | None = None
    configured: bool = True


class LineageStatsOut(Schema):
    since: dt.datetime
    agents: list[LineageStatsRowOut]


class SessionClosingOut(Schema):
    """Whether the session closes itself, and what it is waiting for."""
    enabled: bool | None = None
    set_at: dt.datetime | None = None
    #: The kind of work it is for (`brain_finding`, `readiness_drill`), "" for none named.
    work_kind: str = ""
    #: What the end-of-turn check would do now, and why. "" unless `enabled` on an open session.
    now: str = ""


class StartedByOut(Schema):
    """Who started a session, the same for every reader (`SessionOut.started_by_you` is about the reader)."""
    #: person | agent | visitor | canopy (a schedule, an alarm, a readiness check: nobody asked, or who pressed
    #: Run now is in a record this reader may not see) | unknown. An agent signed in as a person is `agent`.
    kind: str = "unknown"
    #: Their name; "" for canopy, when nobody is recorded, or when this reader may not see which agent.
    name: str = ""
    #: Whom an agent was working for or signed in as, or who set up the schedule that ran. They did not start it.
    for_name: str = ""


class SessionInfoOut(Schema):
    """Everything canopy stores about a session, in one read — for the Session
    info panel. `session` is the same shape the list and detail reads serve."""
    session: SessionOut
    #: Who started it: read this, not `session.started_by_you`, to say so to someone else.
    started_by: StartedByOut = StartedByOut()
    #: What started it and where it belongs (the host's linkage, e.g. {"opp_slug": ...}, the
    #: site, the requirements): `api.INFO_METADATA_KEYS`, never canopy's own bookkeeping.
    metadata: dict = {}
    #: The contact a visitor's session belongs to, by display name; null for a member's.
    contact: str | None = None
    updated_at: dt.datetime
    #: Null when no runner has ever backed it (an unsent web chat).
    binding: SessionBindingInfoOut | None = None
    #: Every turn that drove this session, newest first, at most `turns_limit` —
    #: who asked, through which credential and client, in which mode, on which
    #: runner. Content you may not read is blanked (`content_hidden`), as on the
    #: turn routes.
    turns: list[TurnOut] = []
    turn_count: int = 0
    turns_limit: int = 0
    participant_count: int = 0
    message_count: int = 0
    github_identity: GithubIdentityOut = GithubIdentityOut()
    #: Its ownership log, oldest first (apps/canopy_sessions/ownership.py).
    ownership_log: list[OwnershipEventOut] = []
    #: Whether it closes itself when finished (apps/canopy_sessions/close_policy.py).
    closing: SessionClosingOut = SessionClosingOut()
    #: Its child sessions you can read, newest first.
    children: list[ChildSessionOut] = []
    #: The approvals agents carried out of this session into work they dispatched, newest first.
    carried_approvals: list[CarriedApprovalOut] = []


class StandingOut(Schema):
    relationship: str
    permissions: list[str] = []
    agent_role: str | None = None
    source: str = ""
    via: str = ""


class ProfileOut(Schema):
    #: whole_agent | read_mode | host_site | app_entry | session_review | deny_all | no_agent.
    kind: str
    name: str = ""
    site: str | None = None
    #: `<workspace>/<app key>` an app entry is bound to.
    app: str | None = None
    description: str | None = None
    entry: str | None = None
    #: Null when nothing is enumerated: `kind` alone says what it is. Empty denies.
    tools: list[str] | None = None
    bash: list[str] | None = None
    read_paths: list[str] | None = None
    write_paths: list[str] | None = None
    data: str | None = None
    default_profile_version: int | None = None


class CredentialLineOut(Schema):
    name: str
    kind: str
    #: yes | no | pending. Never a value.
    gets: str
    why: str = ""


class ReviewOut(Schema):
    #: manual | auto | pending (it needs the claim), or null for a turn with no agent.
    mode: str | None = None
    basis: str = ""
    manual_only: bool = False
    may_request_auto: bool = False
    may_pin_runner: bool = False


class RefusalOut(Schema):
    code: str
    why: str
    how_to_fix: str = ""
    who_can_fix: str = ""


class TraceEntryOut(Schema):
    rule: str
    outcome: str
    detail: str = ""


class TurnContextOut(Schema):
    """What one turn may do, and why."""
    standing: StandingOut
    #: full | confined | refused.
    access: str
    basis: str
    #: Null only when refused.
    profile: ProfileOut | None = None
    session_key_suffix: str = ""
    credentials: list[CredentialLineOut] = []
    review: ReviewOut
    stamped: str | None = None
    refusal: RefusalOut | None = None
    trace: list[TraceEntryOut] = []


class SnapshotRunnerOut(Schema):
    id: str
    name: str
    kind: str


class TurnSnapshotOut(TurnContextOut):
    """What a turn ran as, stored when it happened."""
    version: int
    #: claim | enqueue | open.
    moment: str
    recorded_at: dt.datetime
    runner: SnapshotRunnerOut | None = None
    #: The profile a refused turn named, which nothing else keeps.
    requested: str | None = None
    #: What an admission rule did about it, when one did.
    admission: dict | None = None
    #: The profile it waited in the queue under ("" for the whole agent), when the rules had changed by its claim
    #: and it ran on, or was refused by, what they said then. None when nothing changed.
    queued_as: str | None = None


class SessionContextOut(Schema):
    """The durable facts of a conversation, whoever is asking."""
    session_id: str | None = None
    agent: str | None = None
    workspace: str | None = None
    channel: str = ""
    runner_requested: str | None = None
    runner_bound: str | None = None
    site: str = ""
    #: `<workspace>/<app key>` when the conversation was started from a workspace app's chat panel.
    app: str = ""
    #: Blank for a reader outside a sensitive conversation.
    page: str = ""
    sensitive: bool = False
    sensitive_requirement: str = ""
    #: Whose conversation it is when its runner session is confined to what one caller may do: their name, ""
    #: when its turns name nobody. Null for every other conversation.
    caller: str | None = None
    is_review: bool = False
    review_of: str | None = None      # the session a review chat reviews
    audience: dict = {}
    participants: list[dict] = []
    session_grants: list[dict] = []
    send_blocks: list[dict] = []


class SessionContextsOut(Schema):
    session_context: SessionContextOut
    #: What would happen if you sent a message now. Null when `withheld` says why.
    turn_context: TurnContextOut | None = None
    withheld: str = ""


class TurnRanAsOut(Schema):
    """What one turn ran as, beside what the rules say now."""
    turn_id: uuid.UUID
    #: recorded | not_recorded (a turn older than the record, or none canopy ran) |
    #: unavailable (canopy could not build it) | withheld (`note` says why).
    status: str
    ran_as: TurnSnapshotOut | None = None
    #: The same asker and the same ask, resolved on this read. Nothing is stored and its turn mode is `pending`.
    now: TurnContextOut | None = None
    #: The two give a different access or profile.
    differs: bool = False
    note: str = ""


class QueuedBehindOut(Schema):
    """The turn a send waits behind: the agent reads the message only when it ends."""
    turn_id: uuid.UUID
    #: When that turn started (claimed), else when it was queued.
    since: dt.datetime


class SendOut(Schema):
    turn_id: uuid.UUID | None
    message: MessageOut
    #: Set when the message waits behind a turn already running in the session, which this
    #: session's runner cannot deliver into: the agent sees it only when that turn ends.
    queued_behind: QueuedBehindOut | None = None
    #: What the sender should know about where the message went (an agent they may not use, a
    #: file it names that did not come with it, a wait, or a managed child messaging a session other than its parent).
    #: "" when nothing.
    note: str = ""


class SessionNotifyIn(Schema):
    every_completion: bool


class SessionTitleIn(Schema):
    #: The new title. Blank clears it, so the session is named again the way an
    #: untitled one is (its emdash task, or its first message).
    title: str = Field(max_length=200)


class SessionMoveIn(Schema):
    #: The workspace slug to file this session in. You must be an editor there.
    workspace: str


class ParticipantCandidateOut(Schema):
    """Someone you could add to this chat: a member of its workspace not yet in it."""
    user_id: int
    email: str
    display_name: str
    #: An agent's own login: the agent's slug, so the picker can say it is an agent.
    agent_slug: str = ""


class ParticipantOut(Schema):
    """Someone explicitly given this chat. The creator is its owner."""
    user_id: int
    email: str
    display_name: str
    role: str
    joined_at: str | None = None
    #: A sensitive conversation only: they hold no copy of its key for their current
    #: vault key (given it before it became sensitive, or their vault key changed), so
    #: they cannot read it and are not on its live socket. Anyone in it can give them
    #: one from their browser (`POST /{id}/key-copies`).
    needs_key: bool = False
    #: An agent's own login holding its agent's TEST vault key, not a person's key
    #: (`apps/agents/credentials/login_test_key.py`).
    test_key: bool = False
    #: Only to someone who may add people to this chat: they can read it but could not take a turn in it now, and
    #: why, said about them. None when they could.
    turn_refusal: RefusalOut | None = None
    #: The agent whose access list fixes that, when you may add a line to it.
    access_list_agent: str | None = None


class SealedKeyWrapIn(Schema):
    """A sensitive conversation's key, wrapped in your browser to the person you add:
    `{alg: "rsa-oaep-4096", kid, wk, n, ct}` to their RSA-4096 key once its binding
    verifies (info `v3_info("canopy-chat/v1/wrap|<conversation>|<their user id>", alg)`), else
    `{alg: "ecdh-es", epk, n, ct}` to their P-256 key (info
    `canopy-chat/v1/wrap|<conversation>|<their user id>`); and the thumbprint of their P-256
    vault key, which names their keyset (`GET /{id}/participants/recipient`)."""
    alg: Literal["rsa-oaep-4096", "ecdh-es", "ecdh-es+mlkem1024"]
    epk: str | None = None
    #: The ML-KEM-1024 ciphertext of a hybrid wrap (`alg` "ecdh-es+mlkem1024",
    #: docs/vault/zk-v2/zk_v2_reference.py §1); absent otherwise.
    kct: str | None = None
    kid: str | None = None
    wk: str | None = None
    n: str
    ct: str
    recipient_jkt: str


class ParticipantAddIn(Schema):
    """Give a teammate this chat. They must already be in its workspace. In a
    sensitive conversation `wrap` is their copy of its key, made in your browser;
    required unless they already hold a current one."""
    email: str
    role: Literal["editor", "viewer"] = "editor"
    wrap: SealedKeyWrapIn | None = None


class KeyCopyIn(Schema):
    """Someone already in a sensitive conversation, given their copy of its key from your
    browser: `wrap` is the key wrapped to their current vault key
    (`GET /{id}/participants/recipient`)."""
    user_id: int
    wrap: SealedKeyWrapIn


class MyKeyCopyOut(Schema):
    """One sensitive conversation whose key you hold a copy of: what your browser needs
    to re-wrap it to a new vault key, and enough to name it to you."""
    session_id: str
    conversation: str
    #: Which version of the conversation's key this copy is of (several while a rotation
    #: is unfinished); sent back with its re-wrapped copy.
    version: int = 1
    public_jwk: dict
    wrap: dict
    recipient_jkt: str
    agent_name: str = ""
    workspace: str = ""
    started_at: dt.datetime | None = None


class PersonKeysFields(Schema):
    """A person's RSA-4096 key, bound by their P-256 key, and the algs the policy lets a
    copy of a conversation key to them be wrapped with (preferred first): a browser wraps
    "rsa-oaep-4096" to the RSA key once the binding verifies (`writers.kemFor`)."""
    rsa_public_jwk: dict | None = None
    rsa_kid: str = ""
    rsa_binding: dict | None = None
    kem_algs: list[str] = []
    #: What a NEW conversation key may be, preferred first: the browser makes the first.
    conversation_kem_algs: list[str] = []


class MyVaultKeyOut(PersonKeysFields):
    """Your vault key's public half (`GET /my-vault-key`)."""
    user_id: str
    public_jwk: dict
    jkt: str
    #: The keyset to open it with in your browser (`sealed_key.keyset`'s shape: public half
    #: and seals, never a private key), so a browser that has not opened it before derives
    #: its public half itself before wrapping a new chat's key to it. Only to your own
    #: browser (canopy's page or the panel's frame); null otherwise.
    keyset: dict | None = None


class MyKeyCopyIn(Schema):
    session_id: uuid.UUID
    #: The key version this copy is of (`MyKeyCopyOut.version`).
    version: int = 1
    wrap: ConversationKeyWrapIn
    recipient_jkt: str


class MyKeyCopiesIn(Schema):
    """Your copies of your conversations' keys, re-wrapped in your browser to the vault
    key you just set up (`PUT /api/vault/keyset` with `replace`)."""
    copies: list[MyKeyCopyIn]


class MyKeyCopiesOut(Schema):
    stored: int


class ParticipantRecipientOut(PersonKeysFields):
    """The vault key to wrap a sensitive conversation's key to, for the person you
    are about to add."""
    user_id: int
    email: str
    public_jwk: dict
    jkt: str
    #: The key is an agent login's TEST vault key, not a person's.
    test_key: bool = False


class KeyRotationWrapIn(Schema):
    """The new conversation key, wrapped in your browser to one person's vault key."""
    user_id: int
    wrap: SealedKeyWrapIn


class KeyRotationIn(Schema):
    """A new RSA-4096 key for this conversation, made in your browser: its public half, and
    its private half (PKCS#8) wrapped to every person who holds a copy of the current key
    and is still in the conversation (`GET …/conversation-key/rotation`'s `recipients`)."""
    public_jwk: dict
    wraps: list[KeyRotationWrapIn]


class KeyVersionOut(Schema):
    version: int
    alg: str
    kid: str
    created_at: dt.datetime | None = None


class RotationMessageOut(Schema):
    """A row still sealed to an older key: your browser opens it and seals it again, as
    `cc3`, to the newest key, keeping its `c`, `i` and `r`."""
    id: int
    turn_index: int
    role: str
    sealed: str


class RotationAttachmentOut(Schema):
    """A sent file whose people's copy is still sealed to an older key: its sealed name, and
    where its sealed bytes are read (`blob_url`)."""
    id: uuid.UUID
    uploaded_by: int | None = None
    sealed_name: str
    blob_url: str


class KeyRotationOut(Schema):
    """Where a conversation's key rotation stands (`key_rotation.page`): its key versions,
    newest last; whether a rotation is unfinished; how many rows and sent files are still
    under an older key; the next page of them; and who a new rotation must wrap to."""
    version: int
    versions: list[KeyVersionOut]
    pending: bool
    messages_left: int
    attachments_left: int
    messages: list[RotationMessageOut] = []
    attachments: list[RotationAttachmentOut] = []
    recipients: list[ParticipantRecipientOut] = []


class ConversationResealMessageIn(Schema):
    id: int
    sealed: str


class ConversationResealIn(Schema):
    """Rows re-sealed in your browser to the newest key (at most a page)."""
    messages: list[ConversationResealMessageIn]


class ConversationResealOut(Schema):
    resealed: int
    #: Rows already re-sealed (by you or someone else) or changed since: left alone.
    skipped: int
    #: The rotation is over: the older key and every copy of it are gone.
    finished: bool


class StreamStateOut(Schema):
    """Whether the bound runner is being asked to stream this session live."""
    streaming: bool


class BackfillStateOut(Schema):
    """ready = already server-full; requested = runner asked; unavailable = offline."""
    status: str


class AttachmentOut(Schema):
    """An uploaded attachment. Carries no URL — the client builds the content
    path from the id, so there is no signed link to expire or leak."""

    id: uuid.UUID
    filename: str
    content_type: str
    size_bytes: int
    message_id: str | None = None

    @staticmethod
    def resolve_message_id(obj) -> str | None:
        return str(obj.message_id) if obj.message_id else None


class SealedAttachmentOut(Schema):
    """A file sent in a private conversation, as its people's browsers open it: no
    name, no exact size. `sealed_name` is a `cf1:` envelope (name, type, size) sealed to
    the conversation's key; the bytes are `GET /attachments/{id}/sealed`. `turn_index`
    is the person's line it was sent with, null until that line is stored."""

    id: uuid.UUID
    turn_index: int | None = None
    uploaded_by: int | None = None
    family: str
    size_bucket: int
    sealed_name: str


class ResetOut(Schema):
    """One session's reset outcome. `reason` is `ok` | `no_binding` |
    `runner_unreachable` — stable strings the UI renders as the refusal."""

    session_id: str
    title: str
    ok: bool
    reason: str
    rows_dropped: int
    runner: str


class ResetIn(Schema):
    """Bulk reset scope. Empty body = every session the caller can see, in the
    workspace the request resolved to."""

    prune_ghosts: bool = False
    dry_run: bool = False


class ResetSummaryOut(Schema):
    dry_run: bool
    reset: list[ResetOut]
    skipped: list[ResetOut]
    pruned: list[dict]
    rows_dropped: int


class MenuAnswerIn(Schema):
    """Which option to press on a blocked agent's dialog.

    `None` means refuse — sent as Escape. Deliberately nullable rather than a
    magic number: every dialog offers Esc, and it is the only answer that is
    safe when the option numbering is not what the client thought it was.

    `selections` carries the whole answer to an `AskUserQuestion`: one list of
    chosen option numbers per declared question, in declaration order, empty for
    a question left unanswered. A single `option` cannot express "Red and Blue",
    and cannot reach the tab holding question 2 at all — so a multi-select or a
    multi-question ask was unanswerable from the web until this field existed.
    `option` is still sent beside it (the first pick) purely so a runner older
    than this behaves exactly as it does today instead of pressing Escape.
    """
    option: int | None = None
    selections: list[list[int]] | None = None
    #: Free text per question, for the answer that is not on the menu — the
    #: TUI appends a "Type something" row to every question and it is often
    #: where the real answer goes. Empty string = no free text.
    #: `None` for a question left unanswered — the list is POSITIONAL against
    #: the declared questions, so a hole has to be expressible or every later
    #: answer shifts onto the wrong question.
    texts: list[str | None] | None = None


# --- page actions: the host's capabilities, and calls into them --------------


class PageActionSpec(Schema):
    """One thing the attached page says it can do.

    `parameters` is JSON-Schema, written by the HOST and passed through
    uninterpreted — canopy is not the party that knows what a host's action
    means. It is what lets an agent call `declineTasks` knowing it takes
    `{ids: string[]}`, rather than being told in prose.

    May also be sent as `inputSchema`, which is MCP's name for the same field;
    it is read back under `parameters` either way.
    """

    # Rationale, deliberately out of the docstring — a Ninja docstring is the
    # PUBLISHED OpenAPI description and ships into `generated.ts`.
    #
    # Two spellings in, one out, rather than two fields that can disagree.
    # canopy publishes these declarations as MCP tools, so a host author
    # reading the MCP spec writes `inputSchema`; while only `parameters` was
    # accepted, such a declaration was dropped HERE, at the way in — the action
    # still published, with no schema, and a missing required argument then
    # waited out the full 20s timeout and came back as "the page is probably
    # closed", which is neither true nor actionable.
    name: str
    description: str = ""
    parameters: dict = Field(
        default={},
        validation_alias=AliasChoices("parameters", "inputSchema"),
    )


class PageActionsDeclareIn(Schema):
    """What the page can do, replacing any previous declaration.

    Wholesale, never merged: a page has one current set of actions, and an
    action left over from a page the user navigated away from is one the agent
    would call into nothing.
    """

    actions: list[PageActionSpec] = []


class PageStateIn(Schema):
    """What the attached page currently shows.

    Replaces any previous declaration wholesale. Bounded on the server: a page
    that sends the rows it displays rather than the selection of them is
    refused, because the agent re-reads those rows itself under the caller's own
    permissions.
    """

    # Rationale out of the docstring on purpose — a Ninja docstring ships to
    # OpenAPI and generated.ts, so it is public API prose, not a design note.
    state: dict = {}


class PageStateOut(Schema):
    """The stored view, with the server-assigned `version` folded in.

    An empty `state` means no page is attached OR the page declares nothing.
    Those are the same to a reader and deliberately so; neither is "the screen
    is blank".
    """

    state: dict = {}
    version: int = 0


class RunAgentInputIn(Schema):
    """AG-UI's `RunAgentInput`, as the one way to declare a page.

    canopy has two endpoints for this — `page-state` and `page-actions` — which
    is fine for canopy's own widget and a poor answer for anyone else: a host
    integrating from the outside has to learn two canopy-specific shapes to say
    what every AG-UI client already knows how to say. This accepts the
    protocol's own object and translates.

    Only the two fields canopy can honour are read. `messages`, `run_id`,
    `parent_run_id`, `resume` and `forwarded_props` are accepted and IGNORED
    rather than rejected: a conforming client sends the whole object, and
    refusing it because canopy has no use for `resume` would make the protocol's
    own payload invalid here — which defeats the point of speaking it.
    """

    # Rationale out of the docstring on purpose — a Ninja docstring is published
    # API documentation, and this ships to generated.ts.
    state: dict = {}
    tools: list[PageActionSpec] = []
    thread_id: str = ""
    messages: list = []
    context: list = []
    run_id: str = ""
    parent_run_id: str | None = None
    forwarded_props: object | None = None
    resume: list = []


class RunAgentInputOut(Schema):
    """What canopy took from the input, so a client can see what was honoured."""

    state: dict = {}
    version: int = 0
    tools: list[PageActionSpec] = []


class PageActionInvokeIn(Schema):
    name: str
    args: dict = {}


class PageActionOut(Schema):
    id: str
    name: str
    status: str
    result: object | None = None
    error: str = ""


class PageActionResultIn(Schema):
    """The page reporting back.

    `error` non-empty means the host's callback refused or threw. A refusal is
    a FAILED action carrying its reason, never a quiet success — an agent that
    cannot tell those apart continues as though the page changed.
    """

    result: object | None = None
    error: str = ""


class SessionSecretIn(Schema):
    """A secret handed to this chat, sealed by the sharer to the machine running it
    (`GET …/secrets/recipients`). Nothing is posted into the chat."""
    #: Env-var shaped (`GH_TOKEN`): the seal binds it, so it is not reshaped here.
    name: str
    #: `zks1:` or `zks3:` sealed to the recipients' device keys, bound to `binding_id` at kv 0.
    value_zk: str = ""
    # A plaintext `value` is refused (422 `sealed_only`), never stored; it is
    # accepted here only so the refusal can say why.
    value: str | None = None


class SessionSecretOut(Schema):
    """What anyone may know about a shared secret: never the value."""
    name: str
    created_by: str | None = None
    created_at: str
    updated_at: str
    last_used_at: str | None = None
    #: 30 minutes after it was shared; gone after that (`secrets.TTL`).
    expires_at: str


class SessionSecretValueOut(Schema):
    """The sealed value, for `canopy secret exec` to open with its device key."""
    name: str
    value_zk: str
    binding_id: str
    kv: int


class SessionSecretRecipientOut(Schema):
    kind: str
    #: The ECDH key's thumbprint: the `target` its sealed entry carries (a zks3 RSA entry
    #: carries `rsa_kid` instead).
    target: str
    label: str
    public_jwk: dict
    #: Its approved RSA-4096 key and kid, when it has one: a zks3 entry to it is RSA.
    rsa_public_jwk: dict | None = None
    rsa_kid: str = ""
    #: What a writer may seal to it, preferred first (`CRYPTO_POLICY` for this machine).
    kem_algs: list[str] | None = None
    #: The machine's canopy CLI reads zk-v3 (`zks3`).
    reads_v3: bool | None = None


class SessionSecretRecipientsOut(Schema):
    """Who a secret shared into this chat is sealed to: the machine running it."""
    binding_id: str
    kv: int
    runner_id: str | None = None
    runner_name: str | None = None
    recipients: list[SessionSecretRecipientOut]
    #: Why nothing can be shared now, as a sentence; null when it can.
    refusal: str | None = None
    #: `no_runner` | `runner_has_no_ecdh_key`; null when it can.
    error: str | None = None


class SessionExportOut(Schema):
    """A session's conversation as readable markdown, to pick it up elsewhere."""

    session_id: uuid.UUID
    title: str
    message_count: int
    markdown: str


class ReportBackIn(Schema):
    """A child session's outcome, for the conversation it was started from."""
    #: Markdown: the outcome, for people who did not follow the work — what was
    #: decided, built or changed, links, and what is still open.
    summary: str
    #: False for an interim update; the work carries on. `kind`, when given, decides instead.
    final: bool = True
    #: What this report is: `progress` (the work carries on), `blocked` (it cannot go on until
    #: someone decides), `decided` (a call was made) or `final` (finished). "" — from `final`.
    kind: Literal["progress", "blocked", "decided", "final", ""] = ""
    nothing_new_for_person: bool = Field(default=False, description=(
        "This `progress` update has nothing the person must know, do or answer: it is kept for that conversation's next "
        "turn instead of starting one, whatever its words. Never mark an update that holds a new request or news the "
        "person needs. Any other kind is sent whatever this says."))
    #: An agent's own live turn in the child session (the caller envelope's `turn_id`). Tried first.
    turn_id: str = ""
    session_id: str = ""


class CloseWhenFinishedIn(Schema):
    """`true`: it closes itself once its work is finished; `false`: it stays open until a person closes it;
    `null`: canopy decides from its last words."""
    enabled: bool | None


class HandbackIn(Schema):
    """What the agent says as it hands the conversation back to its person."""
    #: `asks` — it needs an answer or a decision before it can go on; `finished` — it
    #: reports the work done and needs nothing (glance and close). "" clears it.
    kind: Literal["asks", "finished", ""]
    #: An agent's own live turn in the session (the caller envelope's `turn_id`). Tried first.
    turn_id: str = ""
    session_id: str = ""
    #: With `asks`: the alert your question is about, and the question itself in one line. 409 when another
    #: conversation has already asked about that alert.
    alert: int | None = None
    question: str = Field(default="", max_length=300)


class HandbackOut(Schema):
    session_id: uuid.UUID
    handback: str
    handback_at: dt.datetime | None = None
    #: False: nothing was marked, since the session has nobody to hand back to; `detail` says so. Not a fault.
    recorded: bool = True
    detail: str = ""


class ReportBackOut(Schema):
    #: `sent`; `held`: kept for that conversation's next turn (`nothing_new_for_person`); `recorded`: kept on this
    #: session, with nobody to post it for or no open conversation that may be told. `message` says where it went.
    status: str
    message: str
    session_id: uuid.UUID
    #: The conversation it came from, and the turn that carries the report (there, or above it when it is closed).
    parent_session_id: uuid.UUID
    turn_id: uuid.UUID | None = None

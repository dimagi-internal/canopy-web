"""Turn, turn event and transcript schemas."""
from __future__ import annotations

import datetime as dt
import uuid
from typing import Any, Literal

from canopy_transcript import closeout as transcript_closeout
from ninja import Schema
from pydantic import Field, field_validator, model_validator

from apps.workspaces import links

from .. import clis as cli_vocab
from .. import invocations, sensitivity, session_sync
from .common import Origin, Routing, normalize_origin
from .sessions import LEGACY_SESSION_KEY, adopt_legacy_session_key


#: How a child session is owned: its parent agent drives and closes it, or a named
#: person takes it over (apps/canopy_sessions/ownership.py).
Ownership = Literal["managed", "handoff"]


class ParentIn(Schema):
    """What the caller was running INSIDE when it asked for this work — recorded
    on the new turn/session as `parent_*` + `provenance.parent`. Every field is
    optional and none is checked: an id that does not resolve is recorded as
    given and never refuses the request. The `X-Canopy-Parent-Turn`,
    `X-Canopy-Parent-Session` and `X-Canopy-Claude-Session` headers say the same
    thing; a field here wins over its header. Nothing runner-specific: the parent
    turn names the runner that claimed it."""

    turn: str = ""
    session: str = ""
    claude_session: str = ""
    # Who owns the child this creates (apps/canopy_sessions/ownership.py); the same
    # keys on the payload itself win over these.
    ownership: Ownership | None = None
    handoff_to: str | int | None = None
    handoff_reason: str | None = Field(default=None, max_length=300)


class OwnershipFields(Schema):
    """Who owns the session a create makes. An agent must always say, under its own login or
    acting as a person: `managed` (it drives it to done) or `handoff` (a named person takes
    it over), which needs a one-line `handoff_reason` and goes to `handoff_to` (an email or
    user id; default: the person the parent turn works for). There is no default: refused
    422 `ownership_required` otherwise. A person may leave it out."""

    ownership: Ownership | None = None
    handoff_to: str | int | None = None
    handoff_reason: str | None = Field(default=None, max_length=300)


class ClosingFields(Schema):
    """`close_when_finished` (apps/canopy_sessions/close_policy.py) on the session a create makes: true, it closes
    itself once its agent says it finished (`set_handback`) and nothing waits on anyone; false, it stays open until a
    person closes it; left out, canopy decides from its last words."""

    close_when_finished: bool | None = None


class FixesIn(Schema):
    """The one record a dispatch is sent to fix (apps/harness/sent_to_fix.py)."""

    kind: Literal["finding", "investigation"]
    id: int = Field(ge=1)


class TurnIn(OwnershipFields, ClosingFields):
    # Exactly one of agent_slug / project. Enforced in the view (422) rather than
    # by a validator so the error matches the rest of the harness's shape.
    agent_slug: str = ""
    project: str = ""
    origin: Origin
    idempotency_key: str
    prompt: str = ""
    origin_ref: dict = {}
    routing: Routing = "prefer_local"
    # Name the box explicitly. A pin bypasses assignments and source rules — never
    # the tenant gate. This is what retired the
    # `drill` origin: a drill is an api turn that names its runner, identified by
    # its RunnerDrill row rather than by a magic origin value.
    runner_id: uuid.UUID | None = None
    # Ask for the MODE this agent turn runs in, above every turn-mode rule and the
    # agent's own switch (apps/harness/turn_mode.py). `manual` is open to anyone
    # who may enqueue — lowering autonomy is always safe. `auto` only from the
    # agent's owner or an admin (workspace owners included), signed in or on a
    # PAT; anyone else gets a 403. Refused on a project turn and on email, which a
    # runner posts on a stranger's behalf. Omit to let the rules decide.
    turn_mode: Literal["auto", "manual"] | None = None
    # Run this turn as a LOWER role than the caller holds (apps/workspaces/role_cap.py):
    # everything about it — whether it may be started, its mode, its envelope, its
    # credential reads — is judged as an `editor` or a `viewer`. Only lowers, so
    # anyone may ask; it ends with the turn. Omit to act as yourself.
    acts_as: Literal["", "editor", "viewer"] | None = None
    # What this request was made from (see ParentIn). Optional.
    parent: ParentIn | None = None
    # The agent CLI to run it on: one the agent is set up for (`clis.refusal`), or
    # Claude Code for a project turn. Omit for the agent's default.
    cli: cli_vocab.CliName | None = None
    # Who a turn nobody asked for is starting this one for: the email of ONE person who let this
    # agent review them. The turn reads their sessions alone (`turn_asker.READS_FOR`). Only that
    # agent's own login, inside such a turn, may name one.
    reads_for: str | None = None
    # The person in the dispatching turn APPROVED this work: a short scope, in their terms
    # ("build and deploy the labs data-space fixes"). Accepted only from an agent's login inside
    # a running turn that person started, verified, whose own yes approves this agent's outbound
    # (owner, admin, or a `write` line not manual-only); else 403 (`harness.dispatch_approval`).
    # The canopy tools (MCP) cannot carry one: `canopy agent dispatch --approved` can.
    # The turn then records who approved, in which turn, the scope and when; its brief and caller
    # envelope say so; it runs `auto` when they may grant it, unless `turn_mode` asks manual; and
    # the parent session lists it.
    approved: str | None = Field(default=None, max_length=300)
    # The record this turn is sent to fix. The caller must be able to manage it (else 403 or 404).
    fixes: FixesIn | None = None

    _norm_origin = field_validator("origin")(staticmethod(normalize_origin))


class InitiatorPersonOut(Schema):
    id: int
    email: str
    name: str


class InitiatorOnBehalfOut(Schema):
    user: InitiatorPersonOut
    relationship: str
    via_agent: str = ""
    turn: str = ""


class WrittenByOut(Schema):
    name: str
    #: The agent's slug, when an agent's session wrote it.
    agent: str | None = None


class InitiatorOut(Schema):
    """Who asked for this turn, and how that was established."""

    kind: str
    via: str
    assurance: str
    user: InitiatorPersonOut | None = None
    contact: InitiatorPersonOut | None = None
    # Who WROTE the turn's words when it was not `user`, for whom it runs: the agent whose session
    # reported back here, or canopy. Its line is automatic, never read as the person's own words.
    written_by: WrittenByOut | None = None
    agent: str | None = None
    # The user is an AGENT'S OWN LOGIN (its slug), not a person; `self` when it is
    # this turn's own agent — the agent started this turn itself (e.g. testing).
    agent_login: str | None = None
    # That agent's workspace: an agent asking from another one is not a member here.
    agent_workspace: str | None = None
    self: bool = False
    # On an agent's turn: the person it was working for — {user, relationship (to the
    # agent receiving the work), via_agent, turn} — or null when it acted on its own.
    # canopy-web works it out from the agent's turn login; no agent declares it.
    on_behalf_of: InitiatorOnBehalfOut | None = None
    # When one of the agent's own TRIGGERS fired the turn (a schedule, or alarm mail
    # from a bound sender): {id, name, kind, set_up_by}. `user` is then who set it
    # up and is accountable for it, not who wrote in (apps/harness/triggers.py).
    trigger: dict | None = None
    # WHICH credential the request that created the turn used — {type, id, label}
    # (`pat`, `oauth`, `session`, `delegated`, `contact`, `caller_token`) — and
    # the program that sent it (X-Canopy-Client). Null when canopy started it.
    credential: dict | None = None
    client: str = ""
    # The turn / session it was started from, and the runner that parent turn ran
    # on ({id, name, kind}) — see TurnOut.parent_*.
    parent: dict | None = None


class AlsoOpenOut(Schema):
    """Open work of the same agent that names the same thing (`harness.same_work`)."""

    turn_id: uuid.UUID
    status: str
    #: The pull requests, issues (`repo#123`) and board tasks both prompts name.
    about: list[str]
    created_at: dt.datetime
    #: Its conversation: send there instead. Null while a runner has not made it.
    canopy_session_id: uuid.UUID | None = None


class TurnOut(Schema):
    id: uuid.UUID
    # Exactly one of these is set — a turn targets an agent or a repo, never
    # both. Consumers should read `target` unless they specifically need to know
    # which kind it is.
    agent_slug: str | None
    project: str
    target: str
    # The tenant the runner must pass back to record/resolve a PROJECT session
    # link (the owner may belong to several workspaces; the turn knows its own).
    # Derived: agent turns report their agent's workspace, project turns their own.
    workspace_slug: str | None
    origin: str
    status: str
    routing: str
    prompt: str
    origin_ref: dict
    claimed_by_name: str | None
    # Where it ran, for "Runs in" (Canopy cloud / <owner>'s computer): the claiming
    # runner's `location` and `Runner.owner_name`, the owner's name only to the runner's
    # owner and the workspace's operators (`harness.whose_machine`). None / "" unclaimed.
    claimed_by_location: str | None = None
    claimed_by_owner_name: str = ""
    enqueued_by_email: str | None
    initiator: InitiatorOut
    # manual | auto, decided at claim (apps/harness/turn_mode.py); "" until then.
    turn_mode: str = ""
    turn_mode_basis: str = ""
    # What the dispatcher ASKED for (TurnIn.turn_mode) and who, "" / null if
    # nothing. `turn_mode` above is what the claim actually decided.
    requested_turn_mode: str = ""
    requested_turn_mode_by_email: str | None = None
    # The runner this turn is PINNED to (TurnIn.runner_id), if any — only it may claim.
    pinned_runner_id: uuid.UUID | None = None
    pinned_runner_name: str | None = None
    # Set when this turn was claimed to be DELIVERED INTO its conversation's
    # running turn (that turn's id) rather than run on its own: the runner types
    # it into the live session and it finishes when that turn does.
    rides_turn_id: uuid.UUID | None = None
    # The agent CLI the claim chose for it (`harness.clis`): "claude-code" or
    # "codex"; "" until claimed (and again if it goes back to the queue).
    cli: str = ""
    # The agent CLI its starter or schedule asked for; "" = the agent's default.
    requested_cli: str = ""
    # WHAT created this turn (apps/harness/provenance.py): credential, client,
    # user_agent, request_id, mcp_tool, parent (raw), clicked_by. The client ip
    # is recorded but not served.
    provenance: dict = {}
    # The plugin versions the turn ran with, `{plugin key: {"version", "sha"}}`, as its
    # runner read them off its plugin cache before Claude started. {} = not recorded.
    loaded_plugins: dict = {}
    # The memory its processes used on the box, in MB (`harness.memory_use`): `peak_mb`,
    # `average_mb`, what was running at the peak (`top`). {} = not measured.
    memory_use: dict = {}
    parent_turn_id: uuid.UUID | None = None
    parent_session_id: uuid.UUID | None = None
    parent_task: str = ""
    parent_claude_session: str = ""
    # The ownership the session this turn makes is born with (`managed` / `handoff` / `own` / ""),
    # and for a handoff whom (an email) and why (apps/canopy_sessions/ownership.py).
    ownership: str = ""
    handoff_to: str | None = None
    handoff_reason: str = ""
    # The board task whose approved dispatch created this turn, if any — by its
    # ext_id, the way every route names a task (it is the agent's own task).
    raised_from_task_ext_id: str | None = None
    session_id: str
    # The canopy conversation this turn ran in (`Turn.home_session`) — a chat turn's own
    # session, or the one its runner made for an agent, project or email turn. Null
    # until that exists (the turn is still queued, or no runner reported one).
    # NOT `session_id` above, which is the runner's own name for its live session.
    # Follow up there with `POST /api/canopy-sessions/{canopy_session_id}/send`.
    canopy_session_id: uuid.UUID | None = None
    # That conversation's page on canopy-web; null when it has no workspace.
    canopy_session_url: str | None = None
    # The agent entry (profile) this turn runs under, decided at enqueue (`Turn.capability`):
    # "" is the agent's full profile; anything else names the confined one — read mode, a
    # host site's, or a workspace app's entry (`home`).
    profile: str = ""
    # The workspace app its conversation belongs to (`"<workspace>/<key>"`, the session's
    # server-owned stamp), which selects that app's entry; "" for any other turn.
    workspace_app: str = ""
    result_note: str
    # A PLAIN JOB: the name of a command in the repo's `.canopy/jobs.yaml`, and the repo's
    # name. Blank for every other turn; such a turn has no prompt and no transcript, and its
    # page shows its output and `result_note` as a log.
    job: str = ""
    job_repo: str = ""
    # The closeout verdict an unattended incident turn ENDED on, lifted off
    # `result_note`'s `[closeout: <VERDICT>]` status line (canopy_transcript.closeout):
    # CLOSED | MONITORING | NEEDS_YOU | INCOMPLETE, "" when the turn printed none.
    # Code computed it (canopy `closeout record`), the turn did not type it — so a
    # session may be auto-closed on CLOSED alone, and `closeout_line` is the one
    # line a NEEDS_YOU shows its owner. Blank whenever `result_note` is.
    closeout_verdict: str = ""
    closeout_line: str = ""
    # True when `prompt`, `origin_ref` and `result_note` were blanked because
    # the caller may not read this turn's content (apps/harness/turn_access.py).
    content_hidden: bool = False
    # Set when the hidden content can be read elsewhere by this caller (a person's chat
    # with the caller's own agent: `turn_access.OWN_CHAT_REASON`). Empty otherwise.
    content_hidden_reason: str = ""
    created_at: dt.datetime
    claimed_at: dt.datetime | None
    started_at: dt.datetime | None
    finished_at: dt.datetime | None
    lease_expires_at: dt.datetime | None

    @staticmethod
    def resolve_closeout_verdict(obj) -> str:
        return transcript_closeout.find(getattr(obj, "result_note", "") or "")[0]

    @staticmethod
    def resolve_closeout_line(obj) -> str:
        return transcript_closeout.find(getattr(obj, "result_note", "") or "")[1]

    @staticmethod
    def resolve_agent_slug(obj) -> str | None:
        # None for project turns — dereferencing obj.agent unconditionally
        # would 500 the moment agent can be NULL.
        if obj.agent_id:
            return obj.agent.slug
        # A chat SESSION turn targets a Session, not an agent — but you chat WITH an
        # agent, so surface the session's agent as the emdash target the runner drives.
        cs = getattr(obj, "chat_session", None)
        return cs.agent.slug if cs and cs.agent_id else None

    @staticmethod
    def resolve_raised_from_task_ext_id(obj) -> str | None:
        if not getattr(obj, "raised_from_task_id", None):
            return None
        return obj.raised_from_task.ext_id

    @staticmethod
    def resolve_project(obj) -> str:
        # A project turn stores its repo on the column; a PROJECT chat session
        # carries it on the session (the Turn.project column stays empty — the
        # agent XOR project XOR session constraint forbids setting it there).
        if obj.project:
            return obj.project
        cs = getattr(obj, "chat_session", None)
        return cs.project if cs is not None else ""

    @staticmethod
    def resolve_workspace_slug(obj) -> str | None:
        # Agent turns derive tenancy via the agent; project turns store their own;
        # a session turn (agent-backed or project-backed) derives it from the session.
        if obj.agent_id:
            return obj.agent.workspace_id
        cs = getattr(obj, "chat_session", None)
        if cs is not None:
            return cs.workspace_id
        return obj.workspace_id

    @staticmethod
    def resolve_profile(obj) -> str:
        return getattr(obj, "capability", "") or ""

    @staticmethod
    def resolve_workspace_app(obj) -> str:
        from apps.agents import app_entries  # noqa: PLC0415 — as resolve_page_site: agents is loaded on a call

        return app_entries.session_app(getattr(obj, "chat_session", None))

    @staticmethod
    def resolve_handoff_to(obj) -> str | None:
        person = obj.handoff_to if getattr(obj, "handoff_to_id", None) else None
        return person.email if person is not None else None

    @staticmethod
    def resolve_canopy_session_id(obj) -> uuid.UUID | None:
        return getattr(obj, "home_session_id", None)

    @staticmethod
    def resolve_canopy_session_url(obj) -> str | None:
        session = getattr(obj, "home_session", None)
        if session is None:
            return None
        return links.scoped_url_or_none(session.workspace_id, f"/sessions/{session.pk}")

    @staticmethod
    def resolve_claimed_by_name(obj) -> str | None:
        return obj.claimed_by.name if obj.claimed_by else None

    @staticmethod
    def resolve_claimed_by_location(obj) -> str | None:
        return obj.claimed_by.location if obj.claimed_by else None

    @staticmethod
    def resolve_claimed_by_owner_name(obj) -> str:
        # Blank where the reader may not know whose machine it is (`turn_access.redact`).
        if getattr(obj, "whose_machine_hidden", False):
            return ""
        return obj.claimed_by.owner_name() if obj.claimed_by else ""

    @staticmethod
    def resolve_enqueued_by_email(obj) -> str | None:
        return obj.enqueued_by.email if obj.enqueued_by_id else None

    @staticmethod
    def resolve_requested_turn_mode_by_email(obj) -> str | None:
        return obj.requested_turn_mode_by.email if obj.requested_turn_mode_by_id else None

    @staticmethod
    def resolve_pinned_runner_name(obj) -> str | None:
        return obj.pinned_runner.name if obj.pinned_runner_id else None

    @staticmethod
    def resolve_provenance(obj) -> dict:
        from ..provenance import public

        return public(getattr(obj, "provenance", None))

    @staticmethod
    def resolve_initiator(obj) -> dict:
        # Distinct from enqueued_by_email: that is the CALLER of the enqueue (a
        # runner, for an email turn); this is the person the turn is for.
        from ..initiator import describe

        return describe(obj)


class TurnEnqueuedOut(TurnOut):
    # What this agent already has open on the pull request, issue or task the prompt
    # names, as far as the caller may read it (`harness.same_work`).
    also_open: list[AlsoOpenOut] = []


class CallerContextOut(Schema):
    """Who asked for a turn and what canopy knows about them — the caller
    envelope (`apps/harness/caller_context.py`). Loosely typed on purpose: it is
    a versioned document the runner writes to disk for the agent, not a surface
    a client binds to field by field."""

    envelope: dict


class ClaimPageSiteOut(Schema):
    """A turn held on a host site's page (`published_profiles.page_turn`)."""

    # The site's name (the conversation's `embed_app`), which the agent serves.
    site: str
    # The agent's own credential names that are its login at that site
    # (`own_login:` in its interface). The runner leaves them out of this turn's
    # environment: on a page the agent reaches the site only as the person who sent.
    withheld: list[str] = []
    # The agent's owner asked for turns on this site's pages to start lean
    # (`page_lean:`): the runner loads canopy's plugin only, and opens the turn with the
    # page's own context (`GET /turns/{id}/page-brief`). A runner that does not know the
    # field runs the turn as before.
    lean: bool = False


class InvocationOut(Schema):
    """The plugin command a turn's prompt opens with (`harness.invocations`)."""

    plugin: str
    skill: str
    args: str = ""
    # Every line after the command's, as written.
    rest: str = ""


class ClaimDefinitionOut(Schema):
    """Where the turn's agent definition lives (`harness.stored_agents`)."""

    # "stored": a git repository canopy-web hosts, which the runner clones and syncs
    # (`canopy agent prepare` / `canopy agent sync`); its turns get no GitHub identity.
    # "repo": the agent's GitHub repository.
    source: str
    # The live revision's number, and the sha256 of its manifest; null/"" before one
    # is published.
    revision: int | None = None
    root_sha256: str = ""
    # A repo agent's GitHub repository, `owner/name`; "" when it names none.
    repo: str = ""


class LateClonesOut(Schema):
    """Git clones a move packed and could not put into the chat (`canopy_sessions.handoff.late_clones`)."""

    handoff: uuid.UUID
    #: Where each was on the machine the chat left, as the snapshot names it.
    paths: list[str]
    #: How often the runner may try before it starts the agent.
    tries: int = 1


class ChatFileOut(Schema):
    """A file the asker sent in this chat that a read-mode turn's agent may open."""

    id: uuid.UUID
    filename: str
    # Sent with an earlier message of the chat, not this one.
    earlier: bool = False


class ClaimedTurnOut(TurnOut):
    """A turn as its CLAIMING runner receives it: everything `TurnOut` has, plus
    the caller envelope, so the runner can hand it to the agent without a second
    round trip. Only the claim returns it — it carries what canopy knows about a
    person, which a turn LISTING has no reason to spread."""

    caller_context: dict
    # The GitHub `owner/name` of a project turn's repo, from the box owner's own list
    # (`Runner.project_repo`): a cloud box fetches this and nothing else. "" for any other turn.
    project_repo: str = ""
    # (`job` / `job_repo` are on `TurnOut`. The command itself is never sent: the box
    # reads it from the repo.)
    # For a CONFINED turn only: the token the session uses for canopy's MCP in
    # place of the runner owner's PAT (harness.models.CallerToken). Null otherwise.
    mcp_token: str | None = None
    # For a CHAT turn: the chat's key (canopy_sessions.ChatKey), which the runner
    # gives only to the Claude session driving this chat. Presented in the
    # `X-Canopy-Chat-Key` header, it reaches this chat's secrets and page and
    # nothing else. Null for a turn that is not a chat's.
    chat_key: str | None = None
    # True when the turn is in a chat whose conversation holds a host's sensitive
    # data (`sensitivity.is_sensitive`). Such a conversation's turns are all confined
    # to the same profile, so a sensitive-data runner resumes the Claude session
    # it kept for the conversation's previous turn rather than start fresh.
    sensitive_conversation: bool = False
    # For a turn in a sensitive conversation: {Claude session id: how many of that
    # transcript's records canopy-web holds rows through} for each transcript an
    # earlier turn of it shipped (`session_sync.turn_end_held`). A runner resuming one
    # ships what comes after, so a ship that failed before is sent again.
    transcript_held: dict[str, int] = {}
    # The model to start that CLI on, from the agent's `cli_models`; "" = the
    # CLI's own default.
    cli_model: str = ""
    # The plugin command its prompt opens with, parsed once here so each turn
    # executor renders it in its own CLI's terms (Claude Code types `prompt` as
    # is); null for a prompt of plain words.
    invocation: InvocationOut | None = None
    # For a turn whose conversation is held on a host site's page that its agent
    # serves: the site, and the agent's own credentials for it that the runner must
    # leave out of the turn (`published_profiles.page_turn`). Null for every other turn.
    page_site: ClaimPageSiteOut | None = None
    # A learning run's turn (`harness.isolation`): it keeps nothing on the box for later turns, so the runner turns
    # Claude Code's auto memory off for it. Only a runner that reports `isolated` is handed one.
    isolated: bool = False
    # For a turn whose agent is a STORED agent: its definition's live revision. The
    # runner materializes and syncs it rather than cloning and pulling a GitHub
    # repo. Null for a repo agent and for a turn with no agent.
    definition: ClaimDefinitionOut | None = None

    # For a turn in READ MODE: the files its agent may open (`canopy_sessions/chat_files.py`). The runner puts these,
    # and no other, in the turn's own folder; any other file the turn names stays withheld. Empty for every other turn.
    chat_files: list[ChatFileOut] = []

    @staticmethod
    def resolve_chat_files(obj) -> list[dict]:
        from apps.canopy_sessions.chat_files import may_open  # noqa: PLC0415 — sessions import harness

        return may_open(obj)

    @staticmethod
    def resolve_project_repo(obj) -> str:
        project = TurnOut.resolve_project(obj)
        return obj.claimed_by.project_repo(project) if project and obj.claimed_by_id else ""

    # Clones an earlier move of this chat packed and could not restore: the runner puts them in
    # before the agent starts, and says how it went on the handoff's `restored` route.
    late_clones: list[LateClonesOut] = []

    # Nothing about a visitor's HOST credential is ever here (host grant
    # contract v1): the gateway (`site_call`) attaches it inside canopy-web, so
    # it cannot leak through a runner. No canopy-minted `on_behalf_of`
    # assertion rides this response either.

    @staticmethod
    def resolve_mcp_token(obj) -> str | None:
        return getattr(obj, "mcp_token", None)

    @staticmethod
    def resolve_invocation(obj) -> InvocationOut | None:
        inv = invocations.parse(getattr(obj, "prompt", ""))
        return InvocationOut(plugin=inv.plugin, skill=inv.skill, args=inv.args,
                             rest=inv.rest) if inv else None

    @staticmethod
    def resolve_chat_key(obj) -> str | None:
        return getattr(obj, "chat_key", None)

    @staticmethod
    def resolve_sensitive_conversation(obj) -> bool:
        session = getattr(obj, "chat_session", None)
        return session is not None and sensitivity.any_sensitive(session, obj)

    @staticmethod
    def resolve_transcript_held(obj) -> dict[str, int]:
        session = getattr(obj, "chat_session", None)
        if session is None or not sensitivity.any_sensitive(session, obj):
            return {}
        return session_sync.turn_end_held(session)

    @staticmethod
    def resolve_isolated(obj) -> bool:
        from ..isolation import is_isolated  # noqa: PLC0415 — as the resolvers around it

        return is_isolated(obj)

    @staticmethod
    def resolve_definition(obj) -> dict | None:
        from ..stored_agents import definition_of  # noqa: PLC0415 — as the resolvers around it

        return definition_of(obj.acting_agent)

    @staticmethod
    def resolve_late_clones(obj) -> list[dict]:
        from apps.canopy_sessions.handoff import late_clones_for  # noqa: PLC0415 — sessions import harness

        return late_clones_for(obj)

    @staticmethod
    def resolve_page_site(obj) -> dict | None:
        from apps.agents.published_profiles import page_turn  # noqa: PLC0415 — as resolve_caller_context: the interface reads models, loaded with a call

        return page_turn(obj)

    @staticmethod
    def resolve_caller_context(obj) -> dict:
        from ..caller_context import build

        return build(obj)


class TurnEventIn(Schema):
    kind: str
    payload: dict = {}


class TurnEventsIn(Schema):
    events: list[TurnEventIn]


class TurnEventOut(Schema):
    seq: int
    ts: dt.datetime
    kind: str
    payload: dict


class TurnEventsOut(Schema):
    events: list[TurnEventOut]


class TurnEventCountOut(Schema):
    count: int


class PageBriefOut(Schema):
    """A lean page turn's opening context (`harness.page_brief`)."""

    # The block the runner puts at the top of the turn's prompt; "" when there is none.
    text: str = ""
    site: str = ""
    # How many of the site's tools it lists.
    tools: int = 0
    # Why the site's tools could not be listed for the person ("" when they were).
    refused: str = ""
    # The page's permission waits for the person's passkey and the panel is asking them:
    # no text yet; ask again with `?poll=true` until this is false.
    waiting: bool = False
    # Seconds the turn may still wait for them.
    wait_left: float = 0.0


class LiveTextIn(Schema):
    """The reply an agent is writing right now, for the people watching its chat."""

    # Which reply of the turn (0 for the first; the next after a tool call is 1, ...).
    message: int = Field(ge=0, le=10_000)
    # Everything it has written of that reply so far — whole, never a fragment, so a
    # watcher that missed one still shows all of it.
    text: str = Field(max_length=200_000)


class LiveTextOut(Schema):
    # False when nobody hears it (a sensitive conversation's words never stream).
    sent: bool


class TurnStartIn(Schema):
    session_id: str = ""
    # The `claimed_at` of the claim that started, as the claim returned it: any other claim of the turn is left
    # alone (409). For a message delivered into a running turn it is also the proof that lets the report arrive
    # after that turn ended and the message was queued again (`riders.delivered_late`).
    claimed_at: dt.datetime | None = None


class TurnAbortIn(Schema):
    """End a turn FAILED because it cannot do its work (`turn_abort.abort`)."""
    reason: str  # what failed, in a sentence: the tool's own error is the best evidence
    tool: str = ""  # the tool that failed, e.g. mcp__plugin_ace_ace-gdrive__resolve_opp_path


class TurnCappedIn(Schema):
    """A turn its runner finished whose session the usage cap answered before the agent
    did anything (`services.requeue_capped_session`)."""
    attempt: str  # the runner's id for the cap, so a re-sent report queues it once
    note: str = ""


class TurnFinishIn(Schema):
    status: str  # done|failed|cancelled — a runner's own cancel_turn interrupt
    # finishes the turn cancelled (see the CDP-interrupt cancel flow); done and
    # failed remain the normal completion outcomes.
    result_note: str = ""
    # The session this turn drove, when it drove one (an emdash task on a laptop, a
    # Claude session id on a cloud runner). Written to the turn so the agent's
    # close-out can be matched to it; a failed turn that never got a session simply
    # omits it — which is also what marks it safe to re-run.
    session_key: str = ""
    emdash_task_id: str = LEGACY_SESSION_KEY
    # The runner's own reply-latency marks for this turn (`harness.latency.RUNNER_MARKS`,
    # ISO times) plus `warm`: whether the session already existed. Optional; an older
    # runner sends none and its turns are traced from canopy's own timestamps.
    latency: dict | None = None
    # The plugins the turn loaded, `{plugin key: {"version", "sha"}}`, read off the box's
    # plugin cache after the claim installed the agent's clone. Optional; an older runner
    # sends none and the turn's `loaded_plugins` stays {} (not recorded).
    loaded_plugins: dict | None = None
    # The memory the turn's processes used, as the runner sampled it (`harness.memory_use`
    # names the keys). Optional; without it the turn's `memory_use` stays {} (not measured).
    memory_use: dict | None = None
    # With status `failed`: the Claude usage limit was the turn's ONLY output (no text,
    # no thinking, no tool call), so its message was not worked on and goes back in the
    # queue, once (`services.requeue_capped`). The value is the runner's id for this
    # delivery of the turn, so a finish re-sent after a lost answer is the same report.
    capped_attempt: str = Field(default="", max_length=64)
    # The `claimed_at` of the claim this finish is for, as the claim returned it. A turn can be
    # queued again and claimed again, by the same runner too: a finish ends only the claim it
    # names (409 for any other). A runner that sends none ends whichever claim holds.
    claimed_at: dt.datetime | None = None

    _legacy_key = model_validator(mode="after")(adopt_legacy_session_key)


class TranscriptAppendIn(Schema):
    """Raw `claude -p` JSONL lines to append — one element per JSONL record,
    verbatim (see services.append_transcript). Never re-encoded or parsed."""

    lines: list[str]
    # Optional per-batch idempotency key: if
    # this matches the LAST batch actually applied to the turn, the append is
    # a no-op (a retry after a lost response), not a double-append. Omit to
    # skip dedup entirely — older/simpler callers are unaffected.
    batch_id: str = ""


class TurnMessageOut(Schema):
    turn_index: int
    role: str
    content: dict
    plaintext: str


class TurnMessagesOut(Schema):
    messages: list[TurnMessageOut]
    #: The view stopped at services.TRANSCRIPT_VIEW_MAX_MESSAGES: `after` the last `turn_index` reads on.
    truncated: bool
    #: Why `messages` is empty and where to read instead; "" when it is not.
    note: str = ""


class TranscriptAppendOut(Schema):
    line_count: int
    bytes_raw: int
    # True once this turn's transcript has hit services.TRANSCRIPT_TURN_MAX_BYTES
    # (F2) — every batch from here on is silently dropped, so a runner can stop
    # bothering to flush further content for this turn.
    truncated: bool


class TurnSpecIn(OwnershipFields):
    """One deferred Turn enqueue. `target_agent=""` means the task's own agent —
    self-dispatch is the default; Ada's fan-out is this field set. `ownership` (with
    `handoff_reason`, `handoff_to`) is carried onto the turn for the session it makes."""

    prompt: str = ""
    target_agent: str = ""
    origin: Origin = "api"
    origin_ref: dict[str, Any] = Field(default_factory=dict)
    routing: Routing = "prefer_local"

    _norm_origin = field_validator("origin")(staticmethod(normalize_origin))

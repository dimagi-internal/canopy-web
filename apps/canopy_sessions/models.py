"""Live chat sessions — the interactive way in to a durable harness Turn.

A Session is a conversation thread. A "send" enqueues a harness Turn (target=
session); the assistant's output lands in the TurnEvent ledger and is projected
here as Message rows. Framework tier, agent-agnostic: `metadata` carries opaque
product linkage (e.g. ace-web's opp_slug) the framework never interprets.

"""
from __future__ import annotations

import uuid

from django.conf import settings
from django.db import models


class Session(models.Model):
    ACTIVE, ARCHIVED = "active", "archived"
    STATUS_CHOICES = [(ACTIVE, "Active"), (ARCHIVED, "Archived")]
    #: `metadata` key: a person archived this session by hand
    #: (`control.archive_session`). The runner's wholesale report does not revive
    #: it while it keeps reporting the task; the task dropping out of a complete
    #: report, an unarchive, or a send into the session clears it.
    HAND_ARCHIVED_KEY = "archived_by_hand"

    # Provenance: was the session started in-app (web) or discovered on a
    # runner (runner)? Independent of which runner backs it.
    ORIGIN_WEB = "web"
    ORIGIN_RUNNER = "runner"
    ORIGIN_CHOICES = [(ORIGIN_WEB, "Web"), (ORIGIN_RUNNER, "Runner")]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    # You chat WITH an agent (nullable — a session can be agent-agnostic).
    agent = models.ForeignKey(
        "agents.Agent", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="chat_sessions",
    )
    # The tenant. Unlike agent turns (which derive tenancy via agent.workspace),
    # a session carries its own workspace so an agent-less session still has one.
    workspace = models.ForeignKey(
        "workspaces.Workspace", on_delete=models.PROTECT, related_name="chat_sessions",
    )
    # The repo checkout this session drives (the emdash project name), for an
    # agentless PROJECT chat. A bare string mirroring Turn.project — a repo
    # name, not a row anywhere. A session targets an agent XOR a project (or
    # neither).
    project = models.CharField(max_length=100, blank=True, default="")

    @property
    def emdash_project(self) -> str:
        """The emdash PROJECT this session's worktree lives under.

        Not the same question as `project`, which is only set for an agentless
        repo chat. An agent chat leaves it blank — but its worktree is still
        under a project, and that project is the agent's own repo:
        `~/emdash/worktrees/hal/emdash/hal-canopy-web-chat-…`.

        This exists because the runner resolves a transcript by (project, task),
        and every caller that shipped a bare `session.project` silently sent ""
        for agent sessions. `resolve_transcript` then returned None and the
        caller `continue`d, so agent chats were never streamed and never
        backfilled — permanently, and with no error anywhere. A fresh agent
        session would sit at zero durable rows, and "load full session" could not
        work for any agent chat.
        """
        return self.project or (self.agent.slug if self.agent_id else "")
    title = models.CharField(max_length=200, blank=True, default="")
    #: The contact this session belongs to, when it was started by somebody
    #: with no canopy account (a visitor to a host site).
    #:
    #: Exclusive with `created_by` in practice, and not enforced by a
    #: constraint on purpose: a contact who later becomes a user
    #: (`promote_to_user`) should keep their conversations, and the natural way
    #: to express that is to fill in `created_by` beside the contact rather
    #: than to migrate rows out from under a live session.
    #:
    #: `visible_session_q` reads `created_by`; `contact_session_q` reads this.
    #: Neither predicate can return the other's rows, which is what keeps a
    #: contact out of a user's list and vice versa.
    contact = models.ForeignKey(
        "contacts.Contact",
        on_delete=models.CASCADE,
        null=True,
        blank=True,
        related_name="sessions",
    )
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default=ACTIVE)
    origin = models.CharField(max_length=10, choices=ORIGIN_CHOICES, default=ORIGIN_WEB)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+",
    )
    # Continuity hint for the real subprocess runner (SP2b): the claude CLI
    # session to --resume. Unused by the stub.
    cli_session_id = models.CharField(max_length=64, blank=True, default="")
    # The agent CLI this conversation runs on (`harness.clis`), set by its first
    # claim and never changed: its history lives in that CLI's own store.
    cli = models.CharField(max_length=32, blank=True, default="", db_default="")
    # The model this conversation's CLI starts on (`opus[1m]`), held from its first
    # claim (`claim_payload.conversation_model`): a later change to its agent's
    # `cli_models` or the server's DEFAULT_CLI_MODELS reaches new conversations
    # only, never one mid-history (a new model re-reads the whole history uncached,
    # and a smaller window cannot hold it). Cleared when the conversation moves CLI.
    cli_model = models.CharField(max_length=64, blank=True, default="", db_default="")
    # Which transcript-ordinal scheme this session's Message rows were written
    # under. 0 = the original "turn_index == raw .jsonl record ordinal"; 1 = the
    # composite `record * BLOCK_STRIDE + block` that made a multi-block record's
    # tool calls addressable. A session still on an older scheme is re-derived
    # from its transcript on the next write (see _ensure_current_ordinal_scheme)
    # — the rows are a cache of a file on the runner's disk, so a rebuild is the
    # cheap, self-healing move, not a migration to hand-write. A new session starts
    # on the current scheme (`transcript_ingest.ORDINAL_SCHEME`), so its first write
    # never rebuilds.
    ordinal_scheme = models.PositiveSmallIntegerField(default=1)
    # Opaque product linkage (e.g. {"opp_slug": "..."}) — never interpreted here.
    metadata = models.JSONField(default=dict, blank=True)
    # WHAT created this session and under which parent — the same shape and rules
    # as `harness.Turn.provenance` / `parent_*` (apps/harness/provenance.py).
    provenance = models.JSONField(default=dict, blank=True)
    parent_turn = models.ForeignKey(
        "harness.Turn", null=True, blank=True, on_delete=models.SET_NULL,
        related_name="child_sessions",
    )
    parent_session = models.ForeignKey(
        "self", null=True, blank=True, on_delete=models.SET_NULL, related_name="child_sessions",
    )
    parent_task = models.CharField(max_length=300, blank=True, default="")
    parent_claude_session = models.CharField(max_length=100, blank=True, default="")
    #: How this session stands to `parent_session`: `dispatch` (new work for it,
    #: started from its own prompt), `branch` (the parent's conversation carried on
    #: from a condensed copy) or `fork` (from an exact copy of its transcript).
    #: "" for a session with no parent. One vocabulary for every way a child is
    #: born: apps/canopy_sessions/lineage.py.
    relation = models.CharField(max_length=16, blank=True, default="")
    #: Who drives this child to done (apps/canopy_sessions/ownership.py): `managed`
    #: (an agent — the parent turn's — and it reports back to its parent), `handoff`
    #: (`handoff_to`, a person), or ""
    #: (no parent, or a row older than the rule). Changed only by `ownership.transition`.
    ownership = models.CharField(max_length=8, blank=True, default="", db_default="")
    handoff_to = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
    )
    handoff_reason = models.CharField(max_length=300, blank=True, default="", db_default="")
    #: The agent whose turn spawned it (`parent_turn`'s agent), kept so a managed
    #: child's access and the reaper do not walk the turn.
    owner_agent = models.ForeignKey(
        "agents.Agent", on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
    )
    #: What the orphan reaper (`reaper.reap`) or the turn-end settle (`housekeeping.settle`)
    #: decided: "" | `reaped` | `needs_judgment` | `settled`; and when (`reaped_at`, what the
    #: list's `since`/`until` read while it filters on `reap_state`).
    reap_state = models.CharField(max_length=16, blank=True, default="", db_default="")
    reaped_at = models.DateTimeField(null=True, blank=True)
    #: When it last reported its outcome back to its parent as finished (`final`,
    #: `lineage_api.report_back`). A managed child that reported back after its last turn
    #: started is done, not orphaned (`reaper.orphans`, `reaper.reap`).
    reported_back_at = models.DateTimeField(null=True, blank=True)
    #: When it last told its parent it is blocked. It waits for an answer until somebody writes in
    #: it or its agent reports the decision (`blocked.py`); until then no sweep closes it.
    blocked_at = models.DateTimeField(null=True, blank=True)
    #: What the agent said when it last handed the conversation back (`feed.attention`'s
    #: qualifier): `asks` (it needs an answer or a decision) or `finished` (it reports the
    #: work done), "" when it said nothing. Set by the agent itself (`POST /handback`), never
    #: parsed from its prose. Counts only for the turn it was set in: a turn that starts
    #: after `handback_at` makes it unknown again.
    handback = models.CharField(max_length=16, blank=True, default="", db_default="")
    handback_at = models.DateTimeField(null=True, blank=True)
    #: Whether it may close itself (apps/canopy_sessions/close_policy.py): True once its work succeeded, False never,
    #: None nobody said. And when that was last set: only what a person writes after it keeps the session open.
    close_when_finished = models.BooleanField(null=True, blank=True)
    close_when_finished_at = models.DateTimeField(null=True, blank=True)
    #: The work it is for, whose owner says whether it succeeded (`close_policy.register`). Set by canopy's own code
    #: only, never by a caller.
    work_kind = models.CharField(max_length=32, blank=True, default="", db_default="")
    work_ref = models.CharField(max_length=200, blank=True, default="", db_default="")
    #: What the session DID — repos, cwd, branches, PRs, edited directories and MCP
    #: tools — folded from its transcript rows as they are ingested. Shape, sources
    #: and limits: apps/canopy_sessions/activity.py. Served on SessionOut and
    #: filtered by the list's `?repo=` / `?branch=` / `?pr=`.
    activity = models.JSONField(default=dict, blank=True)
    #: `activity`'s filterable values as newline-delimited `kind:value` tokens
    #: (`repo:`, `remote:`, `branch:`, `pr:`), derived from it on every write
    #: (`activity.store`). A plain text column so the list filters are one
    #: portable `LIKE` — jsonb containment does not exist on the SQLite the tests
    #: run on, and a filter that only works in production is untested.
    activity_keys = models.TextField(blank=True, default="")
    #: What the attached page says it can do — the host's `registerAction`
    #: declarations, as a list of `{name, description, parameters}` where
    #: `parameters` is JSON-Schema.
    #:
    #: On the SESSION rather than the RunnerBinding because it describes the
    #: PAGE a viewer has open, not the runner backing the conversation. A
    #: session can be live with no page attached (the agent working alone), and
    #: then it correctly declares nothing.
    #:
    #: Modelled on ACP's client capabilities: the client tells the agent what it
    #: can be asked to do, and the agent calls it over the session. canopy takes
    #: the SHAPE rather than the wire format — the same move the ACP spec made
    #: for the laptop, which "keeps CDP+emdash and gains only the SHAPE".
    #:
    #: Replaced wholesale on each declaration, never merged: a page has one
    #: current set of capabilities, and a leftover action from the page the user
    #: navigated away from is one the agent would call into nothing.
    page_actions_available = models.JSONField(default=list, blank=True)

    #: What the attached page currently SHOWS, as opposed to what it can do.
    #: The other half of AG-UI's frontend split (shared state beside frontend
    #: tools), and the half prose pasted onto the first message would lack, read once at
    #: frame init. Here it is a thing the
    #: agent re-reads whenever it asks, so it cannot go stale mid-conversation.
    #:
    #: Carries a monotonic `version` assigned server-side. Bounded on write
    #: (see page_state.MAX_STATE_BYTES) — deliberately too small to hold the
    #: rows a page displays, because the contract is that a page sends its
    #: SELECTION and the agent re-reads the rows itself under the user's ACL.
    page_state = models.JSONField(default=dict, blank=True)
    #: The page the conversation was STARTED on: the `resource` of the first page
    #: state it declared (`page_state.set_page_state`), set once and never changed.
    #: `page_state` follows the person's screen and a sensitive conversation's is
    #: forgotten when its turn ends; this is provenance, so a host can ask "was this
    #: conversation begun on my page?" (the widget's `session` report). Only the
    #: resource URI, without query or fragment — never what the page showed.
    origin_resource = models.CharField(max_length=500, blank=True, default="")
    #: Push on EVERY finished turn, immediately — instead of the default, which
    #: waits until the session has been quiet for the recipient's
    #: `NotificationPreference.session_idle_minutes`. Off by default: a buzz per
    #: reply is only wanted for the chat you asked it for.
    notify_every_completion = models.BooleanField(default=False)
    #: When the "this chat has gone quiet" push is owed. Set when a turn ends,
    #: cleared by the next turn (the session was not done after all) and by the
    #: send itself. Drained by `apps.push.services.send_due_session_pushes` on the
    #: off-request clock (apps/common/ticks.py), not by a timer per session.
    finish_push_due_at = models.DateTimeField(null=True, blank=True, db_index=True)
    #: Retention (apps/retention): no Message with a `turn_index` below this may
    #: be written. The rows are a cache of a transcript on the runner's disk, and
    #: the runner re-ships them (backfill, reset, reconnect overlap), so deleting
    #: expired rows without a floor would undo itself the next time anyone opened
    #: the chat. Only ever rises; `persist_transcript_rows` enforces it.
    retention_floor_index = models.PositiveIntegerField(default=0)
    #: When retention last removed content from this session. Null = never.
    content_purged_at = models.DateTimeField(null=True, blank=True)
    #: The person whose session this is deleted its stored words
    #: (`content_deletion.delete_content`). THE tombstone: from then on it takes no
    #: more words from anywhere. Every runner path and every send is refused, and its
    #: row and ids stay for analytics. Never cleared. `DeletedTranscript` carries the
    #: same refusal to a new session row for the same Claude transcript.
    content_deleted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.CheckConstraint(
                # Never both — you chat WITH an agent, or IN a project, not both.
                condition=models.Q(agent__isnull=True) | models.Q(project=""),
                name="chat_session_not_agent_and_project",
            ),
        ]

    def __str__(self) -> str:  # pragma: no cover
        return f"session:{self.id.hex[:8]}:{self.status}"


class Message(models.Model):
    """A projected transcript row. User messages are written at send time; the
    rest are materialized from the TurnEvent ledger by the projection receiver.
    turn_index is monotonic per session (a session-wide order across turns)."""

    USER, ASSISTANT, TOOL_USE, TOOL_RESULT, SYSTEM = (
        "user", "assistant", "tool_use", "tool_result", "system",
    )
    ROLE_CHOICES = [
        (USER, "User"), (ASSISTANT, "Assistant"), (TOOL_USE, "Tool use"),
        (TOOL_RESULT, "Tool result"), (SYSTEM, "System"),
    ]

    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="messages")
    # Null for user messages (a human send precedes any turn execution).
    turn = models.ForeignKey(
        "harness.Turn", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="messages",
    )
    turn_index = models.PositiveIntegerField()
    role = models.CharField(max_length=12, choices=ROLE_CHOICES)
    content = models.JSONField(default=dict, blank=True)
    plaintext = models.TextField(blank=True, default="")
    # WHO wrote a user line: {"name", "user_id"} or {"name", "contact_id"}, parsed
    # from the marker canopy puts at the top of the delivered prompt
    # (`authorship.py`). Null for a line typed straight into emdash — attributing
    # that to the session owner would be a guess.
    author = models.JSONField(null=True, blank=True)
    # The Turn a user line was delivered by, from the same marker. What lets the
    # queued list (`send.queued_messages`) know a send has landed.
    source_turn_id = models.UUIDField(null=True, blank=True, db_index=True)
    # A USER row a person typed, decided once as the row is stored
    # (`transcript_read.mark_typed`, the `is_human_input` rule) — not a skill's or
    # slash command's injected body, a program's prompt, a compaction summary or
    # harness output. What the tail reaches back to, and what names a conversation.
    typed = models.BooleanField(default=False, db_default=False)
    # A SENSITIVE conversation's words ({"plaintext", "content"}), sealed to the
    # conversation's public key (`conversation_keys`, a `cc1:` envelope) and kept
    # apart from the columns above, which hold metadata only. canopy-web holds no key
    # that opens it: it hands the ciphertext, through `harness.sensitivity.readable`,
    # to the conversation's own people on its own chat surfaces, whose browsers
    # decrypt it.
    sealed = models.TextField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["turn_index"]
        constraints = [
            models.UniqueConstraint(
                fields=["session", "turn_index"], name="message_index_unique_per_session"
            )
        ]
        # A session's newest message by insert time, one probe each.
        indexes = [
            models.Index(fields=["session", "-created_at"], name="message_session_created_idx"),
            # A conversation's first typed line, its name in a list (`transcript_read.with_opening`): one
            # probe, not a read of every message the session holds.
            models.Index(fields=["session", "turn_index"], name="message_typed_idx",
                         condition=models.Q(role="user", typed=True)),
        ]

    def __str__(self) -> str:  # pragma: no cover
        return f"msg:{self.session_id.hex[:8]}:{self.turn_index}:{self.role}"


class DeletedTranscript(models.Model):
    """A Claude transcript whose session's words a person deleted: nothing shipped
    under this id is ever stored again, whichever session row it is shipped into.

    `Session.content_deleted_at` stops the session itself. This covers what that
    cannot: the same conversation arriving as a NEW session row, which is what happens
    when a box is paired again (a new `Runner`, whose report finds no binding for the
    task while the old runner's row still holds it) and goes on to ship the file still
    on its disk. No FK on purpose: a tombstone outlives whatever else happens to the row."""

    transcript_id = models.CharField(max_length=100, primary_key=True)
    session_id = models.UUIDField(db_index=True)
    deleted_at = models.DateTimeField(auto_now_add=True)

    def __str__(self) -> str:  # pragma: no cover
        return f"deleted-transcript:{self.transcript_id}"


class SessionReviewGrant(models.Model):
    """DEPRECATED: replaced by `CoachingOptIn` + `CoachingRole` (nothing reads this table; it is
    dropped in a later release, once the copy migration is behind us). It was a person's consent
    that ONE agent may read their sessions, to review them
    (a coach). The fifth leg of `access.visible_session_q`, scoped to that agent's
    own login (`Agent.user`) and this person's sessions, never a sensitive one.

    Only the person makes or ends it (`apps/contacts/session_reviewers.py`, from
    `/api/people/me/session-reviewers/`), each act on their audit. Revoking sets
    `revoked_at` and the leg drops the agent's next read; nothing revives a revoked
    row but a new grant. Read-only: it never lets the agent write, share or send
    into a conversation (`access.role_for` gives it a viewer at most)."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
                             related_name="session_review_grants")
    agent = models.ForeignKey("agents.Agent", on_delete=models.CASCADE,
                              related_name="session_review_grants")
    created_at = models.DateTimeField(auto_now_add=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "canopy_sessions_review_grant"
        ordering = ["-created_at", "-pk"]
        indexes = [models.Index(fields=["agent", "revoked_at"])]
        constraints = [models.UniqueConstraint(fields=["user", "agent"],
                                               condition=models.Q(revoked_at__isnull=True),
                                               name="session_review_grant_one_live")]


class CoachingOptIn(models.Model):
    """A person's LEARNING MODE: "canopy's coaches, and the admins of where I work, may read and
    analyze my sessions" (`apps/contacts/learning_mode.py`). The `individual` learning class is the
    same yes (`brain.consent` keeps the two equal), and its workspaces and standing rules say where
    it holds (`brain.eligibility.coaching_allows`).

    Deliberately names no agent and no reader. Who reads is derived, live: the designated coaches
    (`CoachingRole`, `access._coach_q`), the owners and admins of the session's workspace and the
    admins of the agent it was with (`access._learning_mode_q`); the person is shown that list.
    The person turns it on or off, or an owner of a workspace they are in does it for them there
    (`learning_mode.set_for`, the person is told); `set_by` and `created_at` say who and when,
    `revoked_by` who ended it. Every change is on the person's audit. Revoking sets `revoked_at`
    and every reader's next read drops. Read-only: it never lets anyone write, share, pull or send
    into a conversation (`access.role_for` gives a viewer at most), and never opens a sensitive one."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
                             related_name="coaching_opt_ins")
    #: Who turned it on: the person, or an owner acting for them. Null on a row older than the field.
    set_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                               related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    revoked_at = models.DateTimeField(null=True, blank=True)
    #: Who turned it off.
    revoked_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
                                   related_name="+")

    class Meta:
        db_table = "canopy_sessions_coaching_opt_in"
        ordering = ["-created_at", "-pk"]
        constraints = [models.UniqueConstraint(fields=["user"], condition=models.Q(revoked_at__isnull=True),
                                               name="coaching_opt_in_one_live")]


class CoachingRole(models.Model):
    """Who coaches, and for whom: an AGENT designated to coach the workspace `workspace` and
    everything below it in the tree. Coaching is a role an agent holds; no person is a coach.

    A workspace owner makes or ends it (`api_coaching`'s coaches routes); it opens nothing by
    itself: a coach reads only people who opted in (`CoachingOptIn`) and only sessions that live
    in a workspace its role covers (`access.coach_scope`), through its own login inside a running
    turn (`access.review_grantors`). Revoking sets `revoked_at`."""

    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE,
                                  related_name="coaching_roles")
    agent = models.ForeignKey("agents.Agent", null=True, blank=True, on_delete=models.CASCADE,
                              related_name="coaching_roles")
    granted_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                   on_delete=models.SET_NULL, related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "canopy_sessions_coaching_role"
        ordering = ["created_at", "pk"]
        constraints = [
            models.CheckConstraint(condition=models.Q(agent__isnull=False), name="coaching_role_is_an_agent"),
            models.UniqueConstraint(fields=["workspace", "agent"],
                                    condition=models.Q(revoked_at__isnull=True, agent__isnull=False),
                                    name="coaching_role_one_live_agent"),
        ]


#: On a `Session.metadata`: this chat was opened by a `SessionReviewAsk` for that session id.
REVIEW_METADATA_KEY = "reviews_session"
#: On a `Session.metadata`: this chat is one run of a brain learning feature (`brain.BrainRun`, its pk).
BRAIN_RUN_METADATA_KEY = "brain_run"


class SessionReviewAsk(models.Model):
    """A person asking ONE agent to review ONE of their sessions, from that session's
    page. Deliberately not a `SessionReviewGrant`: nothing that reads grants as "this
    person is coached" reads this table, so a row enrols nobody, uploads nothing more
    and appears on no roster. No agent's login reads under it: the turn runs confined in
    `published_profiles.SESSION_REVIEW` with no login at all, and reads `session` as the person,
    with a caller token pinned to it (`access.turn_reach`, `read_asked_session`).

    One row per (session, agent, person). Live until `expires_at` or `revoked_at`;
    asking again renews it. `review_session` is the conversation the ask opened. Only
    the person makes or ends it (`apps/contacts/session_review_asks.py`)."""

    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="review_asks")
    agent = models.ForeignKey("agents.Agent", on_delete=models.CASCADE, related_name="session_review_asks")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
                             related_name="session_review_asks")
    review_session = models.ForeignKey(Session, null=True, blank=True, on_delete=models.SET_NULL,
                                       related_name="+")
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "canopy_sessions_review_ask"
        ordering = ["-created_at", "-pk"]
        constraints = [models.UniqueConstraint(fields=["session", "agent", "user"],
                                               name="session_review_ask_one")]


class CoachingInclusion(models.Model):
    """A person including ONE of their own direct turns (a Claude Code session of theirs that used an
    agent, `harness.local_turns`, `Turn.ORIGIN_LOCAL`) in coaching. Nothing of a direct turn is ever
    included by default: no row, no coach read.

    Only the person makes or ends it (`apps/contacts/coaching_inclusions.py`), and it opens nothing by
    itself: a coach reads the turn only while every condition of `access.coach_reads_direct_turn` holds
    (the person in learning mode and among `review_grantors`, the agent's workspace in `coach_scope`,
    their consent allowing coaching there, never sensitive). One live row per (person, turn); the person
    switches a whole SESSION (one Claude session with one agent) on or off, and a live row on any turn of it
    covers every part, a part resumed later included (`access.included_direct_turn_ids`). Ending it sets
    `revoked_at`, and the coach's next read is refused."""

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
                             related_name="coaching_inclusions")
    turn = models.ForeignKey("harness.Turn", on_delete=models.CASCADE, related_name="coaching_inclusions")
    created_at = models.DateTimeField(auto_now_add=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "canopy_sessions_coaching_inclusion"
        ordering = ["-created_at", "-pk"]
        constraints = [models.UniqueConstraint(fields=["user", "turn"], condition=models.Q(revoked_at__isnull=True),
                                               name="coaching_inclusion_one_live")]


class SessionParticipant(models.Model):
    """Durable membership + role in a session (SP3 multiplayer). Presence — who is
    here *right now* — is ephemeral and lives in the cache (apps/canopy_sessions/presence.py);
    this row is the authority for access and role."""

    OWNER, EDITOR, VIEWER = "owner", "editor", "viewer"
    ROLE_CHOICES = [(OWNER, "Owner"), (EDITOR, "Editor"), (VIEWER, "Viewer")]

    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="participants")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    role = models.CharField(max_length=10, choices=ROLE_CHOICES, default=EDITOR)
    last_seen_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["session", "user"], name="one_participant_per_session_user"
            )
        ]

    def __str__(self) -> str:  # pragma: no cover
        return f"participant:{self.session_id.hex[:8]}:{self.user_id}:{self.role}"


class SessionSeen(models.Model):
    """When a person last opened a session (`feed.attention`'s `unseen`): one row per
    person and session, stamped by the session's detail read. Not a `SessionParticipant`
    on purpose: a participant row grants access, and opening a session you may read must
    not change who may read it."""

    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="seen_by")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    seen_at = models.DateTimeField()

    class Meta:
        constraints = [models.UniqueConstraint(fields=["session", "user"], name="one_seen_per_session_user")]


class SessionKey(models.Model):
    """A SENSITIVE conversation's key pair, public half only
    (`conversation_keys`).

    Every stored message's words are sealed to `public_jwk`; the private half exists
    only wrapped to each of the conversation's people (`SessionKeyWrap`), so canopy-web
    can write the conversation and never read it back.

    A conversation may hold several VERSIONS while a rotation is unfinished
    (`key_rotation`): the newest is the one new words are sealed to; an older one stays
    until no stored row is sealed to it any more, and is then deleted with its wraps.
    Every version is bound to the same `conversation`."""

    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="conversation_keys")
    #: 1 for the key a conversation is born with; each rotation adds the next.
    version = models.PositiveIntegerField(default=1, db_default=1)
    #: The conversation the key pair was made for, bound into every seal and wrap. The
    #: session's own id, except on a fork or successor that carries the same key on.
    conversation = models.UUIDField()
    #: The public half: an EC P-256 JWK {kty, crv, x, y}, or (chat-v3) an RSA-4096 one
    #: {kty, n, e}.
    public_jwk = models.JSONField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["session", "version"], name="one_session_key_per_version"),
        ]

    def __str__(self) -> str:  # pragma: no cover
        return f"session-key:{self.session_id.hex[:8]}:v{self.version}"


class SessionKeyWrap(models.Model):
    """One person's copy of a conversation's private key (one version of it), wrapped to
    their vault key: ECDH-ES to their P-256 key, or (chat-v3) RSA-OAEP to their RSA-4096
    key. Made by canopy-web for the starter when the key is made, and by a browser
    already in the conversation for anyone it adds or rotates the key for."""

    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="key_wraps")
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    #: Which `SessionKey.version` this is a copy of.
    version = models.PositiveIntegerField(default=1, db_default=1)
    #: A registry envelope: {"alg": "ecdh-es", "epk", "n", "ct"} or
    #: {"alg": "rsa-oaep-4096", "kid", "wk", "n", "ct"}.
    wrap = models.JSONField()
    #: The RFC 7638 thumbprint of the person's P-256 vault key (it names their keyset;
    #: their RSA key is bound to it): a person who has since replaced their vault key is
    #: told so instead of failing to open it.
    recipient_jkt = models.CharField(max_length=64)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL,
                                   null=True, blank=True, related_name="+")

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["session", "user", "version"],
                                    name="one_key_wrap_per_session_user_version"),
        ]

    def __str__(self) -> str:  # pragma: no cover
        return f"session-key-wrap:{self.session_id.hex[:8]}:{self.user_id}:v{self.version}"


class PageAction(models.Model):
    """One agent-initiated call into the page a user is looking at.

    **Why a row and not just a frame.** `RunnerBinding.pending_answer`'s
    docstring records what a frame-only verb costs: a control frame published
    while the consumer is away lands in a group with nobody listening and is
    discarded, the caller reads success, and nothing happens — "the purest form
    of clicking does nothing". A page action has the same shape and a worse
    failure, because the agent would report having closed twelve items that
    are still there. So the frame is the doorbell and this is the record.

    **Why it is NOT drained like `pending_answer`.** A runner comes back and
    drains its queue; a browser tab may simply never return. Queuing would turn
    "I cannot do that" into a lie that resolves at an unpredictable moment, so
    an unanswered action EXPIRES rather than waiting — see `status`. The agent
    is told the page was not open, which is true and actionable.

    Scoped to a session because that is what the page and the agent share: the
    user is looking at a page, that page is attached to this session, and the
    agent driving the session is the only one who may call into it.
    """

    PENDING, DONE, FAILED, EXPIRED = "pending", "done", "failed", "expired"
    STATUS_CHOICES = [
        (PENDING, "Pending"), (DONE, "Done"),
        (FAILED, "Failed"), (EXPIRED, "Expired"),
    ]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    session = models.ForeignKey(
        Session, on_delete=models.CASCADE, related_name="page_actions"
    )
    #: The host-declared action name, e.g. "declineTasks".
    name = models.CharField(max_length=120)
    #: Arguments as the agent supplied them. Validated against the host's
    #: declared JSON-Schema before the row is written, so a stored row is one
    #: the page agreed to accept.
    args = models.JSONField(default=dict, blank=True)

    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=PENDING)
    #: Whatever the host's callback returned, JSON-encodable.
    result = models.JSONField(null=True, blank=True, default=None)
    #: A host refusal ("this count is closed") or an execution error. A refusal
    #: is a FAILED action with a reason, never a silent success — an agent that
    #: cannot tell those apart carries on as though the page changed.
    error = models.TextField(blank=True, default="")

    created_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    #: Who the action ran as. The page executes in this user's browser session,
    #: so this is also the identity whose permissions actually applied.
    requested_for = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+"
    )

    class Meta:
        db_table = "session_page_actions"
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["session", "status"])]

    def __str__(self) -> str:  # pragma: no cover
        return f"page-action:{self.name}:{self.status}"


class Draft(models.Model):
    """One person's outgoing message in a session. One OPEN draft (slot='next')
    per (session, author) — everyone types in their own box, and the others see
    it live as a `draft.typing` row. It replaced a single shared
    draft with a 2s soft lock, which made two people who wanted to speak at once
    queue for the keyboard. `version` still guards one person's own tabs."""

    LIVE, TYPING, HIDDEN = "live", "typing", "hidden"
    VISIBILITY_CHOICES = [(LIVE, "Live"), (TYPING, "Typing"), (HIDDEN, "Hidden")]

    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="drafts")
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    slot = models.CharField(max_length=16, default="next")
    body = models.TextField(blank=True, default="")
    version = models.PositiveIntegerField(default=0)
    #: What the author lets OTHERS see of this draft while it is in progress —
    #: the words (`live`), just the fact of typing (`typing`), or nothing at
    #: all until send (`hidden`). Chosen per person, per browser; the server is
    #: the only place the rule lives (`serializers.peer_draft_dto`), so the
    #: words physically never leave it for `typing`/`hidden`.
    visibility = models.CharField(max_length=8, choices=VISIBILITY_CHOICES, default=LIVE)
    updated_at = models.DateTimeField(auto_now=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["session", "author"],
                condition=models.Q(slot="next"),
                name="one_open_draft_per_session_author",
            )
        ]

    def __str__(self) -> str:  # pragma: no cover
        return f"draft:{self.session_id.hex[:8]}:v{self.version}"


class RunnerBinding(models.Model):
    """The live pointer from a Session to the runner currently backing it, plus
    the cheap tail read-model. Absorbs the old harness.EmdashSession. Null when
    nothing is live for the session."""

    session = models.OneToOneField(
        Session, on_delete=models.CASCADE, related_name="runner_binding"
    )
    runner = models.ForeignKey(
        "harness.Runner", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="session_bindings",
    )
    # Engine-agnostic handle the runner uses to resume/inject (was emdash_task).
    session_key = models.CharField(max_length=255, blank=True, default="")
    # The other half of that handle: the emdash PROJECT the task lives under, i.e.
    # a cache of `session.emdash_project` (`project`, or the agent's slug for an
    # agent chat). It is here because `session_key` alone is NOT an identity —
    # emdash task names are scoped to a project, and the same name in two projects
    # is two different conversations.
    #
    # Every OTHER part of the system already keys on the pair: the runner resolves a
    # transcript by (project, task), which is why `get_session_streams` ships
    # `session.emdash_project` alongside `session_key`. Only the report loop's own
    # upsert keyed on the bare name, so the two collapsed into one row — and because
    # the report deduplicates before it upserts, the loser was not merely mislabelled
    # but dropped from the report entirely, invisible on the web with no error
    # anywhere. For example, a session titled "issues" reported
    # `project: "ace"` while serving a connect-labs transcript (its live tail was
    # `gh issue close 1195 -R dimagi-internal/connect-labs`), because an `issues`
    # task under `ace` had claimed the name first.
    #
    # Denormalised rather than joined because it is half of a UNIQUE constraint, and
    # a constraint cannot span tables. Backfilled from `session.emdash_project` in
    # 0021; written by the report loop and by `record_session` thereafter. Blank is a
    # real value (a runner that sends no project), and blanks match each other, so a
    # deployment that never reports a project degrades to exactly today's behaviour.
    emdash_project = models.CharField(max_length=100, blank=True, default="")
    # Durable thread identity (absorbed from SessionLink). For a chat session this
    # is str(session.id); for a phone/agent/project thread it's the topic key
    # (e.g. "phone:jj:canopy-web" or "<target>:<turn_id>"). The reuse lookup keys on
    # (session's target, thread_key).
    thread_key = models.CharField(max_length=255, blank=True, default="", db_index=True)
    # The macOS host that owns the live session — emdash is per-macOS-account, so a
    # session is reusable ONLY by the runner whose host matches (two-account failover).
    host = models.CharField(max_length=200, blank=True, default="")
    # Durable board-task context carried for rehydration (was SessionLink.agent_task_ext_id).
    agent_task_ext_id = models.CharField(max_length=255, blank=True, default="")
    # WHICH transcript this session's Message rows were derived from — the Claude
    # session uuid (the .jsonl stem), reported by the runner on every ship.
    #
    # `session_key` is the emdash task NAME, and names are reused. `emdash_project`
    # above settles the CROSS-project half of that (two live `issues` tasks in two
    # repos are now two rows); this field owns the half no key can settle — reuse
    # within one project OVER TIME. Close a task called "bednet" and start another
    # under the same name in the same repo and this binding is legitimately
    # re-pointed at the new conversation, while the old one's rows stay attached.
    # That alone renders one session as another; worse, `turn_index` is a PER-FILE ordinal, so the
    # first_index/last_index markers computed off the old file are meaningless
    # against the new one. For example a 593-record
    # predecessor left last_index=37,696 against a live 384-record transcript whose
    # highest possible ordinal was 24,575, so every record of the live session sat
    # BELOW the marker and the runner shipped nothing — the panel was pinned to a
    # day-old conversation with no way to self-heal.
    #
    # Recording the identity makes the mismatch detectable, which is the whole
    # point: on a change the new transcript opens a new epoch above the held rows
    # (see transcript_ingest.ensure_transcript_identity; a blank prior id still drops and
    # re-derives, as `Session.ordinal_scheme` does for a change of ordinal
    # SCHEME). Blank = never reported (an old
    # runner, or a session whose runner has not shipped since this landed).
    transcript_id = models.CharField(max_length=100, blank=True, default="")
    # WHICH emdash task this binding is for — emdash's own `tasks.id`, reported by
    # the runner on every session report (`task_uid`). The other half of "names are
    # reused over time", settled at the source instead of inferred from the
    # transcript: the id is stable across everything that legitimately continues
    # ONE task (`claude --resume`, `--continue`, `/clear`, a runner restart) and new
    # for every new task, whatever it is called.
    #
    # `fork_if_name_reused` already forks a successor when a name comes back — but
    # only for a session the server had ARCHIVED first, and archiving takes two
    # complete reports of absence (or an explicit archived signal). Close a task and
    # open its namesake inside that window, or on a report the runner's limit cut
    # short, and the new conversation was matched to the old record and wiped its
    # rows (`ensure_transcript_identity`). Observed: 5 of
    # 20 core Supply sessions folded into namesakes — one `supply` record spanned
    # three separate tasks over months.
    #
    # Blank = never reported (an old runner, a desktop session with no emdash task,
    # a cloud runner). Blank on either side makes no claim and never forks.
    task_uid = models.CharField(max_length=100, blank=True, default="")
    # How far this session's `turn_index` space has been SHIFTED past the history
    # already held — added to every incoming transcript ordinal before it becomes
    # a Message row, and subtracted again when the markers are reported back to
    # the runner (apps/harness/api.py::get_session_streams).
    #
    # It exists for TRANSFER (placement.transfer_session). A transfer re-points
    # this binding at another box, which cannot resume the old box's claude
    # session — it opens a fresh one, whose transcript ordinals restart near 0.
    # Those collide head-on with the ordinals the previous box already wrote
    # (`message_index_unique_per_session`), and `transcript_id` disagreeing would
    # send `ensure_transcript_identity` in to drop the lot. Both of those are
    # correct for the case that field was built for — a REUSED emdash task name
    # pointing at a genuinely different conversation, where the old rows are
    # another thread's and must go. A transfer is the opposite: same conversation,
    # new box, and the history is the thing being carried across.
    #
    # So the offset makes the successor's ordinals land ABOVE the predecessor's
    # instead of on top of them, and `ensure_transcript_identity` scopes its drop
    # to at-or-above the offset — the current epoch — leaving everything below it
    # alone. One monotonic index space is preserved, which is what `ordering =
    # ["turn_index"]`, the unique constraint, and every pagination query already
    # assume; the alternative (a second `segment` coordinate) would have made all
    # three of those wrong at once.
    #
    # Aligned to `BLOCK_STRIDE` so a stored index stays decomposable back into
    # (record, block) after subtracting the offset. 0 = never transferred, which
    # is every session that predates this and the overwhelming majority after.
    index_offset = models.PositiveIntegerField(default=0)
    # Where each transcript this binding has shipped is held, so one the session
    # comes BACK to is recognised instead of stored again:
    # `{transcript id: {"segments": [[first ordinal, offset], ...], "next": ordinal}}`.
    # A segment holds the ordinals from its first one up to the next segment's;
    # `next` is the first ordinal not held when the binding last left it. Written
    # only by `transcript_ingest` (`_leave_transcript`, `_adopt_transcript`).
    transcript_epochs = models.JSONField(default=dict, blank=True, db_default={})
    # Transfer provenance — WHICH box this conversation came from and when. Kept
    # because after a transfer the binding's `runner` is the new box and nothing
    # else records that the session ran somewhere else first; a reader trying to
    # explain a jump in `turn_index` (the offset) needs to see the reason for it.
    transferred_at = models.DateTimeField(null=True, blank=True)
    transferred_from = models.ForeignKey(
        "harness.Runner", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="session_bindings_transferred_away",
    )
    # Liveness: a viewer is attached, so the bound runner should stream this
    # session's events up live. Toggled by the attach registry on the 0<->1 edge.
    stream_desired = models.BooleanField(default=False)
    # On-demand history promotion: the client asked for full history on a local
    # session with no Message rows. The bound runner ships its transcript, the
    # server writes rows once, and clears this. (Server-full is then inferred from
    # Message existence — no second flag.)
    backfill_requested = models.BooleanField(default=False)
    tail = models.JSONField(default=list)          # last N conversational messages
    # The dialog this session is blocked on, or None. Re-derived from the
    # transcript on every session report, so it is a CACHE of what the agent is
    # waiting on rather than a record — the same relationship `tail` has, and
    # for the same reason: the transcript is the durable thing.
    #
    # It lives here, not on Session, because it is a property of the LIVE
    # session on a particular box. A session with no binding has no screen to be
    # blocked on, and one whose binding moved is answered on the new runner.
    pending_question = models.JSONField(null=True, blank=True, default=None)
    # What this session's subagents are doing — one small dict each
    # (`canopy_transcript.summarize_subagents`): which `Agent` call started it,
    # running or done, how many steps, the latest one. A cache of the side files
    # Claude Code writes beside the transcript, re-sent by the runner whenever
    # one changes, like `tail` and `pending_question`. Without it a background
    # agent's row reads finished the moment it is launched.
    subagents = models.JSONField(default=list, blank=True)

    # A human's answer, waiting for the runner to press it.
    #
    # `{"id": "<uuid>", "option": <int|null>, "at": <epoch>}`.
    #
    # An answer sent ONLY as a WebSocket control frame is lost when that
    # channel is down the frame lands in a Channels group with no consumer and is
    # discarded — while the runner still heartbeats over REST, so it reads ONLINE,
    # `is_reachable` is true, and the API answers `ok:true`. Nothing anywhere
    # records that the tap was lost. If the control
    # channel reconnects, an answer sent while it was down never reaches the
    # runner at all — no keystroke, no refusal, no log line.
    # That is the purest form of "clicking does nothing".
    #
    # So the frame becomes the doorbell and this is the record: the runner drains
    # it on the poll tick it already runs, exactly as it does for backfills and
    # streams. A dropped channel now costs one tick of latency instead of the
    # answer. Same "push is the doorbell, the timer is the auditor" shape as
    # inbound mail and runner updates.
    #
    # Carries an `id` because applying an answer twice means a SECOND keystroke
    # into a session that has moved on: the runner echoes the id back and the
    # server clears only that one.
    pending_answer = models.JSONField(null=True, blank=True, default=None)

    # A stop asked of this session that its runner has not carried out yet:
    # {"id": str, "at": epoch seconds}. `control.interrupt_session` writes it
    # beside the `runner.session_interrupt` frame (the doorbell); the runner drains
    # it on its poll tick (`GET /runners/{id}/session-interrupts`) and retires it by
    # id (`POST .../session-interrupt-result`). Older than `control.INTERRUPT_TTL`
    # it is no longer offered: a stop is about the work running when it was asked.
    pending_interrupt = models.JSONField(null=True, blank=True, default=None)

    # A close the runner has not carried out yet — same reasoning as
    # `pending_answer`, for the other verb that only ever existed as a WS frame.
    # A real close: the API answers
    # `{"ok":true,"closing":true}` and the runner logged nothing at all — no
    # attempt, no error — so the emdash task stayed open and the session stayed
    # active forever. `/close`'s own fallback ("the task's plain absence from the
    # following report retires it anyway") assumes the runner DELETED the task,
    # which never happens if the frame is lost.
    close_requested = models.BooleanField(default=False)
    # Why the runner's last attempt to close this session FAILED, in a short
    # human sentence ("emdash unreachable over CDP"), and when. Blank = no failed
    # close outstanding. Written by the runner (POST /runners/{id}/close-results)
    # from every close path — the phone's, and the menu bar's "Close sessions",
    # which runs on the box with no server request behind it. Before this the
    # reason lived only in ~/.canopy/runner.log, often in another macOS user's
    # home folder, and the session just stayed open in Supervisor.
    #
    # Cleared by a successful close, by a new close request (Retry), and by the
    # task no longer being reported (the close is satisfied either way).
    close_error = models.CharField(max_length=300, blank=True, default="")
    close_error_at = models.DateTimeField(null=True, blank=True)
    # Consecutive COMPLETE reports from this binding's own runner that did not
    # include its task. A report that arrives is an observation of the whole
    # open set (a runner that cannot read emdash sends none), so absence from
    # one means the task was closed — unlike a laptop asleep, which sends
    # nothing. Two in a row before it counts, to absorb one flickering read.
    # Reset whenever the task is reported. See replace_reported_sessions.
    missed_reports = models.PositiveSmallIntegerField(default=0)
    summary = models.TextField(blank=True, default="")
    status = models.CharField(max_length=40, blank=True, default="")
    # The ENGINE's own answer to "is this session working right now" — emdash's
    # per-conversation `agent_status` ("working" | "awaiting-input"), reported every
    # tick. Blank means the runner could not answer (predates the field, no emdash,
    # drifted schema), NOT "idle": `is_session_running` falls back to activity
    # recency for a blank, and only trusts a non-blank value. "interrupted" is the
    # runner's correction: emdash says working, the transcript ends in an Escape.
    agent_status = models.CharField(max_length=40, blank=True, default="")
    # The runner's dissent from `agent_status`: it says "not working", but the session
    # is still writing. emdash's flag has no way back to "working" without a human
    # prompt, so a turn that ended only to hand off to a background subagent leaves it
    # pinned at "completed" for the rest of the session — see
    # `is_session_running` and canopy_runner.sessions.annotate_engine_staleness.
    agent_status_stale = models.BooleanField(default=False)
    last_interacted_at = models.DateTimeField(null=True, blank=True)
    live_seen_at = models.DateTimeField(null=True, blank=True)
    # Stamped ONLY by the report loop (apps/harness/session_sync.py::
    # replace_reported_sessions) — deliberately NOT by record_session, which BOTH
    # runners call. That asymmetry is the whole point: it makes "a runner is
    # reporting an emdash task for this session" an observable fact rather than
    # something inferred from Runner.kind (which answers "what program is this",
    # a different question, and is already deprecated as a behavioural input).
    # `live_seen_at` cannot answer it — the cloud runner's record_session stamps
    # that too, and writes a Claude session id into session_key where the laptop
    # writes an emdash task name. Read against the same stale_cutoff() the session
    # list uses, so "reported" and "live" can never mean different windows.
    reported_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ["-last_interacted_at"]
        constraints = [
            # (runner, emdash_project, session_key) — NOT (runner, session_key).
            # See `emdash_project` above: the bare name is not an identity, and a
            # constraint on it forces two projects' same-named tasks to share one
            # binding. Widening the key can never break an existing row.
            models.UniqueConstraint(
                fields=["runner", "emdash_project", "session_key"],
                condition=models.Q(runner__isnull=False) & ~models.Q(session_key=""),
                name="one_binding_per_runner_project_session_key",
            ),
        ]

    def __str__(self) -> str:
        return f"binding<{self.session_key}>"

    def reusable_by(self, runner) -> bool:
        """True if this runner owns the live session (same runner + same macOS host)
        and a concrete session_key is recorded. The runner STILL verifies the task
        exists in its own emdash before driving it — this is the server-side gate.
"""
        return bool(
            self.session_key
            and self.runner_id == runner.id
            and self.host
            and self.host == runner.host
        )


class Attachment(models.Model):
    """A file a human attached to a chat — today, a screenshot they want the agent
    to look at.

    Bytes live in S3 (`storage_key`), never in the row: they are handed to the
    browser to render inline AND downloaded by the runner into the agent's
    workspace, so both readers stream from one place.

    The lifecycle is upload-then-bind. An attachment is created UNBOUND
    (`message` null) the moment the file lands, because the composer uploads
    while you are still typing — the message it belongs to does not exist yet.
    Sending binds it. An unbound attachment is therefore either in-flight or
    abandoned (you attached, then closed the tab); it is scoped to its session so
    it can never leak into another conversation, and is safe to sweep.
    """

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    session = models.ForeignKey(
        Session, on_delete=models.CASCADE, related_name="attachments"
    )
    # SET_NULL, not CASCADE: losing the message must not silently destroy bytes
    # the agent may still be reading. The row becomes unbound and sweepable.
    message = models.ForeignKey(
        Message, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="attachments",
    )
    uploaded_by = models.ForeignKey(
        "auth.User", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="chat_attachments",
    )
    filename = models.CharField(max_length=255)
    content_type = models.CharField(max_length=100)
    size_bytes = models.PositiveIntegerField()
    # Where the bytes are in the bucket. Stored rather than derived so the key
    # scheme can change without orphaning everything written under the old one.
    storage_key = models.CharField(max_length=500)
    # When this attachment was included in a send. `message` cannot carry that
    # on its own: a RUNNER-origin session writes NO user Message row (the
    # transcript is its durable source), so those attachments would stay
    # message=NULL forever and be swept into every subsequent send. "Pending"
    # is therefore sent_at IS NULL, not message IS NULL.
    sent_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    # A file in a SENSITIVE conversation (`private_attachments`) is two things. The
    # agent's copy is the bytes at `storage_key`, held like the turn's prompt: only
    # until the turn that claimed it (`turn`) fetches it or ends, then deleted with
    # `filename`. The people's copy is sealed in their browser to the conversation's
    # key, which canopy-web cannot open: the name and type in `sealed_name` (a `cf1:`
    # envelope) and the bytes at `sealed_blob_key`. `size_bytes` is then a bucket and
    # `content_type` a family, never the file's own.
    sensitive = models.BooleanField(default=False)
    turn = models.ForeignKey(
        "harness.Turn", on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
    )
    sealed_name = models.TextField(null=True, blank=True)
    sealed_blob_key = models.CharField(max_length=500, blank=True, default="")

    class Meta:
        ordering = ["created_at"]
        indexes = [models.Index(fields=["session", "message"])]

    def __str__(self) -> str:  # pragma: no cover
        # A private conversation's file is never named, here or in any log.
        return f"attachment:{str(self.id)[:8]}" + ("" if self.sensitive else f":{self.filename}")


class SessionSecret(models.Model):
    """A secret a person handed to one chat without it entering the chat.

    The use: "here is a GitHub token, put it in that repo's Actions secrets".
    Typed into the chat, the token lands in the transcript, the runner's
    terminal, the model's context and every copy of all three. Shared here, the
    chat carries only its NAME, and the agent spends it with `canopy secret
    exec`, which injects the value into one command and masks it out of that
    command's output — so the model never reads it.

    canopy-web cannot read it: the sharer's browser seals it (`zks1`) to the
    device keys of the machine running the chat, and canopy-web keeps only that
    (`secrets.py`). The list returns names and timestamps; the sealed value goes
    only to the session holding the chat's key.

    Scoped to the session on purpose. It is a hand-off, not a store: the agent
    moves the value to where it belongs, and a session-scoped row cannot leak
    into another conversation. Closing or deleting the session takes it along.
    """

    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="secrets")
    #: Upper-case env-var shape, so the reference doubles as the variable
    #: `canopy secret exec` sets by default.
    name = models.CharField(max_length=64)
    #: `zks1:` — sealed in the sharer's browser to the chat's machine (zk-v1 §6,
    #: bound to `session:<id>` at kv 0). canopy-web cannot open it.
    value_zk = models.TextField()
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+",
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    #: When a value was last handed out, so the sharer can see it was used.
    last_used_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ["name"]
        constraints = [
            models.UniqueConstraint(fields=["session", "name"], name="one_value_per_session_secret"),
        ]

    def __str__(self) -> str:  # pragma: no cover
        return f"secret:{str(self.session_id)[:8]}:{self.name}"


class ChatKey(models.Model):
    """The credential that says "this request comes from THAT chat's session".

    What a chat's own secrets and its page context need to know is whether the
    caller is the conversation bound to this chat — not which account it signs
    in as. Two indirect facts would not do: the caller
    was the chat's agent (`Agent.user`, a login shared by EVERY turn of that
    agent) and knew the chat's Claude session id (a value that can be found,
    not one that was given). Brittle, and it made an identity link carry a
    permission.

    A chat key inverts it: canopy ISSUES the permission. When a runner claims a
    chat's turn, canopy mints a key for that chat and hands it only to that
    runner, which gives it only to the Claude session driving the chat (the
    turn's environment on a cloud box, a 0600 file on a laptop). Presenting it
    reaches that chat's secrets and page and nothing else — no other chat, no
    other session of the same agent, no scheduled job.

    Scoped to the CHAT, not the turn, because Claude Code sets MCP headers once
    per session connect and a chat's session spans many turns. Minted fresh on
    every claim and expiring after `chat_keys.LIFETIME`, so a key outlives the
    conversation it was issued for by at most that long. Stored as a sha256,
    like every other token here; the raw value exists only in the claim response.
    """

    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="keys")
    token_hash = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()

    def __str__(self) -> str:  # pragma: no cover
        return f"chatkey:{str(self.session_id)[:8]}"


class TransferRequest(models.Model):
    """A request to move a session onto another runner, waiting on that runner's
    administrator.

    A transfer runs the session on someone else's box and Claude subscription, so
    the person who administers the TARGET decides — not whoever happens to be able
    to write to the session. Built for the first box run by someone other than the
    operator: a colleague can be handed a thread the operator started,
    and the operator can pull one back, without either reaching onto the other's
    machine unasked. A requester who already administers the target needs nobody's
    yes, and their request is recorded already approved — an audit row, not a gate.

    `after_turn` is a move that needs nobody's yes, asked for while a turn was still
    running (an agent asked to move the conversation it is answering in): it is made
    the moment no turn runs (`transfer_requests.after_turn`).
    """

    PENDING, AFTER_TURN, APPROVED, DECLINED, CANCELLED, EXPIRED = (
        "pending", "after_turn", "approved", "declined", "cancelled", "expired",
    )
    #: Not decided yet: waiting for a yes, or for the running turn to end.
    OPEN = (PENDING, AFTER_TURN)
    STATUS_CHOICES = [(s, s) for s in (PENDING, AFTER_TURN, APPROVED, DECLINED, CANCELLED, EXPIRED)]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="transfer_requests")
    to_runner = models.ForeignKey(
        "harness.Runner", on_delete=models.CASCADE, related_name="transfer_requests",
    )
    # Where it was when asked — what the approver is taking it FROM. Not re-read at
    # approval: the source can change in between, and the record should say what
    # was asked.
    from_runner = models.ForeignKey(
        "harness.Runner", on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
    )
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, related_name="+",
    )
    brief = models.TextField(blank=True, default="")
    # The agent CLI to continue on, when the move changes it (`SessionHandoff.to_cli`).
    cli = models.CharField(max_length=32, blank=True, default="", db_default="")
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default=PENDING)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    # The transfer turn an approval launched — the proof it actually moved.
    turn_id = models.UUIDField(null=True, blank=True)
    note = models.CharField(max_length=300, blank=True, default="")
    # Moved by an administrator emptying the box it was on, who may not read it
    # (`runner_leave._authority`): its title and brief are not shown to them, and its
    # owner is told (`attention_moved`).
    mover_cannot_read = models.BooleanField(default=False, db_default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            # One open request per session: two pending moves to different boxes
            # would let whichever approver answers second silently undo the first.
            models.UniqueConstraint(
                fields=["session"], condition=models.Q(status__in=["pending", "after_turn"]),
                name="one_open_transfer_request_per_session",
            ),
        ]

    def __str__(self) -> str:  # pragma: no cover
        return f"transfer-request:{str(self.session_id)[:8]}->{self.to_runner_id}:{self.status}"


class SessionHandoff(models.Model):
    """The WORK half of one transfer (`handoff.py`): what the source box packed,
    whether the target unpacked it, and whether the source's task was closed.

    A transfer carries the conversation by itself; this carries the worktree — the
    branch, local-only commits, staged/unstaged diffs and untracked files — so the
    target starts where the source stopped, not from a blank checkout. Each of its
    three steps can fail on its own and each says so:

    * `capture_status` — did the SOURCE pack it? `unreachable` and `not_asked`
      transfer with NO SNAPSHOT; `timed_out` means it never answered in time;
      `nothing` means it had no worktree for the session, so there was nothing to pack.
    * `restore_status` — did the TARGET unpack it, and does `git status` match?
    * `close_status` — did the source's task go away? Closed only after a verified
      restore (or once a late snapshot is safely held); `kept` when closing it
      would lose work nobody else holds. `failed`/`kept` raise an alert.

    The source's identity (`source_session_key`/`source_project`) is copied here
    because the transfer clears it off the binding — and it is what the source
    runner needs to find the worktree, and the report path needs to NOT re-file
    the task as a new session while it is still open (`replace_reported_sessions`).
    """

    PENDING, CAPTURED, FAILED, UNREACHABLE, TIMED_OUT, NOT_ASKED = (
        "pending", "captured", "failed", "unreachable", "timed_out", "not_asked")
    #: The source had no worktree for the session at all: no work could be lost, so
    #: its task closes at once instead of being kept as "the only copy".
    NOTHING = "nothing"
    RESTORED, MISMATCH = "restored", "mismatch"
    CLOSED, KEPT = "closed", "kept"
    #: The task is not ours to close any more: the session came back into it (it is
    #: the live task again), or a later move from the same task took over its close
    #: (`handoff.settle_superseded`). Nothing was closed and nothing is owed.
    SUPERSEDED = "superseded"

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="handoffs")
    source_runner = models.ForeignKey(
        "harness.Runner", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    target_runner = models.ForeignKey(
        "harness.Runner", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    source_session_key = models.CharField(max_length=255, blank=True, default="")
    source_project = models.CharField(max_length=255, blank=True, default="")
    source_transcript_id = models.CharField(max_length=100, blank=True, default="")
    requested_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    brief = models.TextField(blank=True, default="")
    # The session was cut off to be moved: its turn on the target carries on with the
    # work instead of reporting and waiting. `carries_on_from` is the run that was cut
    # off, whose asker and access the carrying-on turn keeps.
    carry_on = models.BooleanField(default=False, db_default=False)
    carries_on_from = models.ForeignKey("harness.Turn", on_delete=models.SET_NULL, null=True,
                                        blank=True, related_name="+")
    # The asker, as the transfer turn will carry it (`apps/harness/initiator.py`).
    initiator = models.JSONField(null=True, blank=True, default=None)
    # Pack the Claude transcript too: the target runs Claude itself and can resume it.
    want_transcript = models.BooleanField(default=False)
    # The agent CLI the conversation continues on, when the move changes it
    # (`harness.clis`); "" = it stays on its own. A change never resumes: the new
    # CLI starts a fresh session from the handoff's prompt, and the conversation
    # is held to the new CLI when the handoff settles.
    to_cli = models.CharField(max_length=32, blank=True, default="", db_default="")

    capture_status = models.CharField(max_length=12, default=PENDING)
    capture_note = models.CharField(max_length=500, blank=True, default="")
    manifest = models.JSONField(null=True, blank=True, default=None)
    parts_received = models.PositiveSmallIntegerField(default=0)
    # Settle without the snapshot after this: a source that never answers must not
    # hold the session hostage.
    deadline = models.DateTimeField(null=True, blank=True)
    captured_at = models.DateTimeField(null=True, blank=True)
    # The source's last failed try at packing: newer runner code gets one more (`handoff.repack_q`).
    pack_failed_at = models.DateTimeField(null=True, blank=True)

    # The transfer turn, enqueued once the capture settles (`handoff.settle`).
    turn = models.ForeignKey("harness.Turn", on_delete=models.SET_NULL, null=True, blank=True,
                             related_name="+")
    settled_at = models.DateTimeField(null=True, blank=True)
    # Nobody asked for this move (its machine is being emptied), so it wakes no agent:
    # it settles PARKED (`parked_at`), the snapshot held here, and the transfer turn is
    # enqueued when someone writes in the session (`handoff.wake`, which ends `quiet`).
    quiet = models.BooleanField(default=False, db_default=False)
    parked_at = models.DateTimeField(null=True, blank=True)
    # The conversation was already closed when its machine left, and may hold work nobody pushed
    # (`closed_work.py`). It stays closed; `work_of` is the person who is told.
    closed_session = models.BooleanField(default=False, db_default=False)
    work_of = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                related_name="+")
    # The target was told it has the conversation (a resumed transcript), not a summary.
    resume_planned = models.BooleanField(default=False)

    restore_status = models.CharField(max_length=12, blank=True, default="")
    restore_report = models.JSONField(null=True, blank=True, default=None)
    restored_at = models.DateTimeField(null=True, blank=True)

    close_status = models.CharField(max_length=12, blank=True, default="")
    close_error = models.CharField(max_length=500, blank=True, default="")
    # A person said "close it anyway" to a `kept` task.
    close_forced = models.BooleanField(default=False)
    closed_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        indexes = [models.Index(fields=["source_runner", "close_status"])]

    @staticmethod
    def parked_q() -> models.Q:
        """Moved without waking its agent, and nobody has written in it since."""
        return models.Q(quiet=True, parked_at__isnull=False)

    @property
    def parked(self) -> bool:
        return self.quiet and self.parked_at is not None

    def __str__(self) -> str:  # pragma: no cover
        return f"handoff:{str(self.session_id)[:8]}:{self.capture_status}/{self.restore_status}"


class HandoffArchive(models.Model):
    """The packed work itself (a tar.gz, `runner/canopy_runner/canopy_runner/handoff.py`),
    apart from its `SessionHandoff` so listing handoffs never loads megabytes.
    Uploaded in chunks; dropped by `handoff.drop_old_archives`."""

    handoff = models.OneToOneField(SessionHandoff, on_delete=models.CASCADE, primary_key=True,
                                   related_name="archive")
    data = models.BinaryField(default=bytes)
    created_at = models.DateTimeField(auto_now_add=True)


class JoinRequest(models.Model):
    """Someone who can see a PRIVATE (sensitive) conversation exists, but is not in
    it, asking its owner to add them (`join_requests.py`).

    It carries nothing of the conversation: who asked, which conversation, and how
    it was decided. Approval is the existing add-participant flow, made in the
    owner's browser (it wraps the conversation's key to the requester's vault key,
    which canopy-web cannot do); the participant row it writes is what approves
    the request (`join_requests.settle_on_add`)."""

    PENDING, APPROVED, DECLINED, CANCELLED = "pending", "approved", "declined", "cancelled"
    STATUS_CHOICES = [(s, s) for s in (PENDING, APPROVED, DECLINED, CANCELLED)]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="join_requests")
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
                                     related_name="+")
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default=PENDING)
    decided_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True, related_name="+",
    )
    decided_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ["-created_at"]
        constraints = [
            models.UniqueConstraint(
                fields=["session", "requested_by"], condition=models.Q(status="pending"),
                name="one_pending_join_request_per_session_user",
            ),
        ]

    def __str__(self) -> str:  # pragma: no cover
        return f"join-request:{str(self.session_id)[:8]}:{self.requested_by_id}:{self.status}"


class SessionWorkspacePreference(models.Model):
    """Where a person's own emdash sessions are FILED when nothing else decides.

    A runner reports every open emdash task on its box; a task whose project
    names an agent follows that agent's workspace, and every other one lands in
    `runner.workspace` — which says where the box was paired, not whose
    work it is. A person in two tenants (a work org and a family workspace) had
    no say. This is their say: the workspace a NEW agent-less session reported
    by a runner they own is filed in (`filing.filing_workspace`).

    Read at filing time against CURRENT membership: a preference for a workspace
    the person has since left (or been demoted to viewer in) is ignored, and the
    session falls back to the runner's workspace. `SET_NULL` so deleting the
    workspace leaves an unset preference rather than a dangling one. Only the
    person sets it (`PATCH /api/me/session-workspace/`).
    """

    user = models.OneToOneField(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name="session_workspace_preference",
    )
    workspace = models.ForeignKey(
        "workspaces.Workspace", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="+",
    )
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "session_workspace_preferences"

    def __str__(self) -> str:  # pragma: no cover
        return f"session-workspace-pref:{self.user_id}->{self.workspace_id}"


class AppViewSubscription(models.Model):
    """A rendered MCP Apps View asked to hear when a host resource changes
    (`resources/subscribe`).

    canopy holds it, not the host: canopy's gateway opens one short MCP session per
    request, so no host-side subscription would outlive the call that made it. The
    host tells canopy a URI changed with a request signed by its own key
    (`POST /api/sites/resources-updated`, `canopy_sdk.resources`); canopy sends the
    URI — never data — to every View subscribed to it on that site
    (`mcp_apps_views.resources_updated`), and the View re-reads as its viewer.

    Per View (session + tool call), not per person: the frame goes to the
    conversation's socket and each viewer's View re-reads under its own grant.
    Lapses after `SUBSCRIPTION_TTL` unless the View subscribes again.
    """

    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="app_subscriptions")
    #: The host site whose resource it is: only that site's notification reaches it.
    app = models.ForeignKey("tokens.AppCredential", on_delete=models.CASCADE, related_name="+")
    tool_call_id = models.CharField(max_length=255)
    uri = models.CharField(max_length=2048)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(db_index=True)

    class Meta:
        db_table = "app_view_subscriptions"
        constraints = [models.UniqueConstraint(fields=["session", "tool_call_id", "uri"],
                                               name="app_view_subscription_unique")]
        indexes = [models.Index(fields=["app", "uri"], name="app_view_sub_app_uri")]

    def __str__(self) -> str:  # pragma: no cover
        return f"app-view-sub:{self.session_id}:{self.tool_call_id}:{self.uri[:60]}"


class SessionOwnershipEvent(models.Model):
    """One entry of a child session's ownership log (apps/canopy_sessions/ownership.py):
    its birth mode, every take-over, hand-off and hand-back, a close, what the
    orphan reaper decided — and an agent's create refused for its ownership
    (`session` null). Who, from what, to what, why, when. Never content."""

    CREATED, TAKE_OVER, HAND_OFF, HAND_BACK = "created", "take_over", "hand_off", "hand_back"
    CLOSED, REAPED, NEEDS_JUDGMENT, REFUSED = "closed", "reaped", "needs_judgment", "refused"
    SETTLED, NUDGED, INVESTIGATED = "settled", "nudged", "investigated"

    session = models.ForeignKey(Session, on_delete=models.CASCADE, null=True, blank=True,
                                related_name="ownership_events")
    workspace = models.ForeignKey("workspaces.Workspace", on_delete=models.CASCADE, related_name="+")
    kind = models.CharField(max_length=16)
    #: The agent whose child it is (`Session.owner_agent`, or the refused creator's).
    agent_slug = models.CharField(max_length=100, blank=True, default="")
    from_ownership = models.CharField(max_length=8, blank=True, default="")
    to_ownership = models.CharField(max_length=8, blank=True, default="")
    handoff_to = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
                                   blank=True, related_name="+")
    reason = models.CharField(max_length=300, blank=True, default="")
    #: Who did it: a person or an agent's login; null for canopy itself (the reaper).
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
                              blank=True, related_name="+")
    #: A refusal's code (`ownership.OWNERSHIP_REQUIRED` / `ownership.SPAWN_CAP`).
    code = models.CharField(max_length=32, blank=True, default="")
    #: Canopy's own sweep that did it on its clock (`reaper`, `settle`, `nudge`), when no
    #: person or agent did: served as `system:<name>` (`ownership.log_of`).
    system = models.CharField(max_length=16, blank=True, default="", db_default="")
    at = models.DateTimeField(auto_now_add=True, db_index=True)

    class Meta:
        ordering = ["at", "pk"]
        indexes = [models.Index(fields=["workspace", "kind", "at"], name="ownership_event_ws_kind_at")]

    def __str__(self) -> str:  # pragma: no cover
        return f"ownership:{self.kind}:{self.session_id}"


class SessionSweepSwitch(models.Model):
    """The runtime kill switch of one session sweep (`housekeeping.REAPER`, `.SETTLE`):
    off, its clock does nothing and a manual run that would act is refused; a dry run still
    answers. One row per sweep, made on first read, on unless someone turned it off. Who
    changed it, when and why is on the row (and in the settings audit)."""

    name = models.CharField(max_length=16, primary_key=True)
    enabled = models.BooleanField(default=True)
    reason = models.CharField(max_length=300, blank=True, default="")
    changed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True,
                                   blank=True, related_name="+")
    changed_at = models.DateTimeField(null=True, blank=True)

    def __str__(self) -> str:  # pragma: no cover
        return f"sweep:{self.name}:{'on' if self.enabled else 'off'}"


class PullRequestWatch(models.Model):
    """A conversation waiting for a pull request, or its deploy (`pr_watches.py`). canopy starts its next turn once,
    when the wait ends: `ended_at` and `outcome` say when and how, `woke` which turn, and `not_woken` why there was
    none. `outcome` without `ended_at`: it is over, and its conversation is told once it is free. Set only by the agent's
    own running turn."""

    MERGED, DEPLOYED = "merged", "deployed"
    #: A workflow run, whose id is `number` (`pr_watches.register_run`).
    RUN = "run"
    #: No pull request (`repo` "", `number` 0): it waits until `expires_at` (`pr_watches.wait_for_a_time`).
    TIME = "time"

    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="pull_request_watches")
    #: The turn that set it, and whose authority the woken turn has: never more than a schedule set in that turn.
    turn = models.ForeignKey("harness.Turn", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    accountable = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True,
                                    related_name="+")
    repo = models.CharField(max_length=200)  # owner/name, lower case
    number = models.PositiveBigIntegerField()  # a run's id is longer than an integer holds
    #: The branch it merges into, "" when GitHub could not be read; its deploys run on it.
    base = models.CharField(max_length=255, blank=True, default="")
    until = models.CharField(max_length=8, default=MERGED)
    #: The deploy workflow's file name, for `until=deployed`.
    workflow = models.CharField(max_length=100, blank=True, default="")
    #: When GitHub says it merged, once seen. A deploy that started later carries it.
    merged_at = models.DateTimeField(null=True, blank=True)
    in_queue = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    ended_at = models.DateTimeField(null=True, blank=True)
    outcome = models.CharField(max_length=16, blank=True, default="")
    #: When it was over: before `ended_at`, for one that was kept.
    over_at = models.DateTimeField(null=True, blank=True)
    #: The failed check or the deploy it ended with.
    end_link = models.CharField(max_length=500, blank=True, default="", db_default="")
    woke = models.ForeignKey("harness.Turn", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    not_woken = models.CharField(max_length=300, blank=True, default="")

    class Meta:
        constraints = [models.UniqueConstraint(fields=["session", "repo", "number"], name="pr_watch_one_live",
                                               condition=models.Q(ended_at__isnull=True))]

    def __str__(self) -> str:  # pragma: no cover
        return f"pr-watch:{self.repo}#{self.number}:{self.outcome or 'live'}"

    @classmethod
    def live_in_session(cls):
        """Under a Session queryset: it is waiting for a pull request, a workflow run, or a time."""
        return models.Exists(cls.objects.filter(session=models.OuterRef("pk"), ended_at__isnull=True))


class OwnChatNote(models.Model):
    """A note one chat of an agent leaves in another chat of the same agent with the same person, once that person has
    read it and passed it on (`own_chat_notes.py`, the only writer and reader). Never a `Message` and never a `Turn`: nothing that asks what a
    person wrote, asked or approved reads this table, and it starts nothing."""

    #: The chat it was left in, and the one it came from.
    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="own_chat_notes")
    from_session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="own_chat_notes_left")
    from_turn = models.ForeignKey("harness.Turn", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    #: The one person both chats answered to when it was left. Asked again when it is shown.
    person = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    #: Scrubbed of secrets before it is stored, never changed after, and emptied when the note is closed.
    text = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    #: The approval request it was put to the person in (`approvals.ApprovalRequest`, an app above this one).
    approval_id = models.PositiveBigIntegerField(null=True, blank=True)
    #: The person's yes to exactly this text. Without both, and with `closed_at`, it is never delivered.
    approved_at = models.DateTimeField(null=True, blank=True)
    approved_sha256 = models.CharField(max_length=64, blank=True, default="")
    #: Declined, withdrawn, expired, or refused at the yes.
    closed_at = models.DateTimeField(null=True, blank=True)
    #: When the recipient's agent was first given it, and in which turn.
    shown_at = models.DateTimeField(null=True, blank=True)
    shown_turn = models.ForeignKey("harness.Turn", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")

    class Meta:
        ordering = ["created_at", "pk"]
        indexes = [models.Index(fields=["session", "created_at"], name="own_chat_note_to_idx"),
                   models.Index(fields=["from_session", "created_at"], name="own_chat_note_from_idx")]

    def __str__(self) -> str:  # pragma: no cover
        return f"own-chat-note:{self.from_session_id}->{self.session_id}"


class ScheduleResult(models.Model):
    """The one result a run of a schedule posted to the chat the schedule was set up in (`schedule_results.py`, the only
    writer). Automatic, and never a `Message` or a `Turn`, as `OwnChatNote`: nothing that asks what a person wrote, asked
    or approved reads this table, and it starts nothing."""

    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="schedule_results")
    #: The run, one result each, and the session it ran in. Its words go when either row does.
    turn = models.OneToOneField("harness.Turn", on_delete=models.CASCADE, related_name="+")
    run_session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="+")
    #: Whose schedule and chat it is: the only person it is listed for.
    person = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    #: As it was when posted: the schedule may be renamed or deleted since.
    schedule_name = models.CharField(max_length=200)
    #: Scrubbed of secrets before it is stored, never changed after.
    text = models.TextField()
    created_at = models.DateTimeField(auto_now_add=True)
    #: When its person was first shown it in their own browser.
    seen_at = models.DateTimeField(null=True, blank=True)
    #: When the chat's agent was first given it, and in which turn.
    shown_at = models.DateTimeField(null=True, blank=True)
    shown_turn = models.ForeignKey("harness.Turn", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")

    class Meta:
        ordering = ["created_at", "pk"]
        indexes = [models.Index(fields=["session", "created_at"], name="schedule_result_chat_idx")]

    def __str__(self) -> str:  # pragma: no cover
        return f"schedule-result:{self.turn_id}->{self.session_id}"


class HeldReport(models.Model):
    """An interim update of a child session with nothing new for its parent's person (`held_reports.py`, the only writer
    and reader). Never a `Message` or a `Turn`: it starts nothing in the parent, whose agent is given it with its next
    turn."""

    #: The child that sent it, and the conversation it is for.
    session = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="held_reports_sent")
    parent = models.ForeignKey(Session, on_delete=models.CASCADE, related_name="held_reports")
    #: Whom it is for, as a report's turn would run for them, and the rest of that turn's initiator (kind, via,
    #: assurance, written_by): the parent agent's access rule is asked of both again when it is given.
    person = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="+")
    sent_as = models.JSONField(default=dict)
    #: Emptied when either conversation is made private.
    text = models.TextField(blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    #: When the parent's agent was first given it, and in which turn (none: in the answer to closing the child).
    shown_at = models.DateTimeField(null=True, blank=True)
    shown_turn = models.ForeignKey("harness.Turn", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")

    class Meta:
        ordering = ["created_at", "pk"]
        indexes = [models.Index(fields=["parent", "created_at"], name="held_report_parent_idx"),
                   models.Index(fields=["session", "created_at"], name="held_report_child_idx")]

    def __str__(self) -> str:  # pragma: no cover
        return f"held-report:{self.session_id}->{self.parent_id}"

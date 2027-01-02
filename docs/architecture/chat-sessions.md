# Chat sessions: recording, status, drafts, presence, push

How a canopy chat session (`apps/canopy_sessions`) is recorded, how "where does my
ask stand" reaches every channel, how several people share one conversation, who is
pushed about it, and how a session's liveness is known.
Blocked-agent dialogs (menus, taps, answers) are in
[`blocked-agent-menus.md`](blocked-agent-menus.md); who may read or act in a session
is `apps/canopy_sessions/access.py` (see `docs/architecture/tenancy.md`). The routes
are in [`api-chat-and-sessions.md`](api-chat-and-sessions.md).
Each service module states its job in its docstring: `services` (lifecycle: create,
host metadata, reset), `transcript_read`, `transcript_ingest`, `placement`
(placement, transfer, fork), `send`, `control` (dialogs, stop, close).

## Turn status: derived once, rendered by every channel

- The states, and why "queued" is five of them, are in the docstring of
  `apps/harness/turn_status.py` (`derive` / `resolve`). A channel may collapse states,
  only from the full set. Do not persist it: it is a function of rows that change on
  their own clock (`Turn.status`, runner heartbeats) and would go stale exactly when a
  runner dies.
- Renderers: `apps/slack/status.py`; `apps/canopy_sessions/status_feed.py` pushes
  `session.turn_status` onto the session socket, drawn by
  `frontend/packages/canopy-ui/src/chat/turnStatus.ts`. The embedded widget mounts the
  same `ChatPanel`.
- **"Is the last turn live" is answered once in the browser**:
  `frontend/packages/canopy-ui/src/chat/turnView.ts::useTurnView`, read by the chat
  header and `ChatPanel`. Only the NEWEST assistant row can be in flight, and not once
  the status is settled with `finished_at` at or after that row began
  (`turnView.ts::inFlightRow`), so a lost `chat.stream_complete` never holds "working" up.
- **The placement banner and the composer lock read the turn status**
  (`frontend/src/pages/chat/useRunnerPlacement.ts::heldByAbsentRunner`); the fleet list
  is read only for the "Continue on…" choices.
- **Claude Code's own error notice is not a reply.** An `isApiErrorMessage` record
  becomes an assistant row with `content.api_error`
  (`packages/canopy_transcript/canopy_transcript/rows.py::rows_for_record`), drawn as a
  "Didn't run" row (`MessageItem.tsx::apiErrorOf`), not as the agent talking.
- **A quiet `working` turn states a fact, never a verdict** ("took this 6m ago and
  nothing has come back"; never "stuck"), and never speaks over a pending dialog. The
  threshold is the same number on both sides: `turn_status.py::QUIET_AFTER_SECONDS` and
  `turnStatus.ts::QUIET_AFTER_MS`; Slack edits its line only when something changes.
- **Whether a follow-up rides the running turn** is `turn_status.midturn_of`, the
  holder-side half of `routing.may_ride`; the composer words it
  (`turnStatus.ts::composerPlaceholder`). A send that waits instead says so in its answer
  (`SendOut.queued_behind` and `note`, from `routing_orders.blocking_turn`), so an agent
  steering another session knows its message is not read until that turn ends. Both
  runners deliver a rider: the laptop types it into the live session, the cloud runner
  sends it through the ACP adapter's steering request (`cloud_runner.deliver_rider`;
  `midturn` only on an ACP box whose adapter advertises steering). One it cannot
  deliver is finished `failed` with no session, which queues it again behind the turn.
  A dispatched turn runs in its `canopy_session`, and takes a rider there only on a cloud box
  (`routing_orders.ridden_conversation`); on a laptop the message waits for it. It is
  acted on with that turn's authority, so it rides only when its sender gains nothing by that
  (`harness/rider_standing.py`); any other waits. It never runs as a second process there.
  An agent that needs its message read before that turn ends marks it (`SendIn.before_turn_ends`): it then also joins a
  turn canopy started (a schedule's), when the sender runs the agent and both answer to the same person, or to nobody
  (`rider_standing._same_work`; canopy's own record of whose, `turn_asker.ON_ACCOUNT_OF`). Marked, it is queued again
  when the turn that was given it died (`riders.to_say_again`); a person's mark does nothing. A box that is leaving
  (`RunnerLeave`) takes it too, and no other message: after the move the turn it was for is over.
  A rider still CLAIMED when its turn ends or its box is lost was never put in, so it is
  queued again (`harness/riders.py`; a move's cut-off too), unless a person stopped the turn
  after sending it. A report that it was put in after all still counts while it is queued:
  the start names its claim (`riders.delivered_late`).
  A cloud box at its own limit (turns, memory, disk) still takes one: it asks
  `claim-riders`, which offers nothing else, since a rider starts no process.
  The cloud runner opens a rider with a line naming its sender; `authorship.as_sent` takes
  it off wherever a row is matched to its send, so the row replaces the waiting send.
- **Context meter.** The window size is inferred, not reported: the transcript's model
  id never carries `[1m]`, so the bound runner's model setting
  (`SessionOut.runner_model`) decides, with a reading past 200k proving 1M
  (`packages/canopy_transcript/canopy_transcript/rows.py::record_window`,
  `frontend/packages/canopy-ui/src/chat/contextUsage.ts`). A compaction summary row
  voids the older reading.
- **What a session is doing: `apps/canopy_sessions/session_state.py`** (its docstring
  has the rule). One resolver for every list, the feed, stop-everything and the socket
  snapshot; `status_feed` says `idle` when a turn settles and the resolver agrees, so a
  missed live `session.activity` frame never leaves a client drawing "working". Never
  compute "running" from the binding alone. The same module gives the KIND of running a
  list row shows without opening the session (`queued_turns`, `subagents_running`; the
  subagent count only while the session runs, since a box stops reporting an ended
  session); every list draws them with one cell, `components/sessions/SessionActivity.tsx`,
  in `sessionDisplay`'s words.
- **A one-shot turn that ends with background work drops it.** A cloud turn's session
  closes with the turn, so a task Claude Code moved to the background itself (a Bash call
  past its timeout, an async Agent) can never wake it: the session goes idle under "I'll pick
  it up when it finishes". The canopy plugin's `background_wait_guard.py` keeps such a turn
  from stopping until the work is done, so it stays running (and shows so) meanwhile. A cloud
  runner also starts every turn with `CLAUDE_CODE_DISABLE_BACKGROUND_TASKS=1`
  (`runner/ec2/cloud_runner.py::ONE_SHOT_TURN_ENV`), so Claude Code neither backgrounds a
  long command on its own nor suggests it.
- **Every channel reacts to the same three events:** enqueue
  (`harness.signals.turn_status_changed`; enqueue appends no `status` event and is the
  moment someone is watching), a `status` event row, and the throttled sweep on
  `harness.signals.sessions_reported`.
- **Rules for a new channel:**
  - the frame carries the WHOLE status, never a delta (a just-connected client has no
    correct prior);
  - it rides the connect SNAPSHOT as well as live frames;
  - it needs an explicit passthrough in `apps/canopy_sessions/agui.py`: an
    unrecognised frame is dropped silently there, and both the chat page and the
    widget use `ag-ui`.
- A channel that needs something from the originating REQUEST at post time writes it
  onto the turn (`send.send_message(origin_ref=...)`): a signal hands a receiver only
  the turn. Example: `apps/slack/status.py::adoption`.

## The rest of chat sessions, by subject

- [chat-sessions-recording-and-transfer.md](chat-sessions-recording-and-transfer.md) — How a session is recorded and kept (including coaching uploads and a person deleting their own session), forking from a message, a transfer that carries the work, and secrets shared with a chat.

## Several people in one chat: drafts and authorship

- **One draft per (session, author)** (`Draft`). A person's own `draft.updated` /
  `draft.committed` reach only their own tabs; everyone else gets `draft.typing`.
- **Draft visibility** is each person's choice for their OWN draft (`Draft.visibility`).
  `serializers.py::peer_draft_dto` is the only place the rule lives; for
  `typing`/`hidden` the words never leave the server. The mode rides its own idempotent,
  unversioned frame (`draft.set_visibility` → `drafts.py::set_visibility`), never a
  field on the version-guarded `draft.update` keystroke frame, where a stale echo can
  silently downgrade it.
- **Every send path sends through `send_paths.py::send_from`** (REST, socket, app
  views, contact API, Slack): it stamps the site's runner requirements, caps the client
  nonce, turns a refusal into a 422 on an HTTP route, refuses a whole-agent turn in a caller's
  conversation on canopy's own chat paths (409) and runs the dev stub inline; what
  differs per path is a row of `send_paths.SEND_PATHS`. Who may send, the initiator and
  route-only follow-ups stay at the route (`tests/test_one_chat_send_path.py`).
  `runner_requirements` has no default: every send path a site's token can reach passes
  the token's requirements (`sensitive_data`) so the turn routes under the site's
  floor; a send path no site reaches (Slack) passes `()` explicitly.
- **A send only enqueues.** `send.queued_messages` (derived, never stored) shows every
  watcher the sends not yet in the transcript; REST and contact sends carry a
  `client_id` so the sender's optimistic row dedupes against the queued entry. A DONE
  send stays listed for `send.DONE_LANDING_GRACE` while no person's line has been stored
  since it was sent, so a reconnect always finds it in the queued list or in
  `send.ended_sends`.
- **A send that finds canopy away is kept and goes by itself.** With no receipt the page resends over HTTP under the same
  `client_id`, whose key makes a repeat the same turn. When nothing answers (a deploy, a dropped line) the row says so, and
  it is tried again on every reconnect and on a timer, in order, for `HOLD_SEND_MS`; a try with no answer in
  `ANSWER_TIMEOUT_MS` counts as nothing answered. canopy's own refusal ends it, and so does the person's Remove
  (`canopy-ui` `useSendReceipts.ts`).
- **The echo of your line is matched by its `client_id`.** The stored row keeps the
  send's nonce and the live `chat.user_message` carries it; the sender's page matches
  exactly, falling back to words only for a line with no nonce and only against a line
  still waiting for its echo (`sessionReducer`).
- **The open page checks itself against the server** (`ChatPage`'s `useTailCheck`,
  `canopy-ui/chat/tailDivergence`): on a difference it applies the server's rows and
  records a `chat.diverged` event (ids only).
- **A send that never lands is still shown:** `send.ended_sends` (wire key
  `cancelled`) lists every send whose turn ended without its row reaching the
  transcript, with its final `state`; a client draws anything but `cancelled` as not
  delivered.
- **Stop cancels every live turn; Cancel withdraws one send.** Stop is
  `control.stop_session`: the session's turns first (`cancel_session_turns`), else
  `interrupt_session`, which records `RunnerBinding.pending_interrupt` for the runner
  to drain on its poll tick (offered for `control.INTERRUPT_TTL`). Escape fires no
  `Stop` hook, so emdash's `agent_status` stays `working` over a stopped agent; the
  laptop runner reports `interrupted` while the transcript ends in the marker
  (`canopy_transcript.questions.turn_ended_in_interrupt`,
  `runner/canopy_runner/canopy_runner/sessions.py::annotate_engine_staleness`).
  `chat.unqueue {turn_id}` is `send.unqueue_send`: your OWN send, only while still
  `QUEUED` (a claimed one may already be in the agent's input), else refused with
  `session.error` `unqueue_refused`. Only transcript-sourced sessions have queued
  lines: a ledger send writes its Message at once.
- Pending attachments are scoped to their uploader (`uploaded_by`): one person's send
  must not carry another's staged files.
- **A runner fetches attachments through the turn it holds, never through the chat's
  read route** (`apps/harness/api_runners_credentials.py::turn_attachment_content`).
  The runner speaks as its owner, who often cannot read a teammate's chat; the claim is
  what entitles the box to the chat's sent files. A file that failed to download is
  named in the prompt, so the agent never answers as if it had seen it.
- **A read-mode chat's agent opens only the files the claim names** (`chat_files`, decided by
  `apps/canopy_sessions/chat_files.py`): sent in that chat by the member the turn is for, signed in and
  typing in canopy's own chat, on a runner whose guard is new enough (`GUARD_VERSION`); never a contact's,
  Slack's, email's or a host site's. The cloud runner
  puts them in a folder of that turn outside the checkout, names it in the guard profile's
  `attachment_dirs`, and deletes it when the turn ends, adopted or not (`canopy_runner.chat_files.hand_over`,
  `cloud_runner._confined_files`). Any other file is named to the agent as withheld, and so is every file of a
  confined turn on a laptop (`execute.prompt_with_files`).
- **A pasted file is typed into the message where it was pasted, as `[Image #N]`**
  (`[File #N]` for a non-image; `SendBox`), N being its place among the staged files,
  which is the server's order (`Attachment` by `created_at`), so the host uploads one
  file at a time. Each runner saves file N as `<turn>/N-<name>` and its trailing note
  leads each path with the placeholder (`execute.attachment_lines`, mirrored in
  `cloud_runner._attachment_lines`).
- **A file the words name and the send does not carry is said, never silent.** The composer keeps a
  chat's files and uploads while the page is open (`useAttachments`), holds a message naming a file
  whose upload failed, and says when one named is not attached. The runner tells the agent, in the
  same message, which named files did not come (`_files_not_sent`, mirrored in
  `execute.files_not_sent`, taken off again by `authorship._NO_FILE_NOTE`), and a REST send's
  `note` tells its sender (`api_lifecycle._missing_files`).
- **Authorship is matched server-side, never carried on the wire.** The prompt reaches
  the agent exactly as typed (the agent learns who is asking from the caller envelope).
  `transcript_ingest.persist_transcript_rows` links a transcript row to the earliest of
  this session's claimed, unlinked chat-send turns (`authorship.is_chat_send`, created
  in the last 7 days) whose `prompt` is byte-for-byte the row's text, in send order;
  `Message.author` / `source_turn_id` come from that turn's initiator. No match →
  `author=None` (correct for a line typed straight into emdash).
- `authorship.parse` also reads the `[canopy from="…" user=N turn=<hex>]` marker that
  stored rows carry; never emit it.
- A ledger-sourced session fans `chat.user_message` out on commit
  (`send._publish_user_message`); transcript-sourced sessions get it from the streamed rows.

## Which box takes a chat's first turn

- **A bound chat** claims only on its binding's runner (stickiness, below).
- **An unbound chat with an agent** follows the agent's runner list and rules
  (`runner-routing.md` → "An agent's runner list").
- **An unbound project chat** (no agent, only `Session.project`) runs on a box that
  offers the repo in that workspace and that the workspace's runner order shares, or,
  with no order, one the person who sent it administers. A teammate's project chat in a
  workspace with no order does not land on your box; it waits (`runner-routing.md` →
  "Project chats"). A chat with neither an agent nor a repo follows the same
  order-or-your-box rule.
- **Picking a box** is one rule, `placement.may_place`, asked by every entry point that
  chooses: the "Run on" picker, a send's `placement`, the banner's `/place`, a move of
  queued turns and the cloud-box offer. For a chat with an agent it is
  `apps/agents/access.py::may_pin_runner`; for a project chat, administering the box. Nobody
  anonymous chooses a box. Slack's move-to-cloud additionally requires the clicker to
  administer the cloud box, even when they are an agent admin: a Slack identity is a
  weaker principal than a browser session (`apps/slack/services.py::_move_to_cloud`).
- **A directed-only box** (`Runner.directed`) is still offered: a chat started on it
  binds to it, and it takes nothing else.

## Session liveness is polled

- `RunnerBinding.runner` is **identity** (which box the session lives on; a report never
  nulls it). `RunnerBinding.live_seen_at` is **liveness**, read against
  `staleness.SESSION_LIVE_WINDOW`. `reported_at` is stamped only by the report loop
  (`harness/session_sync.py::replace_reported_sessions`), so "a runner is reporting an
  emdash task for this" is observable.
- The laptop runner re-reports its whole open-task set and skips the report entirely if
  it cannot read emdash, so absence is an observation and a returning runner revives
  its own sessions. Do not depend on a close signal: emdash hard-deletes closed tasks.
  The cloud runner does not report, so "unseen" must not be read as "retired" for cloud
  sessions.
- **Liveness is not routing:** a stale binding still pins its session to its holder
  (continuing elsewhere means a fresh session without context); moving it is the
  user's call via the placement banner.
- Code: `apps/canopy_sessions/staleness.py`.

## A session's lifecycle is in the event log

"What happened to session X?" is answerable from the workspace's event log alone
(`GET /api/events/?kind=session.`, admin+): every transition that starts or stops a
session, or changes who can see it or where it is listed, is ONE `Event` row (`source`
`canopy_sessions.lifecycle`, blank `key` so nothing coalesces). The kinds, who writes
each, the payload and the redaction of a sensitive conversation are in the docstring and
constants of `apps/canopy_sessions/lifecycle.py`; tests: `tests/test_session_lifecycle_events.py`.
Payloads carry ids only, never a title, prompt, message or page.

**The rule for new code:** a `save()` of `status`, `workspace` or `metadata` is observed
for free; a queryset `update()` of those columns is not, so it calls
`lifecycle.record_many` beside it. A site that knows more than the row (who asked, the
turn, that an archive is a close) wraps the write in `lifecycle.acting(...)`.

**Why a session leaves `/ide`.** The IDE lists `GET /api/me/sessions/?state=active`
(`staleness.active`). It drops out on an event (archived, moved outside your
organisations, you lost your read) or, with no event because it is derived on every
read and never written, when no runner has reported it within `SESSION_LIVE_WINDOW`
(`staleness.unseen_q`); a later report brings it straight back.

**Who stopped it.** Every stop (`control.stop_session`) writes `session.stop_requested`
with who asked and the route it took. On a turn it is also the `cancel_requested` ledger
row; an interrupt, which no turn owns, leaves nothing there, so the event is its only
record. Stopping the work session of a mail stops the mail's turn, which names the
thread's anchor and not the session it works in.

## A run that stops partway

A run can end with nobody asking it to: its runner restarts under it, or its process dies.
The turn stays `failed`, and what happens next is decided in one place
(`apps/canopy_sessions/faults.py`), read by every list through `feed.move_of`:

1. **Canopy picks it up once.** A person's chat gets one new turn that carries on
   (`carry_on.after_cut_off`): same asker, same access, and told to check what its last step
   did before repeating anything. A run cut off by the Claude usage limit part way counts too: it
   goes on once its machine is back from the limit, or at once on another its owner runs
   (`cap_pause.py`). Until it is queued the session reads "picking up where it
   stopped". Mail, Slack, managed children, private conversations, lost turns and anything a
   person stopped are not resumed.
2. **Otherwise it is the person's move**, "stopped partway: send a message to continue". The
   failure is still investigated, but an investigation finds the cause and never finishes
   the work, so it is not a reason to call the session working.
3. **An unattended run's failure** (a schedule's, an agent's) is nobody's move: `delayed`,
   with who holds its investigation.

A spinner or a green dot means `attention.running`: a turn in flight, a live engine or
managed children. A session that is queued, held up, about to be picked up or delayed is
`working` without it.

## A person is told when their message is stuck

The `stuck_message` alert source (`apps/harness/alerts/stuck_message.py`, on the alerts
tick, no agent and no model in the path) raises an alert for a message that waited 15+
minutes to start, or whose run ended with no answer and no stop on record. It says, in
plain words, what happened, who is on it (the investigation holding it), what the
sender needs to do, and links the session. The sender is told through the framework: the
alert is handed to them when the fix is theirs (their own computer, their unsent text),
else they are informed once (`Raise.inform`). A message a failure investigation holds is
that investigation's `turn_failure` alert, which informs its sender instead: one alert,
not two. Several of a person's messages waiting on one of their own computers are one
alert. It closes by itself when the message starts, a retry lands, a newer message
follows it, or an investigation takes it. An agent's own work, a refusal (admission has
its own notices) and anyone outside the workspace are left out.
In the lists, a session with a message no runner has taken reads as waiting to start,
never as idle (`sessionDisplay`).

## A person is told when a running turn goes silent

A turn has no time limit and its lease renews while the runner's process holds it, so a hung
agent reads `running` indefinitely. The `stalled_turn` alert source
(`apps/harness/alerts/stalled_turn.py`) tells the session's owner once when nothing has
happened on a turn for `QUIET_AFTER`. It only flags: the turn, its lease and its process are
left alone. A turn waiting on a person is not silent, and its hour starts again when that wait
ends: `session_sync._note_ask` writes `asked_person` and `ask_ended` on the turn's ledger, the only
record of the wait once the card is gone. Its docstring says what counts as progress, what is not a stall, and who is told.
`faults.sweep`'s own `stalled` is the other case: an engine that says it is running with no
turn in flight.

## Subagents on an `Agent` row

- A subagent writes only to `<transcript-stem>/subagents/agent-<id>.jsonl`, never to the
  session transcript, so the chat sees one `Agent` row, and a background agent's result
  returns the moment it is launched.
- `packages/canopy_transcript/canopy_transcript/subagents.py::summarize_subagents`
  reads the side files; both runners send the whole set when it changes
  (`POST /runners/{id}/session-subagents`). It is cached on `RunnerBinding.subagents`
  (words blanked for a sensitive session) and pushed as `session.subagents`.
  canopy-ui's `ToolCallPair` matches a summary to its row by `tool_use_id`
  (`subagents.ts`). A subagent's own transcript is not shipped.

## ACP is the wire shape; emdash stays the laptop executor

- The Agent Client Protocol (what emdash runs) is the shape canopy's session updates
  follow. The **cloud** runner can execute over it (`runner/canopy_acp`,
  `RUNNER_EXECUTOR`, resolved in `runner/ec2/cloud_runner.py`). The **laptop** keeps
  CDP + emdash: a canopy-spawned ACP session would be invisible to emdash.
- `tool_call_update` is a **sparse patch**: merge by `toolCallId`, never render one as a row.
- `session/load` **replays the whole conversation** as updates; a resumed turn must
  suppress them or it re-appends history to the ledger.
- See `runner/canopy_acp/README.md`.

## Push: only about your Feed

- One rule, `apps/canopy_sessions/feed.py` (its docstring, `on_feed` and `held`), decides
  whether a session is on a person's supervisor Feed: its move is `yours` and it is theirs to
  act in. Auto or manual is how it started, never a hold: an unattended run that finished
  stays off because housekeeping settles it.
- **Every card on the Feed is one you can answer and close.** `not_yours` starts with
  `feed.may_act`, the session ACL's own `access.can_write` (what Close and Send ask), so a
  chat a colleague started on your runner, or a contact's conversation with an agent you
  run, is theirs, never on your Feed. Owning the box or administering the agent is not
  enough. A list reads it once per page (`access.writable_ids`, held to `can_write` by
  `tests/test_session_writable_ids.py`); never ask the role per row.
- `parked` needs evidence: a dialog (`waiting_on_you`) or a turn for the session queued
  or in flight, held up behind a paused/offline runner. It is told to the runner's owner
  only, as one notice per runner, never a card. An idle session there whose agent handed
  back is on the Feed like any other, but is not pushed (`held`).
- Why a session is open is `staleness.open_reason()`: one label from `OPEN_REASONS`, read
  off the same named checks `unseen_q` excludes on, first match wins; the per-reason
  counts sum to `open_sessions`. `unclassified` means the rule and the explanation
  disagree, which is a bug. Add a leg to `unseen_q` → add its reason.
- The box's owner and admins list the sessions open on it, facts only
  (`apps/harness/runner_sessions.py`), and close an idle one. The runner row's count and
  this list are the same `active()` set.
- On the cloud, `staleness.CLOUD_CHAT_IDLE` closes a person's auto-mode web chat (or a
  Slack-thread session, or the work session of mail a member sent,
  `staleness.person_mail_q`, or a session an agent started for a person,
  `staleness.for_a_person_q`: that person is waiting on its answer). Any other session an
  agent started ran on its own and closes once nothing is in flight, as does one from a
  mail trigger or an outside sender. Manual
  sessions and a dialog up hold one open.
- `GET /api/canopy-sessions/?reply=true` stamps every row with `feed_status`; the Feed
  only sorts and counts that verdict. The "is asking" / "is done" pushes go to the first
  candidate nothing holds the session back from (`apps/push/services.py::_question_audience` /
  `_finish_audience`), and an "is done" only when its move is theirs (`_worth_a_push`). Do not add a second rule in the browser or in push.
- Push hears about chat turns through the harness's signals (`apps/push/signals.py`);
  the harness's turn and report paths never import push
  (`tests/test_push_listens_to_harness.py`).
- Tasks waiting on you do not push (they are not on the Feed); their per-agent count is
  kept (`AgentWaitingSnapshot`) because the live Waiting on you badge reads it.
- Pinned by `tests/test_supervisor_feed.py`.

## Viewer presence (`ws/presence/`)

- One socket per browser tab; the roster lives in Redis with a 60s field TTL
  (`apps/realtime/presence_store.py`), so closing the tab is the retirement path.
- Membership and the user's opt-out (`apps/realtime/models.py::PresencePreference`) are
  re-checked on **every** `presence.enter` (`apps/realtime/presence_consumer.py`), never cached.
- UI is the shared `canopy-ui/presence` export, mounted identically by ace-web.
- **Opt-in per page; the bar is collision, not company.** Route → page-key rules are in
  `frontend/src/presence/routes.ts`; a route with no rule yields `pageKeyFor(...) ===
  null`, which opens no socket and renders no badge. Rules exist only for co-editing
  surfaces. Adding a rule is adding presence to that page: do not add one for a read surface.
- Every rule is tenant-scoped (`/w/:workspace/…`), keyed by that workspace, so only
  members join a roster. The server also accepts the `~global` sentinel
  (`apps/realtime/presence_keys.py::GLOBAL_SENTINEL`, shared with ace-web); no
  canopy-web page uses it.

## Slash commands in the composer

- The message is sent as typed; nothing on the server rewrites a leading slash. Esc
  closes the menu and never stops the reply.
- The list is `apps/canopy_sessions/slash_commands.py` (its docstring has the two
  sources). The runner's list is a table of its own, `RunnerSlashCommands`: it is large
  and must never ride on the `Runner` row, which every poll and every `select_related` loads.
- An internal skill is never offered, from either source. Internal is Claude Code's own
  marker, `user-invocable: false` in the skill's frontmatter: not a list of names, and
  not `disable-model-invocation`, which is the opposite. The catalog keeps it as a row
  (`AgentSkill.internal`, set by `apps/agents/skill_catalog.py`), so the catalog's count
  includes it. A report without the field means not internal.
- Commands a repo defines in its own `.claude/` are not read, because emdash does not
  record where a project lives. Built-ins (`/compact`, `/model`, …) are offered only
  where ACP announces them. How a typed command runs depends on the runtime: emdash
  types it into Claude Code's TUI; claude-desktop's mod runs it; claude-cli and cloud
  `acp` run it through the ACP adapter; cloud `cli` is `claude -p`, which has skills and
  commands but few built-ins.

## How the runner drives a chat

- `CHAT_STUB_EXECUTOR` (`config/settings/base.py`; false on labs): when off, a session
  turn waits for a runner with `capabilities.sessions: true`. The laptop runner drives
  the agent's emdash session and bridges the reply (`execute_chat_turn` +
  `chat_bridge.py`). A turn finishes when the transcript hands the floor back
  (`hands_back_to_human`: any terminal `stop_reason` other than `tool_use`); idle is only
  a backstop.
- A spawned `claude` must not inherit the parent session:
  `runner/ec2/cloud_runner.py::_child_safe_env` strips `INHERITED_SESSION_MARKERS`; an
  inherited child marker turns transcript saving off. The box's own login is never stripped.
- A watched session ships every conversational transcript row, `tool_use`/`tool_result`
  included (`packages/canopy_transcript/canopy_transcript/rows.py::conversational_messages`);
  a row's payload is its stored `Message.content`, so live and history render
  identically. Tool payloads are capped at the runner. The live chat bridge stays
  prose-only (tools there would render twice).
- Optional hook path: the laptop runner installs hooks in the user-level
  `~/.claude/settings.json` with a loopback listener; `forward_sessions` forwards them as
  view-only rows (`index=-1`); switches are in `runner/canopy_runner/canopy_runner/config.py`.
- Transcript ordinals are `record * BLOCK_STRIDE + block`
  (`canopy_transcript/rows.py::compose_index`; overflow spends the record's last slot on
  a marker row). `Session.ordinal_scheme` versions this
  (`transcript_ingest.ORDINAL_SCHEME`); a stale session is reset automatically on its next write.
- The runner reports sessions change-driven; on a report that changed something,
  `harness.signals.sessions_reported` rings the owner's supervisor group with a
  `supervisor.sessions` doorbell (`runner`, `changed_at`), not the list: /ide refetches its
  own list on it, throttled (`useIdeData.frameChange`).
- **A page turn's reply streams while it is written.** A stored assistant row arrives only
  when the reply is finished, so the cloud runner also posts the reply being written, whole
  so far, to `POST /api/harness/turns/{id}/live-text` (`cloud_runner._LiveText`, from ACP's
  `agent_message_chunk`s via `canopy_acp.turn.drive_turn`'s `on_text`). canopy-web fans it out
  as `chat.live_text` under a `live:<turn>:<n>` id and never stores it (a sensitive
  conversation's words are not streamed at all); on AG-UI it rides `CUSTOM`. The client
  (`sessionReducer.withoutFinishedLive`) drops a live reply once a stored reply after the last
  human line starts with its text, so a reply is never shown twice.

## The transcript row contract

- What any agent CLI's producer ships and the server stores is written once, in
  `packages/canopy_transcript/canopy_transcript/contract.py` (stdlib-only; ships with
  both runners). Its docstring lists the row shape, each role's `content` fields and the
  two wire envelopes.
- Two bars: `row_problems` is the server's (tolerant: missing content or ordinal passes;
  a mistyped field, unknown role or ordinal past `ORDINAL_MAX` fails);
  `producer_problems` is what a current producer must emit.
- The server checks every incoming row, one at a time:
  `transcript_ingest.conforming_rows` (inside `persist_transcript_rows`, so stream,
  backfill and turn-end ships alike) and `session_sync._conforming_events` (so a refused
  row is not fanned out either). A refused row is logged and dropped; the rest of its batch lands.
- Conformance: `packages/canopy_transcript/tests/test_contract.py` runs every producer
  through the contract (`DURABLE_PRODUCERS`); the ACP reducer's is
  `runner/canopy_acp/tests/test_contract_conformance.py`. A new CLI's mapper adds its
  entry there and must pass unchanged.
- Claude-isms the server still reads from `content`: `record` (Claude Code's
  `isMeta`/`promptSource`/… flags, which tell a typed prompt from injected text),
  `api_error`/`signed_out`, `usage.context_tokens`, tool names in `activity.py` and the
  sensitive-data allowlist, and `transcript_noise`'s harness-marker prefixes. A second
  CLI maps onto these or goes without them; there is no `thinking` role (a reasoning
  block consumes its ordinal and emits no row).

## A reply a check sent back

A Stop hook can send a finished reply back, and the agent then writes the whole of it again. The hook's own
record is harness output and is not stored, so ingest puts its place on the reply before it (`content.sent_back`,
`transcript_ingest._mark_sent_back`; live, `chat.sent_back`). The chat folds a marked reply behind one line once
two thirds of it stand word for word, in the same order and under the same heading and lead-in, in a later
finished reply of the same turn. It shows the rest under the line with what it stood under, or folds nothing when
that would read differently (never compare by likeness: it hides the one word that differs;
`frontend/packages/canopy-ui/src/chat/sentBack.ts`).
Nothing is removed. Replies stored before the mark existed have none. Slack, a turn's `result_note` and shared
sessions do not read it.

**Which check it was** is beside the mark: `content.sent_back_by`, the codes by the check's place,
`{"192": ["open-pr"], "256": ["reply-own-call"]}` (live, `by`). Never the check's words, which can quote the reply.
A canopy hook opens its words with `[canopy-check: open-pr]`, and only there, in that one shape, is it read
(`canopy_transcript/noise.py` `checks_that_sent_back`); a hook that gives none leaves the mark without a code. Only canopy's own codes (`KNOWN_CHECKS`) are kept, any other reads `other`, so no words of a reply can stand there: a new check is added to that list. A
sensitive conversation keeps the mark alone, as a code says something about words canopy-web cannot read. The
runner ships the record whole, so only canopy-web and the canopy plugin matter: either may be the older one.

## Live end-to-end check: `scripts/e2e_session_chat.py`

`tests/*_e2e.py` fake both ends; this script drives the real deployment, a real runner
and a real agent, and spends real tokens (`--help` has the steps, `--steps check_runner`
is the cheap connectivity check). `answer_from_the_web` asserts the agent ACTED on the
answer, not that a menu appeared or a tap returned `ok:true`.

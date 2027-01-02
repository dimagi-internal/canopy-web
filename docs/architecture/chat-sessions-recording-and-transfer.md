# Chat sessions: recording, forking and transfer

How a session is recorded and kept (including coaching uploads and a person deleting their own session), forking from a message, a transfer that carries the work, and secrets shared with a chat. Part of the [chat sessions](chat-sessions.md) topic; the index there lists every part.

## Recording: one path, keyed on whether a transcript exists

- A conversation runs on one agent CLI for life (`Session.cli`, set by its first claim;
  `runner-routing.md` § Which CLI runs a turn): its transcript lives in that CLI's own store.
- `services.transcript_sourced(session)` is the one question: is a real runner driving
  this, so does a transcript exist? Yes for a session a runner reported, and for any other whose
  `transcript_sourced` mark was set when it was made or reset; never inferred later.
- **Transcript-sourced**: the runner's `.jsonl` is the durable source, ordinal-keyed in
  `Message.turn_index`. A send authors **no** second copy of the user's line: it
  becomes durable as the transcript record the agent read; until then it lives in
  `Turn.prompt` and the client's optimistic echo. Streamed rows persist through
  `transcript_ingest.record_transcript` (`persist_transcript_rows` is its count-only form).
- **One identity per row, from runner to screen.** `record_transcript` decides the
  transcript identity (`fork_if_name_reused`, `ensure_transcript_identity`) and shifts
  every ordinal into its epoch (`RunnerBinding.index_offset`, or a confined turn's own
  `session_sync._turn_end_epoch`) in one place, under the binding lock; no caller shifts
  an ordinal. `session_sync._ingest` builds each live `chat.turn_event` from the stored
  rows, carrying `turn_index` and `message_id`, which `stream_map` and the consumer use
  in place of the raw `seq`, so a live row and the same row from a reload are one row on
  the client. `seq` alone remains only on events with no row.
- **A transcript a session comes back to is not stored again.** `RunnerBinding.transcript_epochs`
  keeps where each file's ordinals are held; a return adds only what the file gained. A session
  that already holds a file twice keeps its rows, and a learning run skips the second copy
  (`transcript_read.repeated_rows`).
- **What a person typed is decided once**, as a row is stored: `Message.typed`
  (`transcript_read.mark_typed`). The tail, a conversation's opening and its autotitle
  read the column. A line nobody typed (`authorship.is_automatic`) is never typed,
  whoever it is accountable to: canopy's own has no author, and an agent's report is signed by that
  agent, with no person's id (`authorship.author_of`). "Newest" is by `turn_index` everywhere.
- **REST and the socket give a row one shape** (`message_dto`), and all three readers
  (`GET /{id}`, `GET /{id}/messages`, the snapshot) run `transcript_read.readable_window`.
- **Ledger-sourced** (no transcript: the dev stub): rows are projected from the turn's
  event ledger with a dense counter. Do not mix the two in one session: the dense
  counter collides with transcript ordinals in `turn_index`; a reset converts.
- New `Message` writers go through `persist_transcript_rows` / `transcript_ingest._next_index`
  (`Session.retention_floor_index` is enforced there).
- **Recoverability is not listing.** A backfill resolves the transcript by worktree
  PATH under `~/.claude/projects` and never asks emdash; Claude Code never deletes
  those files, so a task emdash deleted still ships its full history. Dropping off the
  session report ends a session's listing, not its recoverability, so reset
  (`api-chat-and-sessions.md`) is safe for that reason.

### Coaching: the person's own runner uploads their sessions in full

The rule and its limits are in `apps/canopy_sessions/coaching.py` (docstring and
`full_upload_session_ids`). Invariants: the person's machine chooses to send (canopy
never reaches down to pull a session) and the coach reads only stored rows; never an
agent's or a contact's session, never a sensitive one, nothing from a sensitive-data
box, never another person's box, never one whose words were deleted; only repos the
owner opted in to (`apps/harness/api_session_sync.py::_is_canopys`, and the runner again
off its heartbeat). The set has no workspace filter, so a session filed where the coach
is not a member is uploaded and still unreadable to it. Uploaded rows stay until a
retention rule or the person removes them (below); `reset` re-ships them and `archive` keeps them.

What a person is told when they tick the box is `CoachConsentDetails`
(`frontend/src/components/settings/SessionReviewersPanel.tsx`), whose comment names the
code each paragraph rests on: change them together.

### A person deleting their own session: the tombstone

`DELETE /api/canopy-sessions/{id}/content`; who may, and what stays, is
`tenancy-session-access-and-retention.md` § Deleting your own session's content and the
docstring of `apps/canopy_sessions/content_deletion.py` (`blocker`, `delete_content`).
The rows are a cache of a file on the runner's disk and canopy cannot delete that file,
so a delete with no tombstone would undo itself on the next ship.
`Session.content_deleted_at` is the tombstone, and **every writer of a session's words
must honour it**:

- Everything a runner ships funnels through `transcript_ingest.refuses_ship`
  (`record_transcript` rechecks it under the binding and session locks a delete takes,
  so a racing ship stops there; `session_sync._ingest` also drops the live fan-out). A
  drop answers success, so the runner moves on rather than retrying.
- Nothing asks for the words again: `list_streams`, `list_backfills`,
  `coaching.full_upload_session_ids` leave it out, `request_backfill` answers
  `unavailable`, and `services.RESET_CONTENT_DELETED` makes `reset` refuse before
  `prune_ghosts` could drop the row holding the tombstone.
- The report keeps the box's liveness and writes none of its words. A late turn event or
  transcript flush is dropped.
- It takes nothing new: `access.is_content_deleted` makes `can_write`, `may_pull`,
  `can_share` and `may_move` false, so REST writes answer 409; `send.py` and
  `enqueue_turn` refuse.
- `DeletedTranscript` holds the deleted Claude transcript ids. The same file shipped into
  a NEW session row (a box paired again) is dropped too, and if it is all that row holds,
  the row gets the same tombstone at once (`content_deletion.absorb`).

`tests/test_session_content_deletion.py` walks every model pointing at a `Session` or
`Turn` and fails until a new one is placed as words, ids or someone's own record.

### A session's worktree project is not its `project`

`Session.project` is set only for an agentless repo chat; an agent chat leaves it blank,
but its worktree lives under the agent's repo. The runner resolves a transcript by
`(project, task)`, so anything that tells a runner what to ship or resolve
(`/runners/{id}/streams`, `/runners/{id}/backfills`) must send `Session.emdash_project`
(`apps/canopy_sessions/models.py`), never the bare `project`: a blank project makes the
runner skip the session silently. `RunnerBinding` caches it as `emdash_project`, half of
the unique key `(runner, emdash_project, session_key)`: an emdash task name alone is not
an identity.

## Forking a session from a message

`placement.fork_session` (docstring: the cut is always a turn boundary, so the fork never
holds a tool call without its result; it raises for a session that cannot fork). The
server copies the rows and stamps `metadata.fork`; `session_sync.resolve_session`
returns `fork` until the fork records a Claude session of its own; the runner cuts the
transcript (laptop `desktop.fork_session`, cloud `cloud_runner._cut_fork`) and its first
ship replaces the copied rows.

- **A one-session review's chat cannot be forked:** a fork would copy what that review
  read into a session that is not in its profile (`placement.fork_session`).
- **Same worktree.** Files are shared, not forked. The app channel (`.canopy-desktop`)
  belongs to the session named in `seeded`, so a fork never takes the source's channel
  (`desktop.channel_held_for`), and closing one keeps a worktree another open session still uses.
- On a cloud runner every turn of a fork runs in its SOURCE's directory:
  `resolve_session` returns `worktree_of` (the root of a chain of forks) and `_turn_cwd`
  keys on it. The stream finds a fork's transcript by its session uuid.
- Only where `placement.fork_runner_supported`; the menu is offered only there
  (`frontend/packages/canopy-ui/src/chat/messageActions.tsx::canFork`).
- /ide shows each child of a session another was started from as a link row under its
  parent (`frontend/src/pages/ide/ideTree.ts::childLinks`). Links come from the viewer's
  own session list, so a child they cannot read is never linked. A runner-made session
  for a dispatched turn takes the turn's parent and the parent chat's people
  (`harness/session_sync.py::_thread_session`).

## A transfer carries the work

`POST /{id}/transfer` (`placement.transfer_session`) re-points the binding and hands over
the conversation; `apps/canopy_sessions/handoff.py` (`SessionHandoff`; its docstring has
the ask / settle / restore / close flow) carries the worktree. The transcript is no
substitute: shell commands change files the transcript only names. The SOURCE runner
packs its own worktree with plain git (`runner/canopy_runner/canopy_runner/handoff.py`,
shared by both runners); a secret-looking name (`is_secret_name`) is skipped and named,
and ignored files never travel.

- **A source is asked if it is reachable, and PAUSED counts** (`Runner.is_reachable`): a
  box whose account is out of tokens still runs its daemon, and the pack is plain git.
  The transfer turn is enqueued when it answers, or after `handoff.CAPTURE_WAIT`
  (`canopy_sessions.settle_handoffs`); a move nobody waits for (a quiet one, a run stopped to be moved) gives a
  source that still answers `handoff.PATIENT_WAIT`. An unreachable source transfers at once with
  **NO SNAPSHOT**, said in the prompt with the reason; so does a **sensitive**
  conversation, whose work canopy-web never holds in the clear.
- **A plain folder travels as its files.** An agent that works in a folder that is not a
  git checkout is packed as a folder snapshot (`kind: folder`, `capture_folder`): every
  file, hidden ones included, with its permissions and checksum, under the untracked-file
  skip rules plus dependency and cache directories. The target lays them down (making the
  folder if it is missing, never over a different file) and checks every checksum; the
  report sits beside the files as `.canopy-handoff.json`. An empty folder, like no folder,
  is `nothing`. A git snapshot whose target folder is not a checkout (the target has no
  clone of the agent's repo) makes it one from the snapshot's GitHub origin, and undoes
  that if the restore fails.
- **The session's clones travel too** (`runner/canopy_runner/canopy_runner/clones.py`): git clones and added
  worktrees inside its folder, in the Claude CLI's scratch folder for it, or made by a command in its transcript
  after it began (one only mentioned, or older, is another session's), or handed out by `canopy-repo-worktree`, which
  names the folder after the session (`_handed_out`). One holding commits, changes or untracked
  files that are on no remote is packed like the session's own checkout, its other unpushed branches included (not one whose change is in the
  default branch already, as after a squash merge: `handoff._landed`), and
  restored under `.canopy-clones/` in the target's folder, beside (never over) a different copy an earlier
  move left there. One whose origin is only a folder on the old machine (a test repo beside its bare "origin")
  travels with its whole history, up to `MAX_WHOLE_BYTES`, and comes back as a repo with no origin: the target could
  fetch nothing (`handoff._only_here`). In a clone of a folder, `origin/x` is that folder's own branch, pushed or not,
  also after its origin is pointed at GitHub: what counts as saved is what the folder got from GitHub, and only the rest
  travels (`handoff._pushed`). One that cannot be carried (over the size cap, a stash)
  is named in `clones_left`; the restore is then not `ok` and the source's task stays open. A test copy (in the
  temporary folder, with nowhere to push to: `handoff._test_copy`) travels when it can, and is only named to the
  agent when it cannot (`clones_tests`): it stops no run from being moved and keeps no machine. A repo in a folder
  pytest made for a test is never packed, remote or not (`handoff._made_by_pytest`). Remote URLs never
  travel, only the normalized repo name.
  On a box where an agent's turns run as its own user, the packing does too, through the turn broker
  (`cloud_runner._capture_as_turn_user`): a conversation's `/tmp` is that user's alone. When it cannot be asked, the
  capture fails and says so; it is never `nothing`. A session an agent's turn started, with no message since, worked in that
  turn's worktree (`work/agents/<agent>/<turn>`), and that is the folder packed (`_handoff_workdir`).
- **So does what it put in its agent's held folder** (`clones.held`): items of `~/.<agent>/held/` that a command of
  its transcript names and that were written since it began, under `.canopy-scratch/held/<agent>/<name>/`. One that
  cannot travel is work left behind (`clones_left`), not a working file.
- **So do its scratch files** (`handoff.scratch_files`): the loose files of the Claude CLI's scratchpad for the
  session, a clone with no commit yet included, checked and restored under `.canopy-scratch/<Claude session>/`.
  Only small ones written in the last days, 2 MB in all (`MAX_SCRATCH_*`). An environment, a cache or a database
  stays whatever its folder is called (`_made_again`), and the chat's own files take their places before
  its helpers' (`_turn`): machines are replaced to start clean, and
  what has piled up stays behind, in one line to the agent and none to the person. They are working files: they give way to the work and the transcript under the size cap, and one that stays
  behind is named to the agent (`scratch.left`) without making the restore less than `ok`. Files written elsewhere
  under `/tmp` do not travel, and the agent is told so.
- **Restore before the agent acts.** The target unpacks into the new worktree, refusing
  over tracked changes or onto a different repo, then checks `git status`, HEAD and the
  diff against the source's. The prompt's first command waits for its report (emdash
  types the prompt as it creates the task, so on a laptop the restore races the agent
  and the wait is what orders them).
- **Conversation.** A cloud target is given the source's transcript under its own Claude
  session id and resumes it (`resume_planned`); if it cannot place it, it uses
  `cold_prompt`. emdash and the Claude app start their own Claude process and cannot
  resume a placed file, so a laptop target gets the preamble path.
- **Close only when the work is elsewhere.** The source closes its task after a verified
  restore, or once a late snapshot is held. Until then its session report does not file
  that task as a new session (`handoff.suppressed_tasks`). A failed close, or a task KEPT
  because it holds the only copy, raises the `transfer_left_open` alert. A task kept because
  its work could not be packed is packed again once its box runs newer code (`handoff.repack_q`):
  it closes if that finds no work of its own, else the alert asks a person. A source with no
  worktree for the session at all says `nothing` (`HandoffCapturedIn`): no work
  can be lost, so the task closes at once (`SessionHandoff.NOTHING`) and holds no machine.
- **Clones that could not be put in go in later, by themselves.** When git clones are ALL a restore
  missed, the chat's next turn on a cloud box carries them (`handoff.late_clones_for`, `late_clones` on
  the claim): the runner puts each beside whatever is there, before the agent starts, and never touches
  the chat's own folder. canopy-web checks the answer against what was missing, not the report's `ok`
  (`handoff.record_late_clones`), and only then lets the source close. The alert is raised when
  `LATE_CLONE_TRIES` run out, when nobody writes in the chat for `alerts_handoff.LATE_QUIET`, or at once
  when the source machine is leaving. A leaving machine does not wait for someone to write: canopy sends the
  chat one turn for the move (`handoff.fetch_late_clones`), the runner makes every try left before its agent starts
  (`tries`, on one download, within the time one may take, and none once the turn is stopped), so the chat is told once whether the code came, and again only if a reported try ended with some left; a chat that was closed is closed again.
- **What the person sees.** A move's prompt opens with `handoff.MOVE_MARK` and one plain
  line (`handoff.move_notice`: where to, by fleet and short machine id, and whether the
  work came, with up to three clones or temporary files that stayed named and the rest counted); the chat draws that line and folds the rest under "What the agent was told"
  (`frontend/packages/canopy-ui/src/chat/MessageItem.tsx::describeMove`). An idle session's agent is told to answer a clean move
  in one line that names what the chat was waiting for (`handoff.WHERE_IT_STANDS`), and with a message waiting to leave unfinished work for the answer to it
  (`handoff.MESSAGE_FIRST_NOTE`), so it is not reported twice.
- **The transfer turn runs first.** Until it has been claimed, the claim holds every
  other turn of the session (`routing.transfer_held_q`) and their status reads
  `queued_behind`, so nothing reaches the target before it has restored the work. A
  `record_session` from the source meanwhile leaves the binding on the target.
- **Onto another agent CLI.** `cli` on a transfer continues the conversation on another
  CLI its agent is set up for. `placement.cli_switch_refusal` holds the refusals; a
  sensitive conversation moves only to a CLI in `clis.SENSITIVE_CLIS`. A switch never resumes
  (`SessionHandoff.to_cli`): the conversation is held to the new CLI at settle, and the
  work still travels as a snapshot.
- **Batch.** `POST /transfer-all` moves every open session on one runner that is idle now; see
  `apps/canopy_sessions/api_transfer.py`.
- **How transfers went, across many sessions.** `GET /handoff-report`
  (`apps/canopy_sessions/api_handoffs.py`, counting in `apps/canopy_sessions/handoff_report.py`) reads every
  `SessionHandoff` in a window (`api_handoffs.DEFAULT_WINDOW`), optionally off one source runner and/or
  onto one target: each step counted on its own (capture, restore, close, each adding up to
  `total`), NO SNAPSHOT by why (`handoff_report.no_snapshot_reason`), median and p90 from the
  ask to settled and to a verified restore, and the PROBLEMS (`handoff_report.problems_of`)
  with the rows' own reason. A sensitive conversation's or an empty source's NO SNAPSHOT is by
  design, not a problem; a task left open on the old box is, as its `transfer_left_open`
  alert says. It counts only the sessions the caller may read (`access.readable_sessions`
  under the list's tenant rule), so it never says more than each session's own `/handoffs`;
  a runner admin sees a discovered session only while it is still bound to their box. A
  sensitive or deleted session's title is blank, as in the session list. `not_asked`
  keeps only its sentence, so its three causes are told apart by what the row says: keep
  `handoff.why_not_capture`'s wording and the report in step. The runner page's
  Transfers section is this report for sessions moved off that box
  (`frontend/src/components/supervisor/RunnerTransfers.tsx`).
- **A box that is leaving** moves each session the moment it is idle, stops what still runs past its time
  limit and has it carry on where it lands (`carry_on.py`), closes what the session
  housekeeping would close, and says what it could not move (`runner_leave.py`,
  [runner-leaving.md § A runner leaving](runner-leaving.md#a-runner-leaving-rotating-a-machine)).

## Secrets shared with a chat: sealed to the machine running it

The rules, each load-bearing, are in the docstring of `apps/canopy_sessions/secrets.py`
(`models.SessionSecret`; routes in `secrets_api.py`): canopy-web cannot read the value
(sealed in the browser to the bound runner's approved device keys), the value never
enters the chat as a `Message`, only the session driving the chat gets it (the chat key,
`models.ChatKey`), and it lives for `secrets.TTL`. Gotchas the code does not make
obvious:

- A plaintext `value` is 422 `sealed_only`; a value sealed to a key that machine does not
  hold is 409 `stale_recipients`; nothing to seal to is 409 `no_runner` or
  `runner_has_no_ecdh_key`, and the share form shows the same sentence before anyone types.
- An agent's turn run as its own user cannot reach the machine's key, so `canopy secret exec` has the AWS broker open the value (`runner/ec2/aws_broker.py::answer_open_shared`): only for the chat root noted as it started that turn.
- A chat moved to another machine cannot open what was sealed to the old one: share it again.
- A repo chat's CLI calls as the person through its caller token, and these routes are not MCP tools, so the token is let through for GETs here only when the chat key names the token's own conversation (`apps/harness/caller_tokens.py::reads_its_chat_secrets`).
- `GET /api/session-secrets/key/{name}` without `sealed=true` is 409 `update_canopy`
  (`secrets_api.py`): plaintext is never served.
- **Honest limit:** canopy-web names the keys at the moment of sharing, so a canopy-web
  compromised at that moment could name a key of its own; nothing it stores can be read
  by it afterwards. The form shows the machine and its key's fingerprint.

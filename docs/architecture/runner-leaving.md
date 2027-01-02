# A runner leaving, and retiring one

How a box is emptied without losing work, and what goes when a runner is retired.

**See also:** [runners.md](runners.md), [runner-fleets.md](runner-fleets.md) (the scaler that starts most leaves),
[chat-sessions-recording-and-transfer.md](chat-sessions-recording-and-transfer.md) (the transfer itself).

## A runner leaving (rotating a machine)

To terminate a box without losing anyone's work, mark it leaving (`POST /api/harness/runners/{id}/leave`,
`RunnerLeave`; the flow is the docstring of `apps/canopy_sessions/runner_leave.py`). What an agent must
not break:

- **A leaving box claims nothing new** (`claim_next_turn`, above the pin like the pause): only turns of the
  sessions it keeps, and it finishes the turns it holds. No placement or pin chooses it
  (`placement._placeable_runner`, `turn_gates.resolve_pin`; `placement="wait"` on a session there
  pins nothing, so the turn follows the session), and `turn_reach` reads a turn of a session on it as
  waiting behind that session's running turn, then behind the transfer. It is not the fleet's `power`,
  which the scaler owns.
- **No turn stays pinned to it**: every drain releases each queued pin to the box except the kept
  sessions' (`runner_leave.unpin`) — a chat turn follows its session's binding, any other turn goes
  back to its routing. That also closes the race of a send that read the binding before a move committed.
  Two kinds are cancelled instead (`runner_leave.cancel_stale`): a readiness drill of the box (and no new
  one starts, `drills.start_drill`), whose run elsewhere would report this box ready; and the turn of a
  transfer still on its way ONTO the box, which would otherwise follow the session to the next box with a
  snapshot meant for this one (the handoff keeps it for `restore_late`).
- **A session moves only when no turn drives it** (`placement.busy_reason`): idle ones when the leave
  starts, a busy one when its turn ends (`turn_close.close_turn` → `runner_leave.after_turn`) or on the
  clock's `canopy_sessions.runner_leave` job. Each move is an ordinary transfer under the leave's
  starter, so the handoff carries the work and a message sent meanwhile runs on the target after it.
  A session the box no longer reports is the leave's too when a message waits on it.
- **An idle session moves without waking its agent** (`quiet` → `handoff._park`; a vanished box's too). No
  transfer turn is made: canopy-web holds the snapshot, so the old box may close the task and go. The next
  turn enqueued in the session (`handoff.wake`, from `enqueue_turn`) makes the transfer turn first and waits
  behind it. While parked the snapshot is the only copy: every turn of the session is held
  (`routing.transfer_held_q`), a second move takes the same handoff along (`handoff._retarget`), and it is
  kept, with no time limit, until someone decides about the work in it (`handoff.undecided_q`); one that holds nothing
  unpushed goes after `ARCHIVE_KEEP` (the agent is then told so). Because nobody has unpacked it yet, the old box
  unpacks it itself before it says "packed" (`prove` → `canopy_runner.handoff.proof_of`): in an empty folder, with
  only the commits known to be on the remote. When that does not give the same work back, the old copy is `KEPT`,
  and so is the box. Cut-off runs, sessions with a message waiting, sessions
  an agent's own thread may continue (`handoff._agent_thread`; a one-off dispatch's may not), and moves a person asks for start at once.
- **Moving is not reading** (`runner_leave._authority`): emptying a box you administer moves every session
  on it, the ones you cannot read included. You see none of it (the report counts it without a name, its
  `TransferRequest.mover_cannot_read` row keeps no brief), the target must serve the session's own
  workspace (`runner_leave._in_its_tree`), its turn there runs as the session's own person, and that
  person is told (`apps/canopy_sessions/attention_moved.py`). A sensitive conversation, one whose content
  was deleted, and a plain transfer still need someone who may read it (`access.may_move`).
  A restore that failed is part of the move: the box's administrator may retry it
  (`POST /api/canopy-sessions/{id}/handoffs/{handoff}/restore`, the handoff id from the leave's
  `work_left`) for a handoff that leave made (`runner_leave.may_retry_restore`). The answer carries no
  content (`handoff.content_free_summary`), the turn runs as the session's own person, the retry is
  recorded as theirs (`session.restore_retried`), and the person is not told again.
- **Running work gets a time limit** (`RunnerLeave.deadline`; `time_limit_minutes` on the route, default
  `RunnerLeave.DEFAULT_TIME_LIMIT_MINUTES`, 0 for none). Starting a leave again keeps the running deadline unless it names a limit, which
  then counts from now. Past it, `runner_leave._cut_off` stops what drives each session
  (`control.cut_off_session`, which leaves queued messages alone), and the session moves only once the box
  has reported the run stopped: its files are never packed while the agent writes, and a run that ended
  only because its lease lapsed is refused until a person retries. A stop is asked again every
  `STOP_RETRY` and refused after `STOP_GIVE_UP`; if that run ends later the session still moves. Only a
  session that can move right now is stopped, and only once the box, asked while the run goes on
  (`apps/canopy_sessions/pack_checks.py`, `POST /runners/{id}/pack-checks`), could pack its files whole: a run
  whose work would not survive the move is left to finish, and asked about again. A box whose code does not
  answer (`capabilities.pack_check`) is not asked. One that then stays (the leave is cancelled, its target
  went away) carries on where it is.
- **A session that was cut off carries on, for whoever it was for** (`apps/canopy_sessions/carry_on.py`,
  `SessionHandoff.carry_on`): its turn on the target says the run was stopped part way and to check what
  was already done before repeating an outside step. It names the steps and subagents the stop cut off, which no person
  refused though the CLI records it so, and apart from them what ran in the background (`carry_on._named_cut`); every
  other brief only counts them, as a prompt is shown where tool rows are hidden (`carry_on.what_was_cut`). It keeps the stopped run's asker, access profile,
  trigger and agent task (`carry_on.as_run`), never the authority of whoever started the leave. It is not
  another occurrence of a schedule, a stopped run raises no failure and no debugger, and what ends with a
  turn must ask `harness.services.cut_off_for_move` first (an agent task and a brain run do). An idle
  session keeps the brief that reports and waits.
- **Waiting for a person is not work in progress**: a session blocked on a question
  (`carry_on.question_of`, no subagent running) is cut off and moved at once, whatever the limit, and asks
  again on the target.
- **Never cut off**: a sensitive conversation (its files are never packed), a plain job, and a turn with no
  open session. They run to their end and the box waits.
- **Closing is the housekeeping's call, not the leave's**: a session the orphan reaper or the turn-end
  settle would close now is closed by them; one with a message waiting is always moved. The one exception
  is asked for: a leave with `close_quiet_after_days` closes a session nothing drives that has been quiet
  longer than that (`runner_leave._close_if_quiet`).
- **A session that cannot move is refused once and kept**, with the reason, and the box keeps serving it;
  starting the leave again retries it (and keeps `started_at`). A leave to any runner with none online
  right now waits rather than refuses.
- **`done` is the only signal that the box can go**: nothing remains or runs, no queued turn is pinned to
  it, and it owes no handoff — counted over every transfer off it, whenever it began
  (`runner_leave.owes`): a pack or close still due, or a task that kept the only copy of its work. So an
  old `KEPT` or close-pending handoff off the box keeps `done` false until it is resolved from its
  `transfer_left_open` alert — on purpose: terminating the box would lose that work. The one limit is a
  CLOSED session's, below.
- **Closed sessions are looked at too, before a cloud box is `done`** (`apps/canopy_sessions/closed_work.py`,
  whose docstring is the procedure). The box says for each whether its folder, its clones or what it put in its
  agent's held folder (`~/.<agent>/held/<name>`) is on no remote (`cloud_runner._check_closed`, `pack_check` 2).
  Work found, an error, silence and an older runner are treated alike: the session makes a quiet move and stays
  closed, its snapshot kept until someone decides (`handoff.undecided_q`), and its person is told (`attention_saved.py`). What cannot be
  copied keeps the box and tells its person until when: at most `closed_work.HOLD_FOR` (72 hours), so the cost
  is bounded at that long of one more machine, with the next replacement waiting behind it. Held work no
  session answers for keeps the box as long, named to its owner (`held_left`).

## Retiring a runner (`apps/harness/retirement.py`)

Every path that retires a runner calls `retirement.retire`: the retire route (`down.sh`, Settings), a
fleet member whose instance left its group (`fleets._retire_gone`), a computer's key holder. What it
does to each table pointing at a runner or its device key is one list, `retirement.RULES`: what the
runner could reach or be routed goes (assignments and workspace orders, vault attachments, its keys'
vault copies, keeper refusals, access tokens, its turns' and machine logins); work waiting on it is cancelled (a
pinned turn, a pending transfer onto it) and, for a gone machine, what it was running is requeued; its
identity stays (device keys, credential list, admins, flags), so `unretire` brings back the same
runner, and history stays. `tests/test_runner_retirement.py` fails for a table that points at either
and has no rule. `retirement.sweep` (the off-request clock, every 5 minutes) applies the same removals
to every retired runner, so nothing a path ever left behind, or a later path forgets, outlives it.

Why a box cannot open the vault holding its Claude credentials is `GET …/vault-diagnosis` (owner or a
runner administrator; `runner_vault_diagnosis.diagnose`): per vault, whether it serves the runner, each
of its device keys (which signs in now, which holds a copy at which key version, whether the copy opens
with it) and one sentence. The box can only say a layer did not open; its `claude.vault` check carries
the CLI's reason and points there.

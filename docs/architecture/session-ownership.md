# Child-session ownership

Agents start sessions for other agents and for people. Every such child says, at birth, **who
drives it to done** — an agent (`managed`) or a named person (`handoff`), there is no third
state — so a parent never leaves work running unowned and a person's
session list is not filled with agent work they cannot tell apart. The rule and its one writer
are `apps/canopy_sessions/ownership.py` (module docstring); the columns are on
`canopy_sessions.Session` (`ownership`, `handoff_to`, `handoff_reason`, `owner_agent`,
`reap_state`) and the log is `SessionOwnershipEvent`.

**See also:** [access-sessions-and-people.md](access-sessions-and-people.md) (who can see a
session, lineage), [api-chat-and-sessions.md](api-chat-and-sessions.md) (the routes),
[api-people-and-attention.md](api-people-and-attention.md) (attention).

## The model

* **`managed`** — AI-managed: an agent owns the child and drives it to done, and when it
  finishes the child **reports back to its parent** (below). It does NOT mean the parent turn must
  close it before that turn ends: a long build dispatched from a Slack thread keeps running after
  the turn that started it, and is not an orphan for it. The parent turn's agent is `owner_agent`;
  an agent creating a child with no turn named owns it itself. People see it collapsed under its
  parent on /ide. It never lands on a person's attention list: that is what `handoff` is for.
* **`handoff`** — made for a named person to take over, with a one-line `handoff_reason`
  (at most 300 characters). `handoff_to` defaults to the person the parent turn works for
  (`turn_asker.accountable_person`: its verified asker, or the person an agent's chain carries),
  else the caller when the caller is a person. It is on that person's attention list until
  closed. The parent's duty ends at the handoff.
* **`""`** — no parent, or a row older than the rule. A person's own branch or fork of a
  session is born `handoff` to them, "you branched/forked this" (`ownership.born_of_person`,
  from `services.create_session` and `lineage.link`); it asks nothing of them, so it is not an
  attention row.

## Invariants

* **One check at birth, before anything is written** (`ownership.for_create`), asked by REST
  and MCP `create_session` and `POST /api/harness/turns/`, with the parent resolved exactly as the
  creation resolves it (`provenance.parent_fields`). Only **an agent's own login creating a child
  with a parent** must declare a mode; leaving it out, or a handoff with no reason, is a 422 with
  `error: ownership_required` and a message naming the fix (`ownership.FIX`). A person's create
  and a parentless one are never refused for leaving it out. A board card's `on_approve[]` turns
  are held to the same declaration when the card is filed (`ownership.check_spec`, from
  `api_board.create_tasks`) and carry it onto their turn at approval (`ownership.for_spec`).
* **Spawn caps** (agent creates only, `error: spawn_cap`): open managed children per parent turn
  (`SESSION_SPAWN_CAP_MANAGED_PER_TURN`, counting sessions not archived and dispatched turns
  still without one, `ownership.open_managed_children`) and lineage depth
  (`SESSION_SPAWN_CAP_DEPTH`, `ownership.depth_of`). Every refusal is logged (a
  `SessionOwnershipEvent` with no session) so lineage-stats can count them.
* **A turn carries its declaration to the session its runner makes** (`Turn.ownership`,
  `handoff_to`, `handoff_reason`; `ownership.adopt_from_turn`, from
  `session_sync._thread_session` and, for a session made first, `session_sync.link_turn_session`
  when both share the parent turn). Never onto a session some other conversation started.
* **Access follows ownership, narrowly.** The parent agent's login is an editor of a `managed`
  child it spawned (`access._managed_child_q`, leg 9, and `access.is_managing_agent` in
  `role_for`), so it can drive it, read its outcome and close it, whenever it next runs; a `handoff` child gives it nothing beyond the other legs. The
  handoff person is made an editor participant (`ownership._join`), the one participant grant
  this module makes (`tests/test_session_acl.py::ALLOWED_GRANTERS`).
* **After birth, `ownership.transition` is the only writer** (`POST
  /api/canopy-sessions/{id}/ownership`): take over (`handoff` to yourself, anyone with write),
  hand off (`handoff` to a named person with a reason; an agent may leave the person out for
  the one its turn works for), hand back (`managed`, only by the person it was handed to, and only
  with an `owner_agent`). Each change clears `reap_state` and writes one event with actor, from,
  to, reason and time. A close or archive of an owned child is logged too
  (`ownership.note_closed`), which is how lineage-stats tells a close by the parent's own agent.
* **A managed child reports back to its parent.** It calls `report_back_to_parent`
  (`POST /api/canopy-sessions/lineage/report-back`) as its agent's own login — the agent its live
  turn runs as, or the one that dispatched it (`lineage_api._managed_child_of`) — and the report is
  a turn in the parent, accountable to the person behind the dispatching turn
  (`lineage_api.report_person`), so the parent's agent says it wherever the parent lives (its
  Slack thread, via `slack.relay`). A final report stamps `Session.reported_back_at`. The child
  knows it must: the caller envelope's `managed_child` block (`caller_context._managed_child`).
  When its agent closes out a turn (`POST /api/agents/{slug}/turns/`) without having reported back
  since that turn started, canopy relays the close-out's title and summary (none for a sensitive
  conversation) as a final report, once per turn (`lineage_api.relay_closeout`).
* **A failed child tells its parent, once** (`apps/canopy_sessions/child_failed.py`). When a
  `managed` child's turn ends `failed` or `lost`, its open parent gets one message as a turn there:
  which child and how it ended, never its words. It is canopy's own message, accountable to the person
  behind the parent's turn, and only while they can still write in the parent.
* **The reaper judges a managed child by its progress, and never closes on doubt**
  (`ownership.reap`, on the off-request clock from `harness.sweeps.reap_orphan_sessions`). The end
  of its parent turn alone means nothing. A candidate is `managed`, open, undecided, its parent
  turn over (or gone, `ownership.unparented_q`), and with no turn on it in flight — a child still
  working is never one. One that **reported back** since its last turn started
  (`ownership.reported_q`) is archived (`reaped`) as soon as `ownership.inert` is sure: nothing
  running or queued, no dialog, its last turn `done`, an agent reply last that asks nothing, and
  not a sensitive conversation (whose words the server must not judge); if it is not sure, it waits
  `SESSION_ORPHAN_TTL` and is then `needs_judgment`. One that went quiet for `SESSION_ORPHAN_TTL`
  (no turn in flight, no activity) **without reporting back** is an orphan (`ownership.orphans`,
  the list's `orphaned=true` and lineage-stats' `orphaned`) and is `needs_judgment` however inert it
  looks — nobody heard the end of that work. An error while classifying is a judgment too. The
  window measures silence only (a turn in flight is never timed out here), and 24h lets a parent on
  a daily cadence pick a quiet child up on its next turn before a person is asked.
* **Housekeeping is testable by hand, through the clock's own function**
  (`apps/canopy_sessions/housekeeping.py`, module docstring). The reaper
  (`POST /api/canopy-sessions/reaper/run`), the turn-end settle (`POST /api/canopy-sessions/settle/run`,
  `POST /api/canopy-sessions/{session_id}/settle`) and the stale-handoff nudges
  (`POST /api/canopy-sessions/handoff-nudges/run`) each run the very function their clock runs
  (`ownership.reap`, `housekeeping.settle`, `housekeeping.nudge_stale_handoffs`), and `dry_run`
  (required on the API) decides and writes nothing. Each row says `{id, title, agent, action, why}`;
  the title only to someone who may read the session (`housekeeping.rows_out`).
  A session NAMED in a reaper run that the sweep passes over still gets a `skipped` row saying
  why (parent turn still running, a turn in flight, recently active, not managed, already
  decided…; `housekeeping._why_not_orphan`) —
  a by-hand run never answers with silence.
* **"Asks a person" is read from the reply's last `ownership.ASK_TAIL` characters**
  (`ownership._asking_lines`): a question mark, or a waiting-on-you phrasing without one — the fleet's
  `⏸ … waiting on you for:` line, an approval, a decision, an unsent draft, a note "for <agent>'s
  owner", a choice offered — unless the line says there is nothing (`Waiting on you: nothing`). A
  reply that asks is handed off (settle) or left for judgment (reaper), never closed.
* **Who may run them: `housekeeping.operator_slugs`** — `sessions.operate` (workspace admins), or
  whoever may start a runner's readiness drill (`harness.runners.can_administer_runner`) for the
  workspaces that box serves (`routing_orders.runner_tenant_slugs_of`); anyone else 403
  `not_operator`. Every refusal code of ownership and its housekeeping is declared once, at the top
  of `ownership.py`.
* **A kill switch in the DB, not the environment** (`SessionSweepSwitch`, `housekeeping.set_state`,
  `GET`/`POST /api/canopy-sessions/reaper/state` and `/settle/state`, each change a settings-audit
  row and on the row): off, the clock does nothing (`housekeeping.reaper_tick`, `settle_tick`) and a
  run that would act is 409 `reaper_paused` / `settle_paused`; a dry run still answers. The settle
  also needs `SESSION_SETTLE_ENABLED`.
* **The turn-end settle closes only an unattended top-level session, and only when sure.** When a
  turn ends done (`turn_close.close_turn` → `housekeeping.settle_after_turn`, after commit; and
  `harness.sweeps.settle_unattended_sessions` as the backstop for a reply that arrived late), a
  session with no parent, no ownership and no person attending it (`staleness.unattended_q`, the
  same leg the cloud runner's sessions retire on) is judged by the reaper's classifier
  (`ownership.classify`): clearly done → archived, `reap_state=settled`; its last reply asks
  something → `handoff` to the person who set up its trigger, else its agent's owner
  (`housekeeping.handoff_person`), reason = the asking line; anything else, a failed turn or an
  error → left open, untouched. Never a learning run's own conversation (`housekeeping.candidates_q`):
  no one may read it, so a hand-off (which makes its person a participant) would open it, and the run
  archives it itself when it ends (`apps/brain/runs.py::finish`).
* **A session that stopped mid-work is investigated, never closed as done**
  (`apps/canopy_sessions/stopped_midwork.py`). A laptop turn is done once its session is created, so
  its end says nothing about the work. The same settle run opens one failure investigation per session
  (`auto_debug.on_turn_troubled`, an `investigated` event) when its box says the agent's process has
  exited, the transcript has arrived and ends in a tool call, and it has been quiet for
  `stopped_midwork.QUIET_AFTER`. A person in it, a running tool or subagent, a waiting dialog, a
  transcript still on its way, or a box that does not report its engine's state: not judged stopped.
  At most `stopped_midwork.MAX_PER_RUN` a run, under auto-debug's own caps.
* **Settling never breaks a conversation.** A web send into an archived session reopens it
  (`send.send_message` → `control.unarchive_session`); new mail reopens the thread's closed work
  session (`session_sync._reopen_for_mail`) and anchor (`mail_anchor.revive_for_mail`); a reopened
  settled session is a candidate again (`housekeeping.candidates_q`). A plain reply into a CLOSED
  Slack thread is not delivered (`slack.services._closed_thread_session` → `_closed_notice`), so a
  session bound to a Slack thread is never settled.
* **A stale handoff is nudged once.** Open past `SESSION_HANDOFF_STALE` with no turn on it since it
  was handed (`ownership.stale_handoffs`, also the list's `handoff_stale=true` and lineage-stats'
  count) → one push to its person (`push.services.send_to_user`, the channel "waiting on you"
  already uses) and a `nudged` event, which lifts its attention row (`attention.items`); never a
  second for the same handoff (`housekeeping.nudge_stale_handoffs`).
* **Every act names its actor**: the caller, or `system:reaper` / `system:settle` / `system:nudge`
  (`SessionOwnershipEvent.system`, `ownership.actor_name`). `?reap_state=…&since=` windows on when it
  was decided (`Session.reaped_at`, `api.LineageFilter.windows_decision`), so the reaps of a week
  can be audited.
* **Runners say which canopy they run**: the heartbeat's `health.canopy_version` (`canopy --version`)
  and `canopy_plugin_version` (`runner/ec2/cloud_runner.py::health_report`,
  `runner/canopy_runner/canopy_runner/cli_refresh.py::versions`), served on the runner row as
  `canopy_version`, `canopy_plugin_version` and `canopy_behind` against `expected_canopy_version`
  (`RunnerOut.resolve_canopy_behind`); unknown is null, never behind.
* **Reads**: the list filters (`api.LineageFilter`: `parent_session`, `parent_turn`,
  `ownership`, `handoff_to=me`, `reap_state`, `orphaned`, `handoff_stale`) only narrow what the caller already
  reads. `GET /api/canopy-sessions/lineage-stats` is counts only, over the workspaces where the
  caller holds `logs.read` (`ownership.stats`). `GET /{id}/info` serves the log and the children
  the caller can read.

## On /ide

`frontend/src/pages/ide/ideTree.ts`: rows and child links look as they always did — the
ownership mode adds no badge or count. The one difference: a managed child is NOT also listed as
its own top-level row while its parent's row is in the tree (`collapsedIds`); it shows only as the
usual link under the parent. A handoff child keeps its own row as well as the link. A managed child
whose parent has no row (filtered out, archived, not listed, or itself collapsed) keeps its own row,
so nothing vanishes. "Started by me" also keeps sessions handed to you (`isMine`); the default list
is unchanged (`DEFAULT_FILTERS`). The row menu offers Take over and Hand back
(`SessionContextMenu.tsx`); Session info shows ownership, owner agent, children and the log
(`SessionInfoPanel.tsx`).

## Prior art the design follows

* OpenAI Agents SDK agents-as-tools vs handoffs, and Google ADK AgentTool vs
  transfer_to_agent: "the parent keeps control" and "control transfers" are two distinct,
  declared acts — here `managed` and `handoff`.
* Structured concurrency (Trio nurseries) was the first model — a managed child closed before
  its parent turn ends — and was dropped: agent work outlives the turn that dispatches it (a
  build started from a Slack thread), so the parent's duty is to hear the result, not to wait for
  it. A managed child reports back, like a background job's completion callback.
* Kubernetes ownerReferences with garbage collection and finalizers, and Linux child
  subreapers: ownership lives on the child, and orphans go to a known reaper. Erlang/OTP
  supervisors: bounded restarts and spawns, and escalation instead of silent loss — the spawn caps
  and `needs_judgment`.
* A2A task states and Devin's waiting_for_user: "waiting on a person" is its own state — a
  handoff is an attention row.
* Anthropic's multi-agent research system and Claude Code subagents and agent teams: spawn caps,
  clear briefs, children that return lightweight references; orphaned sessions are a named
  failure mode.

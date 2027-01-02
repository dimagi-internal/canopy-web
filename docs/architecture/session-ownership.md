# Child-session ownership

Agents start sessions for other agents and for people, and canopy starts some itself. Every such
session says, at birth, **who drives it to done**: an agent that asked for it (`managed`), a named
person (`handoff`), or, for canopy's own work, the agent running it (`own`). An agent always
chooses between the first two; nothing chooses for it. So no work runs unowned, and a person's
session list is not filled with agent work they cannot tell apart. The rule and its one writer
are `apps/canopy_sessions/ownership.py` (module docstring, which names the modules beside it); the words
are `apps/harness/session_ownership.py`; the state is on `canopy_sessions.Session` and the log is
`SessionOwnershipEvent`.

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
  (`ownership.REASON_MAX`). `handoff_to` defaults to the person the parent turn works for
  (`turn_asker.accountable_person`: its verified asker, or the person an agent's chain carries),
  else the caller when the caller is a person. It is on that person's attention list until
  closed. The parent's duty ends at the handoff.
* **`own`** — work canopy itself started: a schedule, a trigger, an investigation, a drill, an
  approved card that named nobody. `owner_agent` is the agent RUNNING it. It may name a parent (an
  investigation names the turn that failed) but owes it no report, so the turn-end settle closes it
  like any unattended session. No caller may ask for it (`session_ownership.ASKABLE`).
* **`""`** — a person's own conversation or work, or a row older than the rule. A person's own branch or fork of a
  session is born `handoff` to them, "you branched/forked this" (`ownership.born_of_person`,
  from `services.create_session` and `lineage.link`); it asks nothing of them, so it is not an
  attention row.

## Invariants

* **An agent never gets a default** (`ownership.for_create`, one check, before anything is written).
  It is asked wherever a caller starts an agent's work: `create_session`, `POST /api/harness/turns/`,
  a fork, Run now on a schedule or trigger, an agent task and a recipe dispatch. When an agent is
  behind the create, with a parent or without, leaving the mode out, or a handoff with no reason, is a
  422 with `error: ownership_required` and a message naming the fix (`ownership.FIX`). A person may
  leave it out. A board card's `on_approve[]` turns are held to the same declaration when the card is
  filed (`ownership.check_spec`) and carry it onto their turn at approval (`ownership.for_spec`).
* **Who is behind a create is read from the credential** (`ownership.creating_agent`): an agent's own
  login, or a token a turn speaks for a person with (its caller token, an act-as-you permission), which
  signs in as that person but is that turn's agent acting. So an agent acting as you that says
  `managed` owns the session itself, and still reaches it after the permission has ended.
* **Exempt from the question, each for its reason:** mail joins its sender's own thread; a chat opened in a
  host site's panel is its visitor's conversation, even when the site signs in as an agent; Run now on a
  plain job or an app's own schedule opens no session of the caller's
  (`schedule_services._run_now_ownership`); an agent asking from outside the target's workspace may not
  own a session there, so its task is the target's `own` (`agent_tasks.api._asked_from_outside`).
* **A turn that says nothing fails the build** (`tests/test_turns_say_who_owns_them.py`).
* **Spawn caps** (agent creates only, `error: spawn_cap`): open managed children per parent turn
  (`SESSION_SPAWN_CAP_MANAGED_PER_TURN`, counting sessions not archived and dispatched turns
  still without one, `ownership.open_managed_children`) and lineage depth
  (`SESSION_SPAWN_CAP_DEPTH`, `ownership.depth_of`). A missing mode and a spawn cap are logged through `ownership._refuse`
  (a `SessionOwnershipEvent` with no session) so lineage-stats can count them; an unknown mode
  value and a `managed` child with no turn to drive it are refused without a record.
* **A turn carries its declaration to the session its runner makes** (`Turn.ownership`,
  `handoff_to`, `handoff_reason`; `ownership.adopt_from_turn`, from
  `session_sync._thread_session` and, for a session recorded first, `session_sync.link_turn_session`
  when `ownership.made_for` says it was made for that turn). Never onto a session some other conversation started.
* **Access follows ownership, narrowly.** The parent agent's login is an editor of a `managed`
  child it spawned (`access._managed_child_q`, leg 9, and `access.is_managing_agent` in
  `role_for`), so it can drive it, read its outcome and close it, whenever it next runs; a `handoff` child gives it nothing beyond the other legs. The
  handoff person is made an editor participant (`ownership.join`), the one participant grant
  this module makes (`tests/test_session_acl.py::ALLOWED_GRANTERS`).
* **After birth, `ownership.transition` is the only writer** (`POST
  /api/canopy-sessions/{id}/ownership`): take over (`handoff` to yourself, anyone with write),
  hand off (`handoff` to a named person with a reason; an agent may leave the person out for
  the one its turn works for), hand back (`managed`, only by the person it was handed to, and only
  with an `owner_agent`; what was `own` goes back to `own`, `ownership._before_handoff`). No
  sweep hands a session to anyone. Each change clears `reap_state` and writes one event with actor, from,
  to, reason and time. A close or archive of an owned child is logged too
  (`ownership.note_closed`), which is how lineage-stats tells a close by the parent's own agent.
* **A managed child reports back to its parent.** It calls `report_back_to_parent`
  (`POST /api/canopy-sessions/lineage/report-back`) as its agent's own login — the agent its live
  turn runs as, or the one that dispatched it (`lineage_api._managed_child_of`) — and the report is
  a turn in the parent, accountable to the person behind the dispatching turn
  (`lineage_api.report_person`), so the parent's agent says it wherever the parent lives (its
  Slack thread, via `slack.relay`). That person did not write it: every report names the agent that did
  (`Initiator.written_by`, stored in `Turn.origin_ref`, written by the server alone), so it is shown, exported and
  announced to a running turn as automatic, from that agent. The turn runs with that person's access, but nothing in it is their presence or their yes (`act_as.attended_by`, `dispatch_approval.check`). A final report stamps `Session.reported_back_at`; the result of a managed agent task is one. The child
  knows it must: the caller envelope's `managed_child` block (`caller_context._managed_child`), read
  from the turn's own declaration until its runner has made the session, so its first turn is told too.
  When a turn its agent closed out (`POST /api/agents/{slug}/turns/`) ends without a report back
  since that turn started, canopy relays the close-out's title and summary (none for a sensitive
  conversation) as a final report, once per turn (`lineage_api.relay_closeout`).
  One that says just what the last one relayed said (all of it, but for case and spacing), once the parent has read that
  and with nothing after it, is only recorded: the session counts as reported and the parent is not told again.
* **A managed child whose parent is closed still reports to somebody** (`apps/canopy_sessions/closed_parent.py`, module
  docstring). The parent is not opened again. The report, or the relayed close-out, goes to the nearest open conversation above it,
  up managed links for the same person only, when that person may write there, nobody can read it who could not read the
  closed one, and it is an ordinary chat of theirs alone (never Slack, email or a private one). Else it is kept on the
  child (`recorded`): a `final` is on that person's attention list (`attention_finished.py`, `session_finished`) until they open it in
  their own browser or close it, also once canopy closed the child; a `blocked` waits there as always. A person's own
  report, and one whose person cannot open the child, is a 409.
* **A live turn with no session linked yet is told so**: its own agent gets a 409 saying to try again
  (`access.own_turn_awaits_session`); anyone else gets the plain 404.
* **A report says what it is** (`ReportBackIn.kind`, `lineage_api.KINDS`): `progress`, `blocked` (it
  cannot go on until someone decides; the parent's agent is told to make the call or put it to the
  person in the parent), `decided` (a call was made, and by whom) or `final`. Only `final` stamps
  `reported_back_at`. Unsaid, `final: false` is `progress` and anything else `final`
  (`lineage_api.report_kind`).
* **An update with nothing new for the person starts no turn in the parent** (`ReportBackIn.nothing_new_for_person`,
  `apps/canopy_sessions/held_reports.py`, module docstring). It is kept (`HeldReport`) and given to the parent's agent
  in its next turn's envelope (`held_reports`), or in the answer when it closes the child, also after the child ended.
  The mark decides, never the words; one not marked is held only when it says just what the last report the parent read said
  (`child_signals.repeats_last_report`). Only a `progress` update waits: any other kind, any of a sensitive child, and one whose
  sender the parent's agent would not work for in full (`turn_context.for_turn`, asked again when it is given) go at once. It
  does not count as a report the parent heard, so a child that then stops still wakes it, unless a session the child
  manages is at work.
* **An interim report's message asks for what changed, never for an open request again** (`lineage_api._INTERIM`): the
  person already has it, and a `blocked` one is on their attention list. Nor is the parent woken again by a child that
  goes idle with the very words the parent already read (`child_signals._told_already`), until somebody writes in the child.
  Words are compared whole, but for case and spacing (`lineage.same_words`); other words are news. For an unmarked update
  the numbers of steps are left out too, since the stop still brings it to the parent.
* **A `blocked` report stands until somebody answers it** (`apps/canopy_sessions/blocked.py`,
  `Session.blocked_at`). Somebody writing in the session answers it; so does the agent's own `decided`, for a
  question that settled itself. Canopy's own news and a move to another machine do not, and a closing summary or a
  `final` sent meanwhile reaches the parent as "not finished". No sweep closes the session until then. So that it
  cannot wait unseen, the person behind it finds it in their attention list (`attention_blocked.py`) after an
  hour, or at once when the managing conversation is closed, and it comes back up every two days.
* **A `blocked` report moves the wait to the parent.** The child reads `working`, not your move, while that
  parent is open and unfinished (`session_state.prime_asked_parent`, `feed.ASKED_PARENT`), so one question
  reaches the person once. /ide and the supervisor fold a chain of managed sessions under its top one
  (`collapsedWhere`, `hostId` in `frontend/src/pages/ide/ideTree.ts`).
* **The parent hears a managed child as it happens** (`apps/canopy_sessions/child_signals.py`, module
  docstring), never by having to look. A dialog going up in the child (`session_menu_changed` with
  `new_ask`) is told to the parent with its question and options, once per ask, so its agent can
  answer it (`answer_menu`; the managing agent's login is an editor of the child) or put it to the
  person there; the person is still pushed it. A person answering it in the child is told to the parent
  as their decision (`child_signals.tell_answered`, from the `answer-menu` route; never the managing
  agent's own answer). A child turn that ends done with nothing queued, running or waiting, and no report
  of any kind during it, is told to the parent once per turn, as soon as the reply it ended with is stored
  (`child_signals.tell_idle`, on `turn_closed` and on rows that land after it; `child_signals.idle_tick`,
  every minute, is the backstop for a reply that had not arrived or cannot be told from an earlier remark; never for a sensitive child, whose words cannot be read to tell idle from just started); one
  that reported `final` is closed at once when `reaper.reap` is sure. A sensitive child's words are
  never repeated.
* **A managed child's message to a session other than its parent is not a report.** The send route
  names the calling session from the plugin's provenance headers (`child_signals.caller_session`), keeps
  a record on the child (`child_signals.SIDE_SENDS_KEY`) that the idle message names, and answers the
  sender with a `note` saying its parent heard nothing (`child_signals.side_send_note`).
* **Two sessions of one agent that are not parent and child** (two dispatched for one person, say) pass each other
  what they need with a note the person reads and passes on, which starts nothing there and is not a report
  ([access-sessions-and-people.md](access-sessions-and-people.md) § Notes between an agent's own chats).
* **The parent's envelope says where each child stands**: `managed_children`
  (`caller_context._managed_children`, `child_signals.state_of`), and the `managing` situation offers
  `answer_menu` and `close_session` beside every prompt (`harness.situations`).
* **A child its managing agent cannot open** (work handed to an agent of a workspace it is not in,
  `approvals.kinds.agent_work_request`) is canopy's to close. Its reports, canopy's messages about it and the envelope
  say so (`apps/canopy_sessions/out_of_reach.py`), and the agent's own close is answered `out_of_reach`, not 404.
* **A failed child tells its parent, once** (`apps/canopy_sessions/child_failed.py`). When a
  `managed` child's turn ends `failed` or `lost`, its open parent gets one message as a turn there:
  which child and how it ended, never its words. It is canopy's own message, accountable to the person
  behind the parent's turn, and only while they can still write in the parent.
* **A closed child that somebody writes in is the writer's, not its parent's** (`apps/canopy_sessions/reopened.py`).
  A close ends the parent's part, whoever made it: the managing agent, canopy after the final report, or another
  person (nobody is told of a close, and the parent's unread notices are withdrawn on any). When a message then reopens
  the child, the parent is sent nothing about that work by any route above, an agent's own `report_back_to_parent` is a
  409 that says to answer whoever wrote (a person may still report it themselves), and the envelope tells the child's
  agent the same. The child is no longer among the parent's `managed_children`, nor counted as work it waits for. It
  stays `managed`: access, and who may close it, do not change. The reaper does not judge it; it is the writer's
  move like a conversation of theirs (a question there is pushed to whoever last wrote, while they may still write
  there), and `housekeeping.close_quiet` ends it once long quiet. It is the parent's
  again, reports and all, once a turn comes from the parent conversation (`Turn.parent_session`, `parent_turn`) or it is
  handed back. A turn canopy starts there itself is not the parent's; with no person's since
  the close (only canopy's, or another agent's) the reaper judges the child as any other. A child whose task was only
  archived on, or went away with, its machine was not closed and reports as before, until somebody closes or archives
  it: that counts although it was gone already.
* **The reaper judges a managed child by its progress, and never closes on doubt**
  (`reaper.reap`, on the off-request clock from `harness.sweeps.reap_orphan_sessions`). The end
  of its parent turn alone means nothing. A candidate is `managed`, open, undecided, its parent
  turn over (or gone, `reaper.unparented_q`), and with no turn on it in flight — a child still
  working is never one. One that **reported back** since its last turn started
  (`reaper.reported_q`) is archived (`reaped`) as soon as `judging.inert` is sure: nothing
  running or queued, no dialog, its last turn `done`, an agent reply last that asks nothing, and
  not a sensitive conversation (whose words the server must not judge); if it is not sure, it waits
  `SESSION_ORPHAN_TTL` and is then `needs_judgment`. One that went quiet for `SESSION_ORPHAN_TTL`
  (no turn in flight, no activity) **without reporting back** is an orphan (`reaper.orphans`,
  the list's `orphaned=true` and lineage-stats' `orphaned`) and is `needs_judgment` however inert it
  looks — nobody heard the end of that work. An error while classifying is a judgment too. The
  window measures silence only (a turn in flight is never timed out here), and its default is long
  enough for a parent on a daily cadence to pick a quiet child up on its next turn before a person
  is asked.
* **The reaper also closes what has been quiet a long time** (`housekeeping.close_quiet`, the same
  run and kill switch): a session that answers to nobody (`housekeeping.answers_to_nobody_q`: `own`, or no parent and no
  ownership) and that a cloud runner holds (`staleness.cloud_held_q`, whose
  openness is never observed, so a manual-mode one stays open until closed) quiet for
  `SESSION_QUIET_CLOSE_AFTER` (default 72 hours: a weekend's quiet) — no activity, no turn created
  or finished — is archived through `control.archive_session`, history kept. Never one with a turn queued, running or waiting on a
  person, a dialog up, a handoff (unless a person made it to themselves when they started the
  session, `reaper.own_handoff_q`: nobody is waiting) or `needs_judgment` open, a managed child, a Slack thread, a
  learning run's conversation, or a sensitive one (`housekeeping.quiet_candidates_q`).
* **Housekeeping is testable by hand, through the clock's own function**
  (`apps/canopy_sessions/housekeeping.py`, module docstring). The reaper
  (`POST /api/canopy-sessions/reaper/run`), the turn-end settle (`POST /api/canopy-sessions/settle/run`,
  `POST /api/canopy-sessions/{session_id}/settle`) and the stale-handoff nudges
  (`POST /api/canopy-sessions/handoff-nudges/run`) each run the very function their clock runs
  (`reaper.reap`, `housekeeping.settle`, `housekeeping.nudge_stale_handoffs`), and `dry_run`
  (required on the API) decides and writes nothing. A row's title shows only to someone who may
  read the session (`housekeeping.rows_out`). A session NAMED in a reaper run that the sweep
  passes over still gets a `skipped` row saying why (`housekeeping._why_not_orphan`): a by-hand
  run never answers with silence.
* **"Asks a person" is read from the reply's last `judging.ASK_TAIL` characters**
  (`judging._asking_lines`): a question mark, or a waiting-on-you phrasing without one (the
  patterns are there), unless the line says there is nothing. A reply that asks is handed off
  (settle) or left for judgment (reaper), never closed.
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
* **The turn-end settle closes only an unattended session that answers to nobody, and only when sure.** When a
  turn ends done (`turn_close.close_turn` → `housekeeping.settle_after_turn`, after commit; and
  `harness.sweeps.settle_unattended_sessions` as the backstop for a reply that arrived late), a
  session that answers to nobody (`housekeeping.answers_to_nobody_q`, so an investigation closes though
  it names a parent) and has no person attending it (`staleness.unattended_q`, the
  same leg the cloud runner's sessions retire on) is judged by the reaper's classifier
  (`judging.classify`): clearly done → archived, `reap_state=settled`; its last reply asks
  something → the question goes on the board and the session then closes (`ask_on_board.py`): its agent gets one
  turn to bring an open card up to date or add one, or canopy files the card where it may start no turn, waiting on
  the person who set up its trigger, else its agent's owner (`housekeeping.person_asked`). One a person started is left open in their own list; anything else, a failed turn or an
  error → left open, untouched. Never a learning run's own conversation (`housekeeping.candidates_q`):
  no one may read it, and the run
  archives it itself when it ends (`apps/brain/runs.py::finish`).
* **A person's email closes once it is answered** (`staleness.answered_mail_q`, `close_policy.judge_answered_mail`):
  they have the reply in their inbox, so the session holds nothing for them. The same settle archives it when its newest
  turn was mail, ran in auto mode, ended done and said `finished` (`set_handback`), nothing is still at work under it,
  no newer mail waits on the thread, no person has written in the session itself, and its last words ask nothing. Anything else stays open and leaves the
  list a day after its last turn (`staleness.CLOUD_CHAT_IDLE`). New mail on the thread reopens it, and so may
  a person; one reopened by hand is left alone until a turn has run in it.
* **An email turn has two sessions, and ran in one**: `Turn.chat_session` is its thread's anchor (`harness.mail_anchor`),
  `Turn.canopy_session` the work session its runner made. Read `Turn.home_session`, never one of the two by hand
  (`tests/test_turn_home_session.py`).
* **A session set to close when finished is judged by its work, not its words** (`Session.close_when_finished`,
  `apps/canopy_sessions/close_policy.py`). Three explicit settings: true, false (neither the settle nor the long-quiet
  close ever archives it), null (the rule above). It is not auto mode, and an attended or manual session can have it.
  The same settle closes one only when all of these hold: its last turn ended done with nothing running, queued or
  waiting; no session it started is still open; no person wrote in it since it was set (setting it again starts that
  afresh); its agent said `finished` in that turn
  (`set_handback`; its own login may say so of the session its running turn is in, `access.own_handback_session`; in any other session its own turn runs in, the call marks nothing and answers `recorded: false`); and its work succeeded. With `asks`, or
  words that ask, it stays open in the list of the person who started it; where no person did, the question goes on the
  board. Nothing said never closes it.
  **Who sets it**: any starter (`close_when_finished` on the session and turn creates; a turn's is taken by the session
  its runner makes, `close_policy.adopt_from_turn`), then anyone who may write in it
  (`POST /api/canopy-sessions/{id}/close-when-finished`, the Session info panel, which also says what it waits for).
  **The work** (`work_kind`, `work_ref`) is named by canopy's own code only; the app that owns it registers a reader
  (`close_policy.register`) and calls `close_policy.work_changed` when it changes. Two use it: a finding's fix
  (`apps/brain/fix_done.py`) and a readiness check (`apps/harness/drills.py::session_outcome`, whose report is itself
  the closing word, `Outcome.final`). To give another kind of work the same end, pass a `close_policy.Setting` where it
  is started and register its reader; nothing here changes.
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
  was handed (`reaper.stale_handoffs`, also the list's `handoff_stale=true` and lineage-stats'
  count) → one push to its person (`push.services.send_to_user`, the channel "waiting on you"
  already uses) and a `nudged` event, which lifts its attention row (`attention.items`); never a
  second for the same handoff (`housekeeping.nudge_stale_handoffs`).
* **Every act names its actor**: the caller, or `system:reaper` / `system:settle` / `system:nudge`
  (`SessionOwnershipEvent.system`, `ownership.actor_name`). `?reap_state=…&since=` windows on when it
  was decided (`Session.reaped_at`, `api.LineageFilter.windows_decision`), so the reaps of a week
  can be audited.
* **Reads**: the list filters (`api.LineageFilter`) only narrow what the caller already
  reads. `GET /api/canopy-sessions/lineage-stats` is counts only, over the workspaces where the
  caller holds `logs.read` (`ownership_stats.stats`). `GET /{id}/info` serves the log and the children
  the caller can read.

## On /ide

`frontend/src/pages/ide/ideTree.ts`: the ownership mode adds no badge or count to rows and child
links. The one difference: a managed child is NOT also listed as
its own top-level row while its parent's row is in the tree (`collapsedIds`); it shows only as the
usual link under the parent. A handoff child keeps its own row as well as the link. A managed child
whose parent has no row (filtered out, archived, not listed, or itself collapsed) keeps its own row,
so nothing vanishes. Opening a collapsed child opens its parent's folder and links, and the chat header
links any session's parent (`frontend/src/components/chat/ParentSessionLink.tsx`). "Started by me" also keeps sessions handed to you (`isMine`). The row menu offers Take over and Hand back
(`SessionContextMenu.tsx`); Session info shows ownership, owner agent, children and the log
(`SessionInfoPanel.tsx`).

## Prior art the design follows

* OpenAI Agents SDK agents-as-tools vs handoffs, and Google ADK AgentTool vs
  transfer_to_agent: "the parent keeps control" and "control transfers" are two distinct,
  declared acts — here `managed` and `handoff`.
* Structured concurrency (Trio nurseries), where a child closes before its parent ends, does not
  fit: agent work outlives the turn that dispatches it (a build started from a Slack thread), so
  the parent's duty is to hear the result, not to wait for it. A managed child reports back, like a background job's completion callback.
* Kubernetes ownerReferences with garbage collection and finalizers, and Linux child
  subreapers: ownership lives on the child, and orphans go to a known reaper. Erlang/OTP
  supervisors: bounded restarts and spawns, and escalation instead of silent loss — the spawn caps
  and `needs_judgment`.
* A2A task states and Devin's waiting_for_user: "waiting on a person" is its own state — a
  handoff is an attention row.
* Anthropic's multi-agent research system and Claude Code subagents and agent teams: spawn caps,
  clear briefs, children that return lightweight references; orphaned sessions are a named
  failure mode.

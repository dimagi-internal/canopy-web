# Child-session ownership

Agents start sessions for other agents and for people. Every such child says, at birth, **who
drives it and who must end it**, so a parent never leaves work running unowned and a person's
session list is not filled with agent work they cannot tell apart. The rule and its one writer
are `apps/canopy_sessions/ownership.py` (module docstring); the columns are on
`canopy_sessions.Session` (`ownership`, `handoff_to`, `handoff_reason`, `owner_agent`,
`reap_state`) and the log is `SessionOwnershipEvent`.

**See also:** [access-sessions-and-people.md](access-sessions-and-people.md) (who can see a
session, lineage), [api-chat-and-sessions.md](api-chat-and-sessions.md) (the routes),
[api-people-and-attention.md](api-people-and-attention.md) (attention).

## The model

* **`managed`** — the parent agent's turn drives the child, consumes its result and closes it
  (or hands it off) before it ends. The parent turn's agent is `owner_agent`; an agent creating a
  child with no turn named owns it itself. People see it collapsed under its parent on /ide.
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
  `role_for`), so it can close it; a `handoff` child gives it nothing beyond the other legs. The
  handoff person is made an editor participant (`ownership._join`), the one participant grant
  this module makes (`tests/test_session_acl.py::ALLOWED_GRANTERS`).
* **After birth, `ownership.transition` is the only writer** (`POST
  /api/canopy-sessions/{id}/ownership`): take over (`handoff` to yourself, anyone with write),
  hand off (`handoff` to a named person with a reason; an agent may leave the person out for
  the one its turn works for), hand back (`managed`, only by the person it was handed to, and only
  with an `owner_agent`). Each change clears `reap_state` and writes one event with actor, from,
  to, reason and time. A close or archive of an owned child is logged too
  (`ownership.note_closed`), which is how lineage-stats tells a close by the parent's own agent.
* **The reaper never closes on doubt** (`ownership.reap`, on the off-request clock from
  `harness.sweeps.reap_orphan_sessions`). A candidate is `managed`, open, undecided, its parent
  turn over (or gone, `ownership.orphaned_q`), idle at least `SESSION_ORPHAN_TTL`. It is archived
  (`reaped`) only when `ownership.inert` is sure: nothing running or queued, no dialog, its last
  turn `done`, an agent reply last that asks nothing, and not a sensitive conversation (whose
  words the server must not judge). Anything else, including an error while classifying, is
  `needs_judgment`, for a person or a conducting agent to close or hand off.
* **Reads**: the list filters (`api.LineageFilter`: `parent_session`, `parent_turn`,
  `ownership`, `handoff_to=me`, `reap_state`, `orphaned`) only narrow what the caller already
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
* Structured concurrency (Trio nurseries): a parent does not finish with live children — a
  managed child is closed or handed off before its parent turn ends.
* Kubernetes ownerReferences with garbage collection and finalizers, and Linux child
  subreapers: ownership lives on the child, and orphans go to a known reaper. Erlang/OTP
  supervisors: bounded restarts and spawns, and escalation instead of silent loss — the spawn caps
  and `needs_judgment`.
* A2A task states and Devin's waiting_for_user: "waiting on a person" is its own state — a
  handoff is an attention row.
* Anthropic's multi-agent research system and Claude Code subagents and agent teams: spawn caps,
  clear briefs, children that return lightweight references; orphaned sessions are a named
  failure mode.

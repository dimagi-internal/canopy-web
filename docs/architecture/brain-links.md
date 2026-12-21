# Canopy Brain: which project a session belongs to

How canopy ties sessions to projects (`SourceLink`), what it reads to do it, and why a link opens no read by itself.
Part of [brain.md](brain.md).

## Which project a source belongs to (`apps/brain/associate.py`)

`SourceLink` ties a source to a subject (a project), one row per pair, in four layers where the
strongest wins (`associate.rank`): **dispatched** (a turn raised from a task of the project ran in the
session: certain), **signals** (the project's `ProjectSignature` matched against the session's recorded
`activity`, `associate.classify` applying the same rules as canopy's `project_history.classify`, and the canopy
objects the session operated on, `associate.operated`), **judged** (a judge run's ruling, below) and **declared** (an
agent at close-out, or a person). A link is metadata and confers no read by itself; only a `core` link opens the
project leg, and only for a session everyone in agreed to project learning.

- **Linking is how canopy works, not a learning use.** The dispatched and signals layers and the signature seeds look
  at every session that is not shut to them (`associate.shut_reason`: sealed, its source withdrawn, or someone in it
  took it out of learning), whatever its people agreed to and whether "Learning reads" is on. Learning consent
  governs every USE of a link instead: the project leg (`readers.project_q`, `eligible_sources` for
  `project-readers`), a project or group run's sources and `brain_read` (`reading.eligible_for` starts from
  `eligible_sources`) and the judge (a learning run, the same rule). So a link made without consent opens no read for
  anyone: its session is listed to the people who already read it (its own people), never to a teammate.
- **Who sees a link.** A link is shown only beside a session the viewer already reads: the session's own learning
  view (`GET /api/me/learning/sessions/{id}/`), the relations graph (legs 1 to 6), `brain_state` links and
  `list_project_sessions` (`access.readable_ids`). Counts of tied sessions carry no session: a project's readers see
  them (`api_project.readiness`, with how many of them a run may read), and an admin of a workspace holding
  `logs.read` sees counts by project and tier (`state.link_groups`).

- **Signals, not words.** Layer 2 reads `Session.activity` and the title; it never reads a message. How strong a
  signal makes which tier is `associate.classify`.
- **What a session operated on is a strong signal.** `Session.activity["canopy"]` holds the ids the session's calls to
  canopy's own MCP tools named in their arguments (task keys, project addresses, workspace app keys; ids only,
  `activity.py`), each marked `write` or `read`. A task of the project or the project itself, written to, makes
  `core`; read, `adjacent`; a session that wrote to more than `associate.SPREAD` projects (a sweep across the board)
  makes `adjacent` of its writes and nothing of its reads. Workspace apps belong to no project, so their keys are
  recorded and link nothing.
- **A signature is seeded from certain sessions only** (`associate.seed_signature`): from `core` links
  that were dispatched or declared, never from a signals link, so a guess cannot feed itself. It only
  widens; nothing a person added is removed.
- **A project with no signature gets one from what it names** (`associate.seed_from_project`, run from the tick for
  `associate.SEED_BATCH` projects a pass, `seed_missing`): its repo and remote (`repo_slug`, else the one GitHub repo
  its links point at), its own PRs (`associate.own_prs`: those its tasks' links point at, those created in sessions
  its tasks' turns ran in, and in a repo no other project of the workspace names, those its member agents' sessions
  created there), its handle and name as weak name terms, then `seed_signature`. It only adds, and the workspace's
  sessions are looked at again (`associate.due_again`).
- **A person's rejection sticks.** A person's `rejected` declaration outranks every automatic layer and
  every agent; only that same person undoes it (`undeclare`). Another person rejecting it too is recorded
  (`SourceLink.rejected_by`), so when the first takes theirs back the next one's holds it; another person's
  `core` against a rejection is a 409. An agent's declaration outranks the automatic layers but never a person's.
- **Never across a workspace, never a personal project.** Automatic layers link only workspace-visible
  projects of the source's own workspace, and neither a person nor an agent can declare a personal one.
- **A session shut to the layers is not looked at.** A declaration still stands there. A source someone took out is
  looked at again when they let it back in (`consent.include`, `associate.due_again`).
- **A moved session leaves its links behind.** When a session moves to another workspace its source follows
  (`signals._a_moved_session`, `sources.refresh`) and its links to projects of the workspace it left go
  (`sources.drop_foreign_links`); the project leg and a project run also read only links to a project of the
  session's own workspace.
- **Computed, then written.** `associate.propose` computes what layers 1 and 2 would make, reading only; writing goes
  through `put`, whose `outranks` decides whether a stored link keeps its place. The relations graph's would-be links
  are `associate.proposals_for`: the same compute over the sessions the associator may look at (`may_look`), drawn
  only on sessions the viewer reads.
- **Off-request and debounced.** An activity fold only marks its source due (`associate.schedule`); the tick
  `brain.associate` (`associate.run_due`) looks at what is due. A sealed source is never looked at.
- **Declaring.** A person: `PUT /api/me/learning/sessions/{id}/projects/{handle}/` (`core` or
  `rejected`), person-only and off MCP like the rest of `/api/me/learning/`. An agent:
  `PUT /api/brain/sessions/{id}/projects/{handle}/` from its own login inside its running turn, for that
  turn's own conversation only (`core` or `adjacent`).
- **Validating a signature.** `manage.py brain_validate_links` (`associate.compare`) measures stored links against a
  hand-checked list.

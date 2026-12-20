# Canopy Brain

One foundation every learning capability uses: what canopy may learn from, who agreed, who sees
the result, and how a removal reaches what was derived. Capabilities (coaching, personal memory,
project learning, system learning) sit on top.

## What is stored (`apps/brain/models.py`)

Nothing here holds words. A `BrainSource` points at a session (`ref`, plus the typed `session`
pointer); the session's own rows hold what was said, and every rule about them is read live from the
session, never copied.

- **`BrainSource`**: its `sealed_reason` is only what the last refresh saw; `eligibility` never trusts it.
- **`SourceParticipant`**: every person whose words are in the source, from rows canopy already has
  (`participants.people_of`), including people since taken out of it. Agents are never participants. A contact is,
  and makes the source ineligible for every shared use. The rows follow the session (`sources.refresh`, `signals.py`).
- **`LearningConsent`**: one live row per person (`learning_consent_one_live`). **`SourceExclusion`**: one
  person taking one source out, its own row.
- **`BrainCapability`**: something that learns, in one purpose class (§ What learns).

Sources are made lazily (`sources.for_session`) and warmed by `manage.py brain_backfill`.

## Purpose classes

`individual` and `memory` learn ABOUT a person from their own words: only that person's consent
counts. `project` and `system` are SHARED: every human participant must permit the class and none may
have excluded the source (most restrictive wins). A session no person was in (an agent's own scheduled turn or
dispatch) is answered for by **its agent's owner**, asked exactly as a participant is: class, workspaces, standing rules,
membership where it ran (`eligibility._unattended_owner`); a session someone started for themselves has them in it, so it
needs them. An owner's consent never covers a learner about a person. A session is wholly visible for learning if it is visible at all:
everyone in it saw it at the time and knew they were talking to canopy's AI, so consent decides WHICH sessions a
learner reads and never cuts lines out of one. One
participant's exclusion takes the source out of every shared use for good, whether or not they are
later taken out of the session; it stays theirs to see and undo (`/api/me/learning/sessions/{id}/`,
`/api/me/learning/removed/`). What was learned about the others from their own words stays
(`consent.exclude`).

`aggregate` is a fifth, shared class: a person's sessions only ever count toward patterns seen across many people, never quoted or traceable to them; agreeing to `system` agrees to it too. Its guarantees and the design for sharing what was learned across workspaces and organisations: [brain-aggregate.md](brain-aggregate.md).

## `eligible` (`apps/brain/eligibility.py::eligible`)

The one question, asked on every request and cached nowhere: may this capability learn from this
source, for this purpose, about this subject? It fails closed. True only if the source is open and not
sealed (sensitive, a contact's conversation, words deleted, or a learning run's own conversation (`brain_run`:
it retells the sessions it read, and its only participant would be the admin its turn answers to): read live
from the session, the sensitive test being `access._not_sensitive_q`'s, held equal by
`tests/test_brain_sources.py`), the capability is
registered, enabled and declares the purpose, the right people consented to the class, none excluded the
source, no standing rule denies it, the source's workspace is within each person's consent and each is a
member of it (an app member is not). Who is in the source is read from the stored rows AND live from the
session (`participants.people_of`), so someone who joined since the last refresh is asked too;
`eligible_sources` reads the session's `SessionParticipant` rows and turn initiators live in SQL the
same way (`tests/test_brain_participants_live.py`). `tests/test_brain_eligibility.py` is the truth table.

**"Learning reads" comes first.** A source is eligible only when its own workspace has "Learning reads" on
(`learning_reads.is_on`; `eligible_sources` filters by `learning_reads.on_slugs`, the same answer for a listing): a
per-workspace setting, off unless set, a workspace with no setting of its own inheriting the nearest ancestor's that
has one (`learning_reads.effective`). Because the check is in `explain`, every learning read follows it without one of
its own: a run's `brain_read` and `brain_emit`, the project readers' leg and the link judge. Linking a session to a
project is not a learning use and asks neither (`associate.may_look`). Coaching does not go through `explain` (`coaching_allows`), so the setting
does not stop coaching. Nothing is cached; a change is the next request's answer.

A source is judged where its session is NOW: the session's workspace is read live (`_facts`, and the listing's SQL),
never the workspace its source last saw, so a session moved to another workspace is judged there at once.

`eligible` is `eligibility.explain`, which says why. Without a capability, `explain` asks the same question of a
purpose class (what `everyone_agreed` asks).

A standing rule is deny-only: `{capability?, purpose?, class?, workspace?}`, denying when every key it
names matches. A rule the code cannot read denies (`rule_denies`).

## Consent: the person's, and an admin may opt people in (`apps/brain/api.py`, `apps/brain/consent.py`)

`/api/me/learning/` reads, sets and ends a person's consent; `/api/me/learning/sessions/{id}/` takes
one of their sessions out and back. **Every person-only brain route asks one question, `person.refusal`**: the
person's own browser session or a PAT they minted by hand, never an MCP call, and never what
`harness.acting_person.refusal` refuses (an agent's login, a turn's login or token, a request naming a turn, a
runner). An OAuth client signed in as them and a site's or MCP host grant's delegated token speak FOR them and are
a 403 too (`tests/test_brain_person_only.py`). The same question opens the manager leg and the reporting routes. None
of these is an MCP tool (`apps/mcp/api_tools.py` `EXCLUDED`).

**An admin may opt people in** (`POST /api/w/<ws>/brain/consent`, `opt_people_in`; `GET` lists who agreed to what): a
manager of the workspace's learning (`actor.of`, so a person or an admin agent) ADDS classes to the consent of named
members of it or below, or of everyone there who already agreed to any class (`already_agreed`). It only adds
(`consent.admin_opt_in`): dropping a class, narrowing, revoking and withdrawing a session stay the person's. A person
with no consent gets one covering only their workspaces the admin manages (no new ones); one whose consent reaches a
workspace the admin does not manage is refused for that person. Each change is on the person's own log naming who
made it, and the act is a `SettingChange`.

**Learning mode is the `individual` class**, one consent (`access-sessions-and-people.md` § Learning mode); an owner
may set it for a member in the workspaces they own only (`consent.owner_individual_on`, `consent.owner_individual_off`).

**Managing a workspace's learning is not a person's own choice, and an admin agent may do it.** One rule,
`actor.of` (`apps/brain/actor.py`), answers every management route: "Learning reads", a learner's switch, operator, entry
and scope (and becoming accountable for a learner nobody answers for, which makes the PERSON accountable, never the
agent), targets (add, take away, budget), Run now, a `system` or `project` finding's status, acknowledging a flag, and
the brain page's reads and why-not lookup. The caller is the person as themselves (`person.refusal`), or an agent's
own login inside its own running turn (the per-turn login, or a laptop's session login while held:
`turn_asker.serving_turn`; never a stored token) whose
turn answers to a person (`turn_asker.accountable_person`: its verified asker, the person it was started for, or its
schedule's creator); `Actor.may_manage` asks that the login AND that person each own or administer the workspace
(`perms.BRAIN_MANAGE`, inherited roles count) or be a canopy admin. A project target, and a `project` finding, are also
the project's lead's and admins' (`api_manage.may_manage_target`), and an agent's working for one of them once it is a
member agent of the project. A learning run's own turn (its conversation stamped `brain_run`, canopy's `brain-run`
initiator, or a credential or `X-Canopy-Turn-Id` naming one) is refused every management route, person or agent, so a run
never widens itself. An OAuth client, a delegated, act-as (`act_as.EXCLUDED_PATTERNS`) or caller token, an app member, a
contact and a non-member are refused. These routes are MCP tools, since agents reach canopy through MCP; a person's
token over MCP is still refused. Every management write names who acted: a setting's `SettingChange.acting` (agent,
turn, the person it answers to; `audit.note_acting`), shown on the page as "by <agent> for <person>", and an event for
Run now, a flag or a finding's status (`actor.event`, `findings.set_status`) (`tests/test_brain_agent_admin.py`).

`PUT /api/me/learning/` is `consent.set_consent` (its docstring: what a partial update keeps). A change that narrows
the consent runs the removal cascade over the person's sources (`consent._narrows`). What each class tells the person
about who sees what is `consent.CLASS_COPY` (§ Who sees what it produced is what opens).

The person's controls are Settings → Learning (`LearningPanel`) and, on a session's page, "Learning…"
(`SessionLearning.tsx`), shown only to a person in the session (the route answers anyone else 404 or 403): take a
session out or back, and declare or take back its project ties (§ Which project a source belongs to).

Every change is on the person's own audit (`learning.*` in `PersonAuditEvent`) and, ids only, in the event log of each
workspace they are in (source `brain.consent`); taking one session out or back is logged only in that session's
own workspace, never another organisation's. `brain.consent` and `brain.read` events are kept from the event log's
pruning (`events.keep`): the cascade asks who ever agreed (`cascade.ever_agreed`) and the disclosure summary is
recomputed from the reads.

## Coaching is `individual`

`CoachingOptIn` drives the coaching session ACL (leg 5 of `access.py`) and the runner's full
upload (`coaching.full_upload_session_ids`). Both honour removal: a session anyone in it took out of learning
(`access.removed_from_learning`) is read by no coach and shipped for none, and a person is coached only where
their consent allows coaching (`eligibility.coaching_allows`): the workspaces it covers, less any where a standing
rule denies the `individual` class or the `coaching` learner for either of its purposes. The two are kept the same in
both directions: coaching's own opt-in or out mirrors into the `individual` class
(`consent.mirror_coaching`, called by `session_reviewers`), and setting or dropping `individual` through
the learning routes writes the opt-in (`consent._sync_coaching`).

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

## What learns (`apps/brain/registry.py`)

A `BrainCapability` is registered by a canopy admin (`POST /api/brain/capabilities/`, superuser only): one purpose
class, the purposes it declares, its `operators` (agents that may run it) and the plugin `entry` a run starts with. It
starts dark, or preset (`registry.PRESETS`, applied by `registry.apply_presets` only to a learner with no operator), so
turning it on is one switch plus a target. Its runs act for an accountable admin
(`registry.accountable`: who registered it, while active); a canopy admin who enables or changes a feature nobody active
answers for (a seeded learner, or one whose registrant left) becomes its accountable admin, and enabling one with nobody
is refused. Its audience is its class's (`registry.CLASS_AUDIENCE`)
and may only narrow: a wider one is refused, because that is a new class each person must agree to. Its `scope` is how
much of a session its runs read, a view of the core read (`transcript_read.VIEWS`), and it too may only narrow; each
change is an event (`brain.capability`) on each of its operators' workspaces. The built-in
`project-readers` (migration `0005`) is the purpose a project's readers read a session under.

## Who sees what it produced (`apps/brain/outputs.py`)

Outputs (`BrainOutput`) are read by their learner's audience (`outputs.visible_to`, `GET /api/brain/outputs/`): each leg
below opens only for a learner whose `audience` names it (`person`, `coaches`, `manager`; `project_readers`;
`canopy_admins` for the superusers' leg and `agent_admins` for the owners' and admins', as the person and as an admin
agent), so narrowing a learner's audience closes those legs and a learner with none is read by no one. A person's own
`memory` outputs are always theirs. The legs:
`individual` by the person, their coaches (the same rule as reading their sessions, and only outputs made in the
workspaces they coach, `access.coach_scope`) and their manager; `memory` by
the person; `project` by the project's readers; `system` by canopy admins and the owners and admins of the output's workspace
(`perms.BRAIN_MANAGE`; inherited roles count, so an ancestor's owner or admin sees a descendant's findings and a
sub-workspace's or a sibling's never sees them; this leg opens to the person as themselves and to an admin agent in its
own turn (`actor.of`: where its login and its turn's person both manage, `Actor.managed`), never an agent's stored token
or a person's token over MCP; a run started for a workspace writes its findings as that workspace's, `emit`). Pinned to a
workspace, the route answers only that workspace's outputs and the ones below it. Only `active`
outputs are seen: a withdrawn or stale one is seen by no one. Outputs are derived, so they stay readable after
a workspace turns "Learning reads" off; nothing new is made from its sessions then. `ReportingLine` (`apps/brain/reporting.py`, set by a workspace
owner by hand, each change an event) is the manager relationship; it opens a manager's reading of their reports'
`individual` outputs made in the workspace the line is in, and nothing else, and only to the manager as a person
(`api_admin.manager_leg_open`, which is `person.is_person`: their browser session or a PAT they minted by hand, as HCP's governance acts; never an
agent, a turn's token, an act-as token, an OAuth or MCP client or a site's delegated token, and never an MCP call:
`list_outputs` is an MCP tool, and through it the other legs answer but the manager leg stays shut). The reporting routes are person-only
too and are not MCP tools; setting a line names "no such member" alike for an unknown address and a non-member.

## Reading as a project's reader (`apps/brain/readers.py`)

A session `core`-tied to a project is readable, as a seventh leg of the session ACL (`access._brain_project_q`), by
every PERSON who may read that project, when `eligible_sources` passes it for `project-readers`. Never an agent's login
(an agent reads a project's sessions through a brain run) and never a request held to a turn's reach (a caller token).
The leg is opt-in per surface (`access.visible_session_q(brain=True)`): only the session list and search, `GET /{id}`,
its scroll-back and human inputs, and the brain's project listing carry it. Every other surface (turn prompts, ledgers
and raw transcripts, threads, huddles, attachments, the chat socket, exports, Slack, people) reads legs 1 to 6, so a
leg-7-only reader is refused there and a new surface fails closed; `tests/test_brain_project_leg_surfaces.py` lists the
routes. On the surfaces that carry it the reader is a viewer (never a write, share, bind or pull) and the transcript
comes out scrubbed (`common.redact`, via `transcript_read.brain_redacted`), with each read leaving one `brain.read`
event (ids only; reads of a session by a reader coalesce). A list row is metadata, not a read: its title scrubbed,
no opening or last reply (`session_row.BRAIN_ONLY_BLANKED`), and a text search never matches such a row. A page asks
which rows are leg-7-only once (`access.brain_only_ids`). The leg and the record are inert for a session whose workspace has "Learning reads" off.
`eligible_sources` is `eligible` for a whole listing: the structure is SQL and what is not (a consent's classes and
workspaces, standing rules, who is a member where) is judged in Python over the people who consented, once, so nothing is
cached; `tests/test_brain_project_leg.py` holds the two equal over a world.

## A run (`apps/brain/runs.py`, `reading.py`, `emit.py`, `api_run.py`)

The server starts a run of a feature (`runs.start`) for a target (above): a conversation of the operator agent stamped
`metadata.brain_run` (and `brain_target`), with no creator and no participant, and a first turn queued as canopy's own,
accountable to the target schedule's creator (the learner's accountable admin). A run carries a workspace `scope` (`BrainRun.scope`): it reads only
eligible sources of that workspace and the ones below it (`reading.candidates`, `reading.subtree`), and what it emits is
that workspace's (`emit`); eligibility, consent and the cascade apply inside it as everywhere. A `system` run's subject is its scope,
so one run is open per feature and workspace.
**The run's turn is an ordinary full-profile turn of the operator** (`turn_context` resolves it like any system turn of
the agent): its entry skill may do anything the agent's turns may (a task, a PR, a draft, a finding), and outbound
follows the operator's turn mode and rails. What makes it a learning run:

- **Its context is the learning system's** (`context.py`): the learner, the target, the accountable person, the run,
  the sessions due (by source id and count, never a word) and its budget, in its first prompt (`runs.prompt`) and in
  its caller envelope as `brain_run` (`harness.caller_context`), read with `who_is_asking`. One typed, versioned document
  (`context.document`), kept on the run (`BrainRun.context`) and shown with it (`state.context_shown`).
- **It reads the sessions due only through `brain_read`.** Its login reads its own conversation and nothing it is due
  (`access.turn_reach`; the sessions are other people's), so every read is recorded and eligibility, consent and the
  cascade apply unchanged. `brain_read` and `brain_emit` answer only a turn in the run's own conversation while it runs,
  by its credential (a caller token's turn, or the per-turn agent login a full turn reaches canopy with,
  `lineage.turn_of_request`), and only while "Learning reads" is on somewhere it reads (`learning_reads.run_refusal`).
- **It is its own session with nothing carried over.** Its conversation has no creator and no participant, so no other
  turn of the operator, its asker or its login reads it (`tests/test_brain_full_profile.py`); it is never a learning
  source (`participants.sealed_reason`). On the box it is `isolated` (`harness.isolation`): the claim gives it only to
  a runner reporting `isolated` at `ISOLATED_VERSION`, which turns auto memory off for it
  (`runner/ec2/cloud_runner.py` `ISOLATED_TURN_ENV`) and deletes its Claude session once its rows have shipped
  (`_isolated_forget_turn`), so no other turn reads it from memory or disk. A laptop takes none. Its turn names its conversation (`origin_ref.chat_session_id`), and no box makes an unstamped copy
  (`harness.session_sync._brain_run_conversation`; `brain_purge_run_copies`). It is archived at its end.

- **`brain_read`** (the `reading` module docstring is the contract) serves the run's next eligible sources once each,
  best first by triage, only those active within its target's window (an older session is never read and no run walks
  back through a backlog), leaving out what a clean run of the same feature already read for the same subject unless it
  grew since. Each comes through the core read (`transcript_read.read`) in the feature's scope (`reading.view_of`; a
  judge never wider than `opening`), secrets scrubbed, never cut by speaker, and a page always fits one tool result
  (`reading.CLIENT_RESULT_CHARS`: a longer MCP result is saved to a file the transcript rail will not let the agent
  open). The directives of the people in a source travel with it, the sources removed since the feature learned from
  them are named (`revoked`), and every source served is recorded (`BrainRunRead`, a `brain.read` event).
- **Served is not read:** only an acknowledged read is learned (`reading.acknowledge`; undo:
  `runs.reread`); run health → brain-findings.md.
- **Triage** (`triage` module docstring) orders what is due, never filters it: a deterministic, cached, counts-only
  verdict per due session; `brain_read` serves best first and reads any due one by `source`.
- **`brain_emit`** writes one output of a declared kind, about the run's own subject, citing sources, and a `key`
  naming what it is: a repeat folds into the open finding with that key (below). Every cited
  source must be one this run read and must still be eligible now, or nothing is written. The lineage
  (`OutputLineage`) is written from the reads: every source the run
  had read when it emitted, not only the cited ones (`emit.write_lineage`), since all of them were in its context, so
  a removal of any reaches the output; `cited` marks the ones it names, which are all a screen shows. Words are scrubbed,
  object keys as well as values; the same output twice is one. **Every piece of evidence is grounded**
  (`grounding.check`): each `body.evidence` item `{source, index, quote}` must name a source this run read, a row it
  was served, and a quote that is in that row (how quotes are matched: the `grounding` module docstring). One that
  fails refuses the whole emit, naming the item and why, so the run fixes it in the same run.
  A missing `index` is found and written in; the sources evidence names are cited. Emits spend a budget of their own per run turn
  (`mcp.rate_limit`, `BRAIN_RUN_WRITE_LIMIT`), not the accountable admin's.
- The run's conversation holds the words it read. It has no creator and no participant and is not runner-discovered, so
  no session leg reads it and nor do its turns' content routes (`turn_access` asks the session's ACL): nobody reads it
  in canopy-web, the operator's admins included. When a source it read is removed the cascade deletes its content.

## A finding's lifecycle, and repeats

Status, repeats and dismissals, fading by type, breadth and sightings, and the learner scorecard → [brain-findings.md](brain-findings.md).

## Lineage over everything a run makes (`apps/brain/lineage.py`, `alerts_removal.py`)

`brain_emit` outputs stay the default record of what was learned, with their own lineage. Everything else the run's turn
makes is recorded too, by the server, never by the skill: `lineage.capturing`, a decorator on every API route (beside
the settings audit in `apps/api/api.py`), sees the rows a write by the run's turn creates (its credential names the turn;
an MCP tool is the same route) and records each as a `BrainRunArtifact` with `OutputLineage` (`output_kind`
`brain.artifact`) to every source the run had read by then, in the request's own transaction (`SKIP_APPS`/`SKIP_MODELS`
leave out plumbing). The pull requests, issues and links the turn reports in its replies or result are recorded when the
run ends (`lineage.record_reported`; canopy's own pages are rows already).

When a removal reaches a source, the sweep (`lineage.sweep`, from `cascade.sweep`, judged by `cascade.removed_reason`
on the run's learner) undoes what canopy can and **flags** what it cannot (`lineage.undo`): an app registers how to undo
its rows (`lineage.register_undo`: an unstarted task, a draft); a sent email, a published update, a PR, an issue, a
link or anything else is flagged. A flag is
listed on its workspace's brain page ("Could not be undone", `api_manage.flags_out`) to its owner (the person the run
answered to) and the workspace's managers, and raised to its owner as a `learning_removal` alert until one of them
acknowledges it (`POST /api/w/<ws>/brain/flags/{id}/acknowledge`, by the management rule). An artifact holds ids and a
link, never a word.

## Removal and the cascade (`apps/brain/cascade.py`)

What a learner produced is written with its sources (`OutputLineage`), so a removal finds it. `cascade.sweep`
runs on the tick `brain.cascade` and also right after the act that removed something
(`cascade.after_commit`, from `consent.exclude`, `consent.revoke`, a consent that narrows and a session's
content deletion, `signals._cascade_content_deletion`). It is idempotent.

- A source is **removed** for an output when its words are gone (deleted, `withdrawn`, its session gone;
  such a source becomes `withdrawn` for good) or it is sealed; for a shared (`project`, `system`) use when ANYONE
  ever excluded it, still in it or since taken out of it (as `eligible` and `emit_allowed`); or when the person the
  output is about, or for a shared output any person in the source when it was made (`participant_scope`), excluded
  it, stopped agreeing to the class, or narrowed
  their consent so it no longer allows the use: the source's workspace no longer covered (`eligibility.covers`)
  or a standing rule now denying it (`eligibility.rule_denies`, on the output's learner and its run's purpose; a
  rule naming a learner or purpose the sweep cannot tell is not taken to match) (`cascade.removed_reason`).
  Removing X withdraws what was learned about X; what was learned about Y from
  Y's own words stays.
- **Someone joining later.** A run's reads and a link's evidence record no participants, so they are judged against
  who is in the source now, less anyone who never agreed to the class (`cascade.ever_agreed`): every such use passed
  `eligible`, which needed everyone's consent, so that person joined after it. Joining without consent closes every
  later read (`eligible` says no) and destroys nothing already made; someone who once agreed and stopped counts,
  whenever they joined (fails safe).
- An output derived only from removed sources is **withdrawn**: body and title emptied, lineage kept as ids,
  seen by no one. One derived from several is **stale**: emptied and hidden the same way (its words cannot be told
  apart by source), with a `RederiveRequest`; the feature's next run for that subject reads the remaining sources again
  and a clean end closes the request. The learner gets a `RevocationNotice`, served by its next `brain_read`.
- The evidence of every link of a source removed from shared (project) use is deleted, whether or not an output cites it.
- The conversation of every run that read a removed source is deleted (`content_deletion.delete_content`: messages,
  turn events and transcripts), since `brain_read` results and `brain_emit` inputs cannot be cut out source by source;
  a run still working is deleted by a later sweep.
- A personal-memory entry derived from a removed session (HCP `derivedFrom`, `EntryRelationship` with
  `source_kind` "session") is deleted through HCP's own path (`apps/brain/hcp_store.py`, `hcp.delete_entry` as canopy):
  never served to an agent again, its embedding cleared, still shown to its person marked deleted. The cascade acts
  for a canopy user who once agreed to `memory` on any removal (their exclusion, their consent ended or narrowed, the
  words gone, the session sealed); for anyone else only on their own exclusion of the session or its words being gone.
  A contact's entries (no canopy account, e.g. a preference recorded through trusted contacts) are never deleted by
  the cascade, and a seal (a sensitive session, a contact's) deletes nothing for someone who never agreed.
- **A tombstone, not a toggle.** `consent.include` restores eligibility only; a withdrawn output stays
  withdrawn, a replay cannot cite a removed source (`cascade.emit_allowed`), and a runner re-ship of deleted
  words is refused (`transcript_ingest.refuses_ship`).
- The one other store that writes `OutputLineage`, personal memory, is swept by name (`hcp_store.sweep`); a new
  store is added to `cascade.sweep` beside it. The sweep skips withdrawn outputs.

## Disclosure (`apps/brain/disclosure.py`)

Each read the brain allows leaves a `brain.read` event (`readers.record_read`). `disclosure.compact` (tick
`brain.disclosure`, and on each read of the summary, then over only the events of that person's sessions) folds
them into `DisclosureDay`: per person whose
words were in the sources, per learner and day, how many reads and how many of their sessions. Never the
reader's own reads, never a word; recomputable from the raw events (`disclosure.raw_rows`).
`GET /api/me/learning/disclosure/` and `/api/me/learning/removed/` are the person's own and off MCP.
The Settings page `/settings/learning` shows them beside the class switches.

## Where a learner runs: targets and their schedules (`apps/brain/targets.py`)

A learner runs only where it is aimed. A **target** (`BrainTarget`) is a workspace (a run reads eligible sources of it and
the workspaces below it), a workspace project (the sessions `core`-tied to it, in its workspace's subtree), an **agent**
(that agent's sessions in the workspace's subtree) or a **person** (their own sessions they agreed to); a learner
with no target never runs. A `system` learner takes a workspace, a project or an agent; a `project` learner a project or a
group (what it makes is for their readers); a per-person learner (coaching) only a person; the built-in project readers
none (`targets.kind_refusal`). A person target is added by that person for themselves, or by a manager of the workspace
for a member there, and only for someone who already agrees to the learner's class there (`api_manage._person_aimed_at`):
a target never makes anyone learned from, it says whose consenting sessions to read. It is listed as "one person", never
by name. Each target has its own runs, what they read (`reading.learned`, by the run's subject) and findings: a workspace
target's run is about `system` and that workspace, a project target's about the project, an agent target's about that
agent (`agent`, so it runs beside its workspace's), a person target's about that person, each scoped to its workspace
(`targets.subject_of`, `runs.subject_of`).

**A learning group** (`LearningGroup`, `groups.py`, `api_groups.py`): projects of one workspace learned from together, to
find what spans them. Only a name, what to look for and its members; each project's own learning is untouched. Read, with
what it found, by whoever reads every project it ever held; changed and run by those who manage any project in it. `GET /api/brain/workspaces/{slug}/projects/{handle}/learning/`
(`api_project.py`) tells a project's readers whether it is set up; `PUT …/learning/names` is how a new one finds sessions.

**Operators operate where they live.** Each operator runs its learner only in its own workspace and below
(`registry.placed`), so a learner can have an operator per organisation and none holds another's words. A target is
run by one of them, its schedule's agent (`BrainTarget.operator`): named on add, else the nearest
(`registry.nearest`), handed on by `targets.set_operator`. `registry.placement_refusal` is asked on add, each fire and
in `runs.start`; an operator running a target stays (`targets.operator_refusal`).

**Each target's schedule is a normal canopy schedule** (`harness.AgentSchedule`) on the operator that runs it, made with the
target (`targets.add`): its cron, Run now and history are on the agent's schedules page
beside its other schedules, and canopy's own clock fires it (`harness.schedule_clock`, or a laptop runner reporting the
slot). It fires as the learner's accountable admin's standing request (`created_by` is `registry.accountable`, kept in
step by `targets.follow` when the learner's entry or admin changes; each keeps its own operator), so a fire whose admin may no longer
direct the operator is refused like any trigger (`triggers.refusal`). Whoever added the target is recorded on it and in
its `SettingChange`. Deleting the schedule deletes the target, and taking the target away deletes its schedule.

The fire does not enqueue a plain turn: the harness asks the brain's announcer (`harness.schedule_hooks`, registered in
`apps.py`; a project check-in's is the other), which consumes the slot whatever comes of it and starts a run
(`targets.start` → `runs.start`) only when one may start (`targets.why_not`) and there is something new for the target (`targets.has_new`:
an eligible source active in its window that no clean run of it read, or that grew since, so a session linked or agreed
to late is still read, and a target with only old unread sessions does not fire). One run per
target and slot (`brain_one_run_per_slot`), however many firers report it, and one open per target
(`brain_one_open_run`). A slot that starts nothing leaves a `brain.target` event saying why. The run's turn is an
occurrence of the schedule (`origin_ref.schedule_id`), so the schedule's history lists it; its `grace_minutes` is the
run timeout and it is `always_run`. There is no other scheduler: no learner field, interval or tick decides when a
learner runs.

**A target's budget** (the `budget` module docstring: each cap and where it bites) is set by the same people on the
brain page, a setting. A run stops cleanly at a cap, never mid-source or mid-output, and a fire or Run now past a daily
cap starts nothing (`budget.start_refusal`, in `targets.why_not`). Tokens are checked before a run starts, never during
one (canopy-web cannot stop a model mid-turn); a run is one turn by construction.

**Run now** on the brain page (`targets.run_now`) is the target's schedule's own Run now: one run, answering to the
schedule's creator, with who pressed it recorded, or the reason it cannot start. Adding and taking away a target are
settings of the same people, for `<ws>` or a workspace below it (`api_manage.may_manage_target`).
A clean end of the run's turn (`signals`, `runs.finish`) makes what it read and acknowledged count as learned
(`reading.learned`); a
failed one counts nothing and the next fire reads it again. A run open past `BRAIN_RUN_TIMEOUT_SECONDS` is abandoned as failed at the next fire, and its turn is stopped (`harness.cancel_turn`), so nothing runs on
for a run that is over. A system run's outputs are findings: they act on nothing by themselves.

The **judge** (layer 3 of the associations; the registered `project-link-judge`) is such a run with the purpose `judge`:
it is served only the sessions weakly tied to the project (a `candidate` link made by signals, never one a person or a
dispatch settled), each as the title and the core read's `opening` view (the first few lines people typed), or, where
no person typed and the feature's scope reaches the conversation, the program's first prompts cut the same way, never
an agent's reply (`reading._brief`), beside the project's outcome and open tasks.
Its one output kind, `link`, is a ruling on exactly one source it read, written as a `judged` `SourceLink`, which never overrides a person's call or a dispatch. Only sessions whose
people agreed to project learning can be judged, since reading them is a project read. canopy makes no model calls: the
judge is the operator agent's own turn. `manage.py brain_validate_links --how judged` measures its rulings against a
hand-checked list; the plumbing is tested with a rule standing in for the model.

`GET /api/brain/workspaces/{slug}/projects/{handle}/sessions/` lists the sessions tied to a project that the caller may read
(by the same rule as every session read): ids, titles and how each tie was made, never a word of a transcript. It is what a
project history reads instead of re-deriving the selection.

## The brain page (`/w/<ws>/brain`; `frontend/src/pages/BrainPage.tsx`, `apps/brain/state.py`, `api_state.py`)

A workspace's view of the brain, among the health dashboard's views and linked from Settings → Learning (the flat
`/brain` redirects to the active workspace's). Every read is pinned (`/api/w/<ws>/brain/…`) and covers `<ws>` and the
workspaces below it the viewer is in. That scope is ONE function the page, the outputs list and the graph share
(`scope.of_request`, `scope.below`: the read rule every list follows, so an unpinned outputs list never mixes two
organisations); what each shows inside it is still its own rule. Its routes
(`GET /api/brain/state`, `/state/links`, `/state/runs`, `/scorecard`) are the person's own as themselves, or an admin agent's pinned to
a workspace it manages (`actor.of`), and they write nothing (`tests/test_brain_page.py` captures every query). The page holds no copy of a
count. `tests/test_brain_workspace_scope.py` pins each role's slice.

- **Its owners and admins** (`logs.read`, the health dashboard's gate; an ancestor's owner or admin holds it below)
  see the aggregate of the workspaces they hold it in (`state._scoped`, `state._runs`): counts, never a name, and a
  count below `state.SMALL` hidden so a small workspace's few are not named by elimination; link counts only on
  projects they read. They also manage learning there
  (`can_manage`, `perms.BRAIN_MANAGE`, by the management rule): its `system` findings, its targets
  (add, Run now, take away), and the two settings below.
- **A member** sees their own: their classes, their own sources and removals, the links of sessions they read, runs
  about them, and the outputs `outputs.visible_to` already gives them.
- **Why a session is not read** (`GET /api/w/<ws>/brain/why/{session_id}?learner=`, `api_manage.why_not_read`): for a
  session in `<ws>` or below that the viewer is in or reads through legs 1 to 6 (an admin agent: one its own login
  reads), whether a learner may read it now and
  why not, by `eligibility.explain` itself. A reason about a person says "you" or "someone in it", never who.
- **Everyone** sees the learners; its entry and who answers for it only in an organisation one of its operators lives
  in (`registry.shown_to`), and only that organisation's operators (`registry.operators_shown`), the same on
  `/api/brain/capabilities/`, so tenants never meet there. A session is named (id, scrubbed
  title) only if the viewer reads it through legs 1 to 6, never the project leg; a run's read of one they do not, or
  an output's citation of it, is a count (`state.run_page`, `api_admin._cited`). A sub-workspace's owner never sees a
  sibling's or a parent's aggregate, runs or findings; a canopy admin also sees the unscoped runs. The runs list reads
  again while one is open.
- **Tabs.** Findings (`frontend/src/pages/BrainFindings.tsx`). A quote names a source id, mapped to a
  session only through `source_sessions` (sessions the viewer reads, `api_admin._cited`). The decision on a finding is
  done, dismissed, or **ask an operator to fix it** (`apps/brain/fixes.py`): the person's own conversation with
  `fixes.fixer`, never an agent of another organisation since the brief carries what the run read, the plan shown
  before it starts. "Setup and audit" (`?tab=setup`) holds the **learner scorecard** (the `scorecard` module
  docstring): counts over the findings the viewer may read (`outputs.visible_to`), never wider.

## Brain by level (`apps/brain/levels.py`, `api_levels.py`)

"By level" (`?tab=levels`, `frontend/src/pages/BrainLevels.tsx`) answers, for learning's managers, whether anything
learns at each level and how well: system (the `system` and `aggregate` learners), each workspace, each project target,
the agents and repos system findings name (`body.fix_belongs`, folded by `levels.agent_of` and `levels.repo_of`; an odd
name is `other`; a finding of a target aimed at one agent is that agent's), the per-person learners with their person
targets, and teams: projects first, a row per project target of the `team-learning` learner (`levels.TEAM`, a `project`
learner with purpose `team`: how a project's people and agents work together), never also a project row. Named canopy
Teams are not learned about yet. `GET /api/w/<ws>/brain/levels` is gated like the consent list
(`actor.of`, `Actor.may_manage` at the pin); its scope is the pin and the workspaces below it the caller manages, decided
before anything is counted, and outputs are only those `outputs.visible_to` gives the caller, so a sub-workspace's owner
counts only their subtree and system findings count only through the system leg. Per row: its learners (on or off,
targets, operators), coverage (sessions read by runs in the window, the people in them and the effective number, how
many agreed to the class; people under `state.SMALL` are null), output, the loop (first decisions and fixes from
Brain's record, open now and past `levels.STALE_DAYS`, median days to decide and to fix) and quality (predictions,
audit precision). A row where nothing learns says why in words (`levels.GAP_OFF` and the other `GAP_*`), never as
zeros. A fixed handful of grouped reads answers it whatever the number of workspaces or agents
(`tests/test_brain_levels.py`).

## What canopy knows: the knowledge graph (`apps/brain/knowledge/`, `api_knowledge.py`)

Every finding, practice, pattern and risk, and every project's record, is also a set of typed, bitemporal facts with
provenance (`KnowledgeEntity`, `KnowledgeAssertion`, `KnowledgeEvidence`), kept in step on each change and read by the
rule of each fact's evidence (`outputs.visible_to`, `project_read_q`). It holds no words; a learning run may not read
it. See `docs/architecture/brain-knowledge-graph.md`.

## Managing a workspace's learning (`apps/brain/api_manage.py`, `learning_reads.py`)

- **"Learning reads"** (`WorkspaceLearningReads`, `PUT /api/w/<ws>/brain/learning-reads`): on, off, or unset to inherit
  from the nearest ancestor that sets it; a root with none is off. It is a setting like any other: `@gate(..., setting=True)`
  writes one `SettingChange` per change (who, the workspace, its own setting and what was in effect before and after,
  `audit.note_change`), and the page lists the latest (`api_manage.reads_out`) to those who may change it. A change that
  changes nothing records nothing.
- **A learner** (`PATCH /api/w/<ws>/brain/learners/{slug}/`): its operators, whether it is enabled, `entry`, and
  `scope` (only narrowing); where and when it runs is its targets. A workspace sets only its subtree's operators (others
  kept, unseen), and the rest only when all its operators live there
  (`api_manage.whole_learner_refusal`), and only a project or system learner
  (`api_manage.learner_refusal`; a per-person learner is canopy-wide); enabling one
  nobody active answers for makes the person its accountable admin (`registry.update`). Its class, purposes and audience
  (what people agreed to) stay a canopy admin's (`/api/brain/capabilities/`). The built-in project readers are never
  configured here.

## Every reader is placed

Every learner is registered, dark, by `registry.LEARNERS` (migrations `0007`, `0038` and `0042` seed the same rows): it reads nothing until
someone gives it an operator and enables it, and coaching reads through its own leg (§ Coaching is `individual`). `tests/test_message_readers_are_registered.py` lists every server
module that reads a session's transcript rows and why it may (the chat itself, ingest, plumbing, a person sharing their own
session, a notification); a new reader fails it until it is placed (calling the core read
`transcript_read.read` counts), and a learning read belongs in `brain.reading`, which is the one module marked as such. The agent-side readers (`ada:session-review`, `canopy:agent-review`, the
stall classifier, `canopy analyze/improve`, the contributor pages and check-in runs) read through the API, not through a
server module. The fleet's sweep of scheduled and event turns is the `system-learning` learner's workspace target: do
not add a second learner over the same sessions, it would only find the same things twice.

## Adding a learner

What is new decides where it goes. Never add a scheduler, a cursor, a read path or a dedupe of your own: a target's
schedule, `brain_read`, the learned set and `brain_emit`'s fold by key are those, for every learner.

- **New judgment for a lens that exists** (a signal to look for, a sharper "don't emit when", a report shape): edit the
  lens paragraph in the canopy plugin's `brain-learn` skill. A run loads no other skill, so that paragraph is the only
  place a run's judgment lives. An organisation's own review skills (Dimagi: the `review-*` skills of
  `dimagi/canopy-support`) refine its classes for reviews outside a run and for whoever routes a finding. No new
  learner, no code.
- **The same lens somewhere new** (another workspace or a project): `POST /api/brain/targets` (`add_learning_target`),
  with its own schedule and budget. Run now to check it.
- **A new lens** (a new subject, purpose or output kind): a canopy admin registers a `BrainCapability` (`POST
  /api/brain/capabilities/`, or a row in `registry.LEARNERS` for a built-in one; dark until enabled), its audience its
  class's or narrower; then its lens row and paragraph in `brain-learn` (the kinds it emits, each body's shape, what not
  to emit); then its operators and entry (`configure_learner`, or `registry.PRESETS` for a built-in), a target, and Run
  now. The scorecard's precision is how it earns its keep.


## Limits

The `individual` and `memory` learners have no scheduler and take no target (`targets.kind_refusal`); coach and manager
reading of transcripts is the coaching leg, not a brain read. No workspace reads a transcript through the brain until its owners or admins turn "Learning reads" on.

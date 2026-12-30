# Analytics: the fact log, turn usage, and the health/analytics dashboard

## Rule

**Anything worth counting is emitted as a fact through `apps.events.activity.emit`
(or `activity.for_turn`), and analytics reads only `Activity` and `SessionUsage`.** (Usage reads `UsageRecord`.)
Nothing else creates an `Activity` row (`apps/workspaces/tests/test_workspace_health_and_analytics.py::test_activity_has_one_writer`). A new
metric means: add a kind to `activity.KINDS`, emit it where the thing happens, read
it in `apps/events/analytics.py`.

The one other stream is the browser's UI analytics (pages and app opens, § UI
analytics below). It goes to Umami, never to `Activity`, and nothing in
`apps/events` reads it.

## The pieces

- `Activity` (`apps/events/models.py`): an append-only fact with the workspace
  (NOT NULL), who (`actor_kind`: user / agent / contact / runner / system), what
  (`kind`), where (`agent`, `surface`, `ref`) and a small `meta`. It never holds
  content; retention and `prune_events` do not touch it.
- `emit` / `for_turn` (`apps/events/activity.py`): the one writer. A failure is logged
  and swallowed, never undoes the action, and a fact with no workspace is dropped.
- `SessionUsage` (`apps/events/models.py`, `apps/harness/usage.py`): THE token record.
  A session canopy has no record of is dropped, not kept: canopy counts only the
  sessions a person's machine sent it and never reaches down for the others. It has no price: `UsageRecord` does (§ Usage and metering).
- `Event` (`apps/events/models.py`): the OPERATIONAL log (faults, actions). It
  coalesces repeats into a count, so it is never counted from.

## Gotchas in the producers

The kinds are the constants in `activity.py` (with a comment on each); read the
producer by grepping its constant. What the code does not make obvious:

- Every turn fact's `meta` names, when it has them, its `thread` (`session:<uuid>`, or
  `mail:<uuid>` for an email turn whose session could not be made), the `contact` who
  asked and the agent that asked (`by_agent`) — `activity.who_and_where`. Ids only,
  never content.
- `turn.finished` is written by `harness.turn_close.close_turn`, the one terminal
  transition every path goes through. A turn written already cancelled at enqueue
  makes no transition, so only `backfill_activity` writes its `turn.finished`.
  `meta.status`: `failed` and `lost` count as failures; `cancelled` is a stop, never
  one. `ended` is a person's own session (`origin` local) that closed without saying so: its turn is swept
  `lost`, but no machine of canopy's lost work (`activity.outcome_of`).
- `turn.enqueued` and `chat.session.created` come from the rows themselves
  (`harness/signals.py`, post-save receivers), so every creation path counts.
- `coaching.*` facts come from a coach's own scripts through `POST /api/coaching/facts/`
  (`apps/canopy_sessions/api_coaching.py`, whose docstring is the rule): only from the
  per-turn login of a running, unconfined turn of the agent (`turn_asker.serving_turn`),
  with a closed kind, closed words and ids and no field that can hold text; a person
  must have opted into coaching, within what this turn may use (`access.review_grantors`);
  `finding_routed` refuses `person_id`, because a friction pattern has no one in it.
  `actor` is the agent's login, so the person is in `meta` and never counts as
  active. Facts are deduped on `(kind, ref)`. Nothing reads them yet (`TODOS.md`).
- Active people = distinct `actor` with `actor_kind=user` that day. An agent acting with
  its own login is `agent`, not a person, and so is the account at an agent's own address
  that nobody linked to it. A connected system's account is `system`: name it in the
  `ANALYTICS_SERVICE_ACCOUNTS` setting. One rule, `activity._actor_kind`; facts recorded
  before it knew are put right by `activity.reclassify` (History, below).

## Dimensions

Every fact and usage row names an agent (`agent_slug`) or, for work no agent ran,
a repository (`project`, `activity.repo_of`). The analytics tables are one
aggregation (`analytics._breakdown`) over agents, repositories and people.

## Usage and metering

`UsageRecord` (`apps/events/metering.py`) says who spent which tokens: one row per turn, model and UTC day, with
the person (a member, a host site's visitor by the site's own id, or an agent), the site, the conversation and
the price at Anthropic's list rates (`apps/events/pricing.py`). It is what to meter and charge from. The page is
`/w/:ws/usage`, a tab of Health.

- **It works on a subscription.** The counts come from the machines' transcripts, never from a bill, so the price is
  what the same calls cost on the API and never what canopy paid.
- **Written from the same report as `SessionUsage`** (`harness/usage.py::record`), so the two agree
  (`tests/test_usage_metering.py`). The machine splits its report by prompt and model (`usage_scan._segments`), and each
  part belongs to the last turn claimed before it was asked for (a subagent's, to the turn that started it). Spend
  from before a conversation's first turn (a fork's copied history) is nobody's. A runner that sends only days still
  counts, with `precise` false, and a day two people shared is then charged to neither.
- **Only a box that ran the session may report it** (`usage._ran_it`), and an older copy of its transcript changes
  nothing.
- **A record keeps its id and its owner.** It grows while its turn runs, and one that no longer holds goes to zero. A reader
  follows `updated_at` through `next_cursor`, keeps the newest copy of each id, and is right without reading all again.
- **The price is stored** when the record is written. A price change adds a dated list and never edits one. A model
  with no price has a null price and is counted apart (`unpriced_messages`), never guessed.
- **Machines report every 10 minutes**, and a turn whose files are deleted reports before that. The numbers lag by as
  much. canopy enforces no spending limit: whoever charges reads the summary and decides.
- **What it does not hold:** calls Claude Code makes without writing them to its transcript, and an app page's own AI
  calls (`workspace_apps/ai.py` keeps its own log).

| Who reads | Route | Rule |
|---|---|---|
| A workspace admin | `GET /api/workspaces/{slug}/usage` and `/usage/records` | `logs.read`, tree-wide |
| A host site, its own visitors only | `POST /api/sites/usage` and `/records` | signed with the site's key ([host-sites.md](host-sites.md)) |

## Network

`analytics.network` (`GET /api/workspaces/{slug}/network`, page `/w/:ws/network`, a tab of
Health) draws who works with whom from `turn.enqueued` facts alone: each thread links to
whoever wrote in it — a person (`actor_kind=user`, even when they wrote by email), else
the contact, else the asking agent — and to the agent that answered it. A turn in no
thread (a schedule, a bare API dispatch) is not drawn. At most `MAX_THREADS` threads,
busiest first. A chat's title is shown, and the thread opens, only where
`canopy_sessions.access.visible_session_q` lets the viewer read it.

A contact canopy can name is drawn as who it is (`analytics._contacts_who_are_known`):
an agent when its address is an agent's, else a person when the contact is linked to an
account or its address is exactly one account's verified email. Writing to an agent of
a workspace you are not a member of is recorded as a contact, which is right for
access, but it is still that person or agent. The side panel is computed client-side
from the graph the page holds (`networkGraph.profile`).

## Relations (the 3-D view)

The network page's default view is the relations graph (`apps/brain/graph.py::build`,
`GET /api/workspaces/{slug}/graph`, any member; the threads view above is its 2-D toggle, admins only).
It draws typed nodes (`graph.NODE_TYPES`) and typed edges (`graph.EDGE_KINDS`), each with a weight and a
time, and invents no access: every node and edge is one the viewer already sees on another surface, by
that surface's rule.

- **Sessions are the viewer's legs 1 to 6** (`access.readable_sessions(brain=False)`). The graph is not
  a leg-7 surface ([brain.md](brain.md) § Reading as a project's reader), so a person who reads a session
  only through a project sees the project and not the session.
- **A sealed session** (`brain.participants.sealed_reason`: sensitive, a contact's, words deleted) is
  drawn as the threads view draws a thread: its node, who is in it, the agent that ran it, and nothing the
  brain derives (no project tie, proposal or lineage). A sensitive one never shows its title. A contact is
  never a node.
- **Projects and tasks** ask `project_read_q` / `task_read_q`. A project tie (`SourceLink`) shows its tier,
  layer and evidence; `rejected` only when it is the viewer's own call, as `list_project_sessions` hides it.
- **Replay** shows the graph as it grew over the window. A node or tie carries `first`, when it began, where a row
  says so (a session, a task, an output, a turn, a membership); `relationGraph.ts::timeline` gives everything else its
  moment: a person, an agent or a project appears with its first tie, and a tie never before both its ends. The graph
  is read and laid out once, and the replay only hides what was not there yet, so nothing moves.
- **Reporting lines** only for a person as themselves (`acting_person.refusal`), never through MCP, and as
  `list_reporting` shows them: an owner every line of the workspaces they own, anyone else the lines they
  are in. **Coaching**: the program (`list_coaches`) to any member; who a coach reads from the coach's
  roster (`access.review_grantors`) and the viewer's own opt-in. **Outputs** by `outputs.visible_to`, their
  lineage only to sessions already drawn.
- **`include=proposed`** adds what `associate.propose_many` computes (the batched `propose`, held equal by
  `tests/test_brain_graph.py`), only where it would change a stored tie (`associate.outranks`), over the
  drawn sessions the associator may look at (`associate.may_look`), marked `proposed`; person-only (`person.the_person`)
  and writes nothing (the test captures every query).
- **One place reads the brain's rows**: `graph.brain_reads` (participants, ties, reporting lines, outputs and their
  lineage), given a `source` (`graph.LIVE`, the tables, is the only one). Nothing else in the module reads a brain table
  (`test_every_brain_read_goes_through_the_one_sourced_function`).
- **Bounded.** A window of at most `graph.MAX_DAYS`, `MAX_SESSIONS` / `MAX_PROJECTS` / `MAX_OUTPUTS`, with
  `notes` naming what a cap left out; one query per kind of thing whatever the number of sessions
  (`test_the_cost_does_not_grow_with_the_sessions`).

The page (`pages/health/RelationsView.tsx`) filters, searches and builds the side panel client-side
(`relationGraph.ts`); the 3-D canvas (`RelationsCanvas3D.tsx`, three.js through `3d-force-graph`) is a lazy
chunk no other page loads, and a browser without WebGL gets the same connections as a table.

## Shipping a change to the shared transcript core

`packages/canopy_transcript` (and `canopy_cron`, `runner/canopy_acp`) run on the boxes.
They must stay in the runner code-sha paths, so a change marks every box stale and the
auto-updater ships it after the next deploy: `provenance.CODE_PATHS` and the installers
(laptop runner; `tests/test_runner_code_paths.py` keeps them equal), and
`runner/ec2/update_runner.sh` (cloud runner), plus `.github/workflows/deploy-labs.yml`.

## History

`manage.py backfill_activity [--days 365] [--no-usage]`
(`apps/mcp/management/commands/backfill_activity.py`) seeds facts from turns, sessions,
setting changes and MCP calls, and usage from transcripts retention has not purged yet.
Idempotent on (kind, ref) — the same refs the live producers write — so it is safe to
run after deploy and again later.

## Health

`apps/agents/health.py` composes existing answers — never a second opinion: each
agent's steps are `setup.setup_steps`, its vault state is
`vault_health.vault_health` (also what the checklist's vault step reads).

It asks every (runner, agent) pair which machines may open each vault, so it reads
the fleet once: `device_keys.serving_facts(agents)` is passed down through
`vault_health`, `setup_steps` and `keys_for_agent`, so more runners cost no more
queries (`test_health_reads_the_fleet_once_…`); each agent still costs a fixed few
dozen queries for its own checklist steps.

Because of that per-agent cost the page never waits for every checklist: it reads
`/health?setup=false` (the table, with `steps`, `vault`, `left` and the totals
counted from them null), then `/health/setup?agents=…` (`health.setup_of`, at most
`HEALTH_SETUP_MAX` slugs, in `api_workspace_health.py`) in batches
(`pages/health/useAgentSetup.ts`), each row filling as its read lands. A plain
`/health` still answers everything in one read, for MCP callers.

## UI analytics (Umami)

The fact log above covers turns, chats and settings, and `EngagementEvent` "viewed"
covers only projects and huddles. Neither shows how people move through the web
app: which pages they open, which workspace apps they use, and where they stop.
For that, the browser sends page views and two app events to **canopy-web's own
website on the self-hosted Umami** (`labs.connect.dimagi.com/umami`). Umami is
run by connect-labs, as the stack in its infra/labs-audit-analytics.yml, with
the upgrade runbook in its infra README under "Upgrading Umami". This is a
separate store from `Activity`, and canopy never reads it back.

**Code:** `frontend/src/lib/uiAnalytics.ts` (the only place that decides what leaves
the browser). `main.tsx` passes it the router (`trackRouter`), `AuthProvider`
switches it on (`configureUiAnalytics`), and `workspaceApps/AppFrame.tsx` sends the
app events. Tests: `lib/uiAnalytics.test.ts` and `tests/test_ui_analytics.py`.

**What is sent**, as an Umami `event` beacon `POST`ed to `<host>/api/send`:
- **Page view, for each navigation.** `url` is the matched route **template**,
  e.g. `/w/{workspace}/sessions/{id}` or `/w/{workspace}/apps/{appKey}/{page}`.
  Every route parameter is templated, including the workspace. An optional
  segment that is absent is dropped. A page the router does not match is sent
  as `/{unmatched}`. A change to the query string alone, such as an app writing
  its params into the URL, does not count as a page view. Only the route a
  navigation **settles** on counts: a route left within `SETTLE_MS` (1 s) is a
  client-side redirect hop, so its view is held and replaced by the next one,
  which keeps its referrer. A held view is sent when the page is hidden or
  closed. Someone who clicks through two pages in under a second counts once.
  A route that only redirects carries `handle: REDIRECT` in `router.tsx` and is
  never a view, however long its redirect waits (TenantRedirect waits for the
  workspace list). It passes its referrer on to the page it lands on. Mark every
  new redirect-only route with that handle.
- **`app-open`** `{workspace, app, surface}`: the first page of an app that a
  given frame shows.
- **`app-page`** `{workspace, app, page, surface}`: every app page the frame
  shows. `surface` is `member`, `preview`, `public`, `link`, `extension` (the
  browser extension's panel) or `embed` (a host site).
- **Who:** `id` is the canopy user id (`/api/me/`'s `user_id`). Umami stores it as
  the session's distinct id.
- **Referrer:** for the first page view, another site's origin only
  (`https://mail.google.com/`). A canopy referrer is never sent. Each later page
  view carries the previous page's template.
- Also the hostname, browser language and screen size. Umami derives the browser,
  OS, device and country from the request.

**What is never sent:** the raw path, the query string, the hash, the page title,
an email or a name, an app's page params or data, or anything a person typed.
No Umami script runs on canopy's origin. The module `fetch`es the beacon itself
with `credentials: 'omit'`, so the analytics host can never run code inside
canopy. No session replay and no heatmaps (no Umami recorder).

**Apps are reported by the parent.** A workspace app runs in the opaque-origin
sandbox (`connect-src 'none'`; see workspace-apps.md), and there is no tracker
inside it. `AppFrame` is the one component that draws an app page on every
surface, the extension panel included. It reports the page it shows.

**Signed-out visitors are not tracked.** Analytics switches on only from
`/api/me/`. A public app page or a share link opened without a session sends
nothing.

**CSP:** canopy's SPA sends no `Content-Security-Policy` beyond `frame-ancestors`
on the extension panel. There is no `script-src`/`connect-src` to widen, and no
script is loaded from Umami. If a CSP is added to the shell, its `connect-src`
must name the Umami origin. The dynamic-view frame's `connect-src 'none'` stays
as it is.

**Turning it off:** set `UMAMI_HOST_URL` or `UMAMI_WEBSITE_ID` to empty (prod:
the `Environment` block in `deploy/aws/canopy-web.cfn.yaml`) and deploy.
`/api/me/` then returns `ui_analytics: null`, and the browser drops its queue
and sends nothing.

**Reading it:** sign in to Umami through labs (`/labs/admin/analytics/umami/`) and
open the `canopy-web` website. The Pages report lists templates. Events lists
`app-open`/`app-page`, broken down by their properties. Sessions are keyed by
canopy user id. A user id maps to a person in canopy's admin.

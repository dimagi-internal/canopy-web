# Canopy Web

Collaborative web workspace for the canopy agent ecosystem — first-class AI agents, demo-driven development (DDD), walkthroughs, and shareouts.

> **How to write this file.** Loaded into every session: current state only, and only what the code cannot say. Each entry is one rule plus its pointer in ≤ 2 lines; detail goes in `docs/architecture/<topic>.md` (index below), history (dates, PR numbers, "used to / replaced") in the PR description.
> Anything derivable (routes, fields, defaults, enum values, counts) is a pointer to the code, the OpenAPI schema or `--help`. `tests/test_claude_md_budget.py` fails on size, a long entry, a date or a PR reference; `tests/test_docs_evidence.py` fails on a cited path, symbol, route or setting that does not resolve (exceptions, with reasons: `.docs-ignore`).

## Architecture

- **Backend:** Django 6 ASGI + uvicorn, Django Ninja 1.x + Pydantic v2, PostgreSQL (shared labs RDS, `canopy_web` DB). OpenAPI 3.1 at `/api/openapi.json` (Scalar `/api/docs/`, Redoc `/api/redoc/`); errors are RFC 7807 `application/problem+json`; the SPA's types are generated into `frontend/src/api/generated.ts` (`openapi-fetch`).
- **Frontend:** React 19 + Vite + Tailwind CSS 4 + shadcn/ui; shared kit in `frontend/packages/canopy-ui`.
- **AI:** every agent turn, chat reply and review runs on a **runner**, in an agent CLI (`apps/harness/clis.py`) under that box's login. canopy-web's own model calls are only memory's embeddings and app pages' `canopy.ai.complete` → `docs/architecture/app-ai.md`. An authorized host site's plain Claude calls run on runners too, with no agent → `site-claude.md`.
- **MCP:** `apps/mcp/` (FastMCP at `/api/mcp/`, `config/asgi.py`) exposes every REST route as a tool, run in-process as the caller → `docs/architecture/mcp-surface.md`. Project toolboxes go through the fixed gateway `/api/mcp/projects/` (`apps/mcp/project_gateway.py`); never wire a project's own server into a plugin → `docs/architecture/work.md`.
- **Framework/product boundary:** framework apps never import product apps. A new app is tiered in `ARCHITECTURE.md` and `tests/test_architecture_boundary.py`; inside the framework, imports point only down (kit → core → features), upward ones a shrink-only ratchet in `tests/test_layered_app_imports.py` → `ARCHITECTURE.md` § Layers inside the framework.
- **Deployment:** one container (Django serves SPA + API + MCP) on AWS ECS Fargate in the labs account, at `https://canopy.dimagi.com/`. Merging does NOT deploy; CloudFormation owns the task def and service (never `ecs update-service` by hand); a post-deploy watch rolls a bad release back → `docs/architecture/deploy.md` § Deploying.
- **Merge and deploy are one decision, yours: whoever merges deploys at once**, without asking, and checks about 5 minutes later that it is live and `list_product_problems` (`canopy`, `since_release=<commit>`) shows nothing new. Only infrastructure and new or wider access need the owner's yes, once, before the merge → `docs/architecture/deploy.md` § Deploying.
- The old address `labs.connect.dimagi.com/canopy/` still serves machine traffic (API, WS, OAuth, health) and 302s browser pages to canopy.dimagi.com — don't turn machine paths into redirects; docs name the new address (`tests/test_old_address_in_docs.py`).
- **IAM:** the deploy role trusts the IMMUTABLE OIDC subject `repo:dimagi-internal@272902307/canopy-web@1193139337:ref:refs/heads/main` (name-based silently fails); never attach `SecretsManagerReadWrite` to the shared task-execution role → `docs/architecture/deploy.md` § AWS IAM.

## Development

Backend uses [`uv`](https://docs.astral.sh/uv/) (`uv.lock` is committed).

```bash
cp .env.example .env
uv sync --extra dev
uv run python manage.py migrate
uv run python manage.py runserver
cd frontend && npm install && npm run dev      # frontend
uv run honcho start -f Procfile.dev            # both
docker compose up                              # backend + frontend + Postgres

gh workflow run "Deploy to Labs (AWS)" --ref main -f reason="<what ships>" -f session="<who is deploying>"  # deploy (main only; both inputs required)
#   ...add -f skip_migrations=true only in an EMERGENCY
```

## Migrations

- **Write them the obvious way**; the deploy holds back a pure drop until after rollout, and PR CI's `check_migration_rollout` fails what it cannot hold (renames, raw SQL drops of what models read, a drop sharing its tail with an addition), naming the fix; `# rollout-safe: <why>` waives it → `docs/architecture/deploy.md` § Writing a migration.
- **Each app's `migrations/max_migration.txt` names its latest migration** (`makemigrations` keeps it; the system check fails a stale one), so two branches adding the same next number conflict at rebase: run `manage.py rebase_migration <app>` → `docs/architecture/deploy.md` § Writing a migration.
- **A `RunPython` that deletes or updates rows other tables reference gets its own migration, ahead of any schema change to those tables** (Postgres refuses the ALTER: "pending trigger events"; CI's empty DB never sees it) → `docs/architecture/deploy.md` § Writing a migration.
- **A data migration's test lives until its migration deploys**, then a later PR deletes it; `tests/test_migrations_apply.py` stays → `docs/architecture/deploy.md` § Writing a migration.

## Testing and shipping

```bash
uv run --extra dev pytest -n 4 tests/test_agents.py     # the files you touched; also in runner/, packages/, sdk/, one part a run
uv run --extra dev python scripts/ci_local.py           # before the first push: lists what its checks and the queue will run, in parts; add a number to run one
uv run --extra dev python scripts/guards.py             # the structural guards, once before a PR (busy machine: --part 1/4 … 4/4, in turn)
scripts/test_postgres.sh tests/test_x.py -n 2   # on PostgreSQL with pgvector, as CI (Linux; the first run builds it); --stop
uv run --extra dev pytest --migrations -m needs_migrations <file>  # only a test that walks the migrations
cd frontend && npm run typecheck                 # as CI, tests included; npm run build bundles too
uv run --extra dev python scripts/gen_api_types.py   # regenerate TS types, no server needed
```

- **`--nomigrations` is the default** (addopts); a `needs_migrations` test is skipped without `--migrations`. Leave the whole suite to CI, which splits it across machines.
- **Changed an `apps/**/schemas.py` or `api.py` — a route docstring included (it is the OpenAPI description) — regenerate and commit `generated.ts`**; the required `Backend tests` check fails on a stale one. Maintainer rationale goes in `#` comments.
- **Frontend tests (vitest, Node 22 or later):** wait for what the person sees, never only a mock call; poll with fake timers; shared helpers in `frontend/src/testing/`; check new interaction tests under `VITEST_SLOW_MOCKS_MS=300` → `docs/architecture/testing.md` § Frontend tests.
- **Every PR: `gh pr merge <n> --auto`, with NO strategy flag** (the merge queue owns it; `--squash` leaves auto-merge unarmed). Confirm with `gh pr view <n> --json autoMergeRequest`.
- **A queue failure ejects the PR and disarms auto-merge** (checks green, `autoMergeRequest: null`): read `gh run view <queue-run> --log-failed`, then re-arm with `gh pr merge <n> --auto` → `docs/architecture/deploy.md` § CI and merging.
- **The browser suite (queue only; the required `Backend tests` gate waits for it) retries a failed test once: a flaky test never blocks, one failing every attempt does.** Flakes become `flaky-test` issues; `@quarantine` parks one while it is fixed → `docs/architecture/testing.md` § Browser suite.
- **Confirm what deployed** — deploys aren't ordered by commit: `gh run list --workflow="Deploy to Labs (AWS)" --limit 3 --json headSha,conclusion`, then check the feature is live → `docs/architecture/deploy.md`.
- **This repo is public: no customer, partner or person names, no PII and no secrets in commits, branch names, PR titles or bodies** (GitHub keeps every edit of a PR's text). Describe a security fix's bug class, never a working exploit.
- **Bump the version when you change published package source** (`frontend/packages/{canopy-ui,canopy-client}/src`, `sdk/python/src`; a required check fails without it, merging publishes). Never scope the npm names (`@canopy` is someone else's) → `docs/architecture/embedding-internals.md`.

## Key URLs

Every page, what it is for and how it behaves: **`docs/architecture/pages.md`**. Routes: `frontend/src/router.tsx` (SPA), `config/urls.py` (server).

- **Tenant data lives under `/w/:workspace/`**; any route outside `/w/` carries its reason (`flat` on its descriptor, or `NOT_PAGES` for a redirect), checked by `frontend/src/routeTenancy.test.ts`.
- **One URL per artifact, nothing forwarded** except `/w/<ws>/review/<id>` (to its storyboard); flat artifact paths are a plain 404 (`config/views.py::flat_artifact_gone`). Build links with `scoped_path` / `useScopedPath` → `docs/architecture/pages.md`.
- **One registry of pages: `frontend/src/guide/surfaces.ts`.** A new page needs a descriptor there (where it lives, and in one sentence when to open it, `guide/surfaces.test.ts`) → `docs/architecture/pages.md` § Rules for every page.
- **The shape:** `/w/:workspace/…` is the tenant shell (a project's ONE page is `projects/:handle`; an idea is a task); token-public pages under `/w/` are the only ones anonymous visitors reach (`apps/common/middleware.py::_SCOPED_VIEWER`); root holds the public site (`site/`), `/app`, `/home`, `/supervisor`, `/ide`, account settings and pre-tenant pages → `docs/architecture/pages.md`.
- `/api/` is REST (`/api/docs/`), plus `/admin/` and `/health/`. Bare Django views (session, cookie, redirect, Range streaming, OAuth, embed) are matched in `config/urls.py` before the Ninja catch-all.

## API

Gates, refusals and invariants by area: **`docs/architecture/api-surface.md`** (index of the `api-*.md` docs); machine-readable: `/api/openapi.json`.

- All routes are Django Ninja on the one `NinjaAPI` in `apps/api/api.py`; models in `apps/<app>/schemas.py`, routes in `apps/<app>/api.py`.
- The canonical tenant URL is `/api/w/{ws}/…` (`apps/api/tenancy.py::WorkspaceResolveMiddleware`); a flat `/api/…` list spans the caller's workspaces only within one tenant tree, else 422 `workspace-required` → `docs/architecture/roles.md` § A read that names no workspace stays inside one organisation.
- **A page about the person (Home, Supervisor, `/ide`) reads a user-level `/api/me/<list>/`**, run once per organisation (`wsvc.each_organisation`), never a client loop over pins → `docs/architecture/roles.md` § A user-level view.

## Invariants

Each is enforced or load-bearing across the codebase; the pointer says where.

**Tenancy and identity**
- **Never a NULL-means-allow tenant.** `Agent.workspace` is NOT NULL; never `if row.workspace_id and <check>` — a row with no workspace is visible to nobody → `docs/architecture/tenancy.md`
- **One workspace authorizer:** only `apps/workspaces/services.py` decides membership (`member_role`/`is_member`/`membership`); a `WorkspaceMembership` read by workspace AND user elsewhere fails CI (`# authz-exempt: why`) → `tests/test_workspace_authorizer_is_sole_gate.py`
- **A team is closed on every side:** only its members see it, nothing crosses its edge, and a tree walk leaves it out unless it says `teams=True` (listed in `tests/test_team_tree_walks.py`) → `docs/architecture/teams.md`, `tests/test_teams_never_leak.py`
- **An app member is outside the workspace to every reader that does not opt in** (`include_guests=True`; shown as `app_member`, stored as `guest`) → `docs/architecture/access.md` § App members, `tests/test_app_members_never_leak.py`
- **Only `services._grant`, `ensure_member` and workspace creation create a `WorkspaceMembership`** — never as a side effect of a read or write → `tests/test_no_implicit_enrolment.py`
- **A write names its workspace:** creates resolve via `wsvc.creation_workspace` (else 422 `creation_refusal`) and still check `CONTENT_WRITE`; links via `links.scoped_url`, never `build_absolute_uri` → `tests/test_nothing_outside_a_workspace.py`
- **Two principals, two types.** A contact (`ContactToken`) reaches only `/api/contact/`; recording one grants nothing; a site speaks for someone only by signed assertion, never shared secret plus email → `docs/architecture/tenancy.md` § Two principals: users and contacts, `tests/test_contact_surface_is_bounded.py`
- **A sensitive conversation's words are sealed to its people; canopy-web cannot decrypt them** (the key is wrapped only to each person's vault key, `canopy_sessions.conversation_keys`). Never add a server-side decrypt; ciphertext leaves only through `harness.sensitivity.reads_content` → `docs/architecture/tenancy-sensitive-conversations.md` § Sensitive conversations, `tests/test_sealed_words_have_one_gate.py`
- **`Agent.slug` is globally unique** (it is the Slack slash command). **Uploaded HTML is never `allow-same-origin`.** → `docs/architecture/tenancy.md`
- **Rolling sessions:** every request writes the session, so a view catching `IntegrityError` needs its own `transaction.atomic()` savepoint → `docs/architecture/tenancy-session-access-and-retention.md` § Rolling sessions

**Access**
- **Nothing outside `apps/workspaces/` names a role:** gate with `perms.can(user, ws, perms.X)`; every route declares `@gate(...)` directly above its `def` (`apps/api/route_gates.py`); a PR that changes an access rule carries a review of it (`scripts/access_review.py`) → `docs/architecture/roles.md`, `tests/test_every_route_declares_its_gate.py`
- **One rule decides what a person may make an agent do: `apps/agents/turn_context.resolve_turn_context`**; never a second predicate. Nobody gets in by workspace membership alone → `docs/architecture/access.md`, `tests/test_access_matrix.py`
- **Agent roles:** who holds one is the access list (`apps/agents/grants.py`) plus workspace default lines; owner and admin are fixed (`apps/agents/roles.py`). Never branch on a role's name (`permissions` is the contract); a role never holds `admin`/`own`; an address-only line never drives the agent; roles change only via `roleadmin` → `docs/architecture/access-agent-roles-and-access-list.md` § Configurable roles
- **Read mode is the default confined profile for `read`, on every agent** (`published_profiles.default_read_profile`, pinned by `tests/test_default_read_profile.py`; an agent's own read mode replaces it whole). An agent's session reads in a turn bind to its verified asker (`review_grantors`; no asker, no reads) → `docs/architecture/access.md`, `tests/test_agent_session_reads_bind_to_the_asker.py`
- **Every turn refusal is one `apps/agents/refusals.Code` from its one builder**; never hand-write a refused turn's note or a 403 about who is asking. **A queued turn is resolved again at its claim** (`turn_context.at_claim`); a refused turn has an empty stamp, so ask `was_refused` before `of_turn` → `docs/architecture/access-turn-context.md` § Refusals, § Two moments
- **Person-facing text never says `door`, `ask` (as read mode) or `capability` (as the agent concept)**; the words people read → `docs/ui-vocabulary.md`, `tests/test_turn_context_words.py`, `frontend/src/turnContextWords.advisory.test.ts`
- **A view judging many (person, workspace/agent) pairs reads the facts once** (`perms.slugs_with`, `wsvc.member_roles_of`, `access.Standings`), never the rule per pair in a loop → `docs/architecture/roles.md` § A view that judges many pairs reads once, `tests/test_bulk_authz_parity.py`
- **A turn's caller token reads as its asker only as far as the agent is in it** (`access.turn_reach`). **A one-session review's chat runs in the `session_review` profile for everyone, owner included** (`turn_context._review_rule`): no login, no Bash, only `read_asked_session`, never published or forked → `docs/architecture/access-sessions-and-people.md` § Asking a coach to review one session
- **An agent acts as itself (own or delegated credentials) or as you only under an act-as-you permission.** A delegated credential is sealed per `credentials/accounts.py`, never under the vault key; no turn inherits the box's token; an agent's login is the account at its own email → `docs/architecture/access.md` § Whose authority an agent acts with
- **An agent turn's caller token only reads**, except its asker's open page, its agent task's result, an app entry's `app_act` / `app_tasks_act` (that app's declared actions, as the verified asker, `apps/mcp/tools/app.py`) and a confined email turn's reply on its own thread (`apps/mail/caller_thread.py`) → `docs/architecture/access-confinement-and-act-as.md`
- **A project's vault opens to the project's people, never its agents' access lists** (member agents get its secrets only in their turns; a machine still needs its owner to be a member); only its lead, an admin on it or a workspace owner changes the list, never an agent's login → `docs/architecture/work.md` § A project's people
- **A token from canopy's own OAuth flow is sealed to its owner** (`apps/connections/`): machines the owner's signed grant allows refresh it, under a lease. canopy-web opens one only while the owner's switch is on (`Connection.server_use`); it holds a token under its own key only for a temporary lend (`temporary.py`) → `docs/architecture/vault-connections.md` § OAuth connections are sealed to their owner
- **A `HostGrant` works only once confirmed with a passkey**, 30 minutes from that touch, never extended by a re-mint; readers go through `host_grants.live`/`lookup` or `host_gateway.context_for_grant`. A contact never holds one; the one exception is an agent's test key (`login_test_key.py`) → `docs/architecture/embedding-internals.md` § Act-as-you permissions, `tests/test_act_as_you_needs_a_passkey.py`
- **On canopy-web, an agent acts as you only under an `ActAsGrant`**: for its turn's verified asker (never one it names), passkey-approved, 30 minutes, dead with its conversation; its token reaches nothing in `act_as.EXCLUDED_*` (`act_as.route_refusal`); a bound grant does only its actions → `docs/architecture/access-confinement-and-act-as.md` § Acting as the person on canopy-web, `tests/test_act_as_you_on_canopy.py`
- **One chat-session ACL:** every entry point (REST, socket, MCP, Slack, push…) asks `apps/canopy_sessions/access.py`; opening a chat is never a grant → `tests/test_session_acl.py`
- **No workspace role reads a member's sessions; learning mode does**: a person in it (`CoachingOptIn`) is read by their coaches, the session workspace's owners and admins and the agent's admins — read-only, never a sensitive one, never a pull (`access._learning_mode_q`) → `docs/architecture/access-sessions-and-people.md` § Learning mode, `tests/test_learning_mode.py`
- **Two ways to sign in (Google, email + password), one admission gate, and a password is never enough**: a password session reaches only second-factor enrolment until it has one (`apps/common/mfa_enforcement.py`); one passkey list (`apps/passkeys`), never a first factor, allauth's `webauthn` stays off; a password account only from a live invite → `docs/architecture/tenancy.md` § Users
- **An allowlisted-domain address never uses a password** (no account, set, sign-in or reset; an old password session is signed out), so disabling its Google account locks it out (`auth_domains.must_sign_in_with_google`; off only without Google sign-in) → `docs/architecture/tenancy.md` § Users
- **A browser action that reveals or changes a secret needs a passkey step-up** (`require_recent_step_up`; the SPA's client prompts and retries), declared `@gate(..., step_up=True)` or `step_up="<why not>"`; a token never steps up, so decide per route whether it is refused or allowed → `docs/architecture/api-connections-and-tokens.md` § Passkeys
- **A personal project is read only by its lead and its agents' logins** (`project_read_q` / `may_read_project`, ANDed with the tenant scope; no role bypasses it; unreadable is 404); a query over `AgentProject` or board `AgentTask` asks the rule or says why not → `docs/architecture/work.md` § Personal projects, `tests/test_personal_project_never_leaks.py`
- **MCP is the REST API.** A new route is a tool automatically; secure it in the route, never by excluding it from MCP → `docs/architecture/mcp-surface.md`
- **Every analytics fact goes through `apps.events.activity.emit`**; analytics reads only `Activity` + `SessionUsage`, never tables retention purges → `docs/architecture/analytics.md`
- **Every settings change is audited by one plumbing:** a write route's `@gate` says `setting=True` or `kind=`; never a per-route audit (`audit.note_change` for before/after) → `docs/architecture/settings-audit.md`

**Runners**
- **Canopy is opt-in per repo (`ProjectOptIn`)**: a box's repos are `Runner.project_names()`, never `capabilities["projects"]`; repo work asks `Runner.offers_project_in(repo, workspace)` (unassigned repos are the box's home workspace's; enrolling a box in a tree carries no repo there) → `docs/architecture/runners.md` § Opted-in projects
- **A turn's agent CLI is decided by `apps/harness/clis.py`** (`choose`, asked above the pin by claim, coverage and `turn_reach`); a caller's turn runs only on a CLI the box confines; a conversation never changes CLI → `docs/architecture/runner-routing.md` § Which CLI runs a turn
- **A runner serves its OWNER's workspaces, never `Runner.workspace`** (`routing.runner_tenant_slugs`; NULL owner fails closed) → `docs/architecture/runners.md`, `tests/test_claim_schedule_parity.py`
- **A cloud runner serves one workspace tree, or one agent** (laptops may span trees); an agent's runner runs only its agent, which runs on no other runner of its `machine_id` (`routing.serves_refusal`) → `docs/architecture/runners.md` § Several runners on one machine, `tests/test_runners_on_one_machine.py`
- **A box runs an agent only if its owner is one of the agent's admins** (`agents.services.runner_may_hold_agent`, asked by claim, credential resolve, GitHub token, pins and routing writes) → `docs/architecture/runners.md` § Which agents a box may hold
- **No box holds a GitHub token:** a turn gets its agent owner's delegation per turn, no shared fallback (409; never for a confined turn); the one use outside a turn is the clone refresh (`cloud_runner._clone_refresh_env`), never on a sensitive-data box or in a turn's env → `docs/architecture/runner-credentials.md` § The GitHub identity a turn gets
- **A runner signs in as itself, never with a person's PAT** (device key → `RunnerAccessToken`, `apps/harness/runner_auth.py`); a cloud box pairs by invitation its creator approves behind a passkey. Don't widen it past the runner protocol or hand it to a turn → `docs/architecture/runner-credentials.md` § How a runner signs in, `tests/test_keyless_runner_auth.py`
- **A WS control frame is a doorbell, never a mechanism:** anything a runner must do gets a durable row it drains on its poll tick → `docs/architecture/blocked-agent-menus.md`

**Chat**
- **Turn status is derived once, server-side** (`apps/harness/turn_status.py`); a new socket frame needs a passthrough in `apps/canopy_sessions/agui.py` or it is dropped → `docs/architecture/chat-sessions.md`
- **Every session transition is one `session.*` event** (`apps/canopy_sessions/lifecycle.py`): a `save()` and every `SessionParticipant` row are observed; a queryset `update()` calls `lifecycle.record_many`. Ids only → `docs/architecture/chat-sessions.md` § A session's lifecycle is in the event log
- **A session's deleted words stay deleted:** every writer honours `Session.content_deleted_at`; only its person deletes (`access.owns_words`); new content tables go in `tests/test_session_content_deletion.py` → `docs/architecture/tenancy-session-access-and-retention.md` § Deleting your own session's content
- **An agent chat's worktree project is `Session.emdash_project`, not `Session.project`** → `docs/architecture/chat-sessions-recording-and-transfer.md` § A session's worktree project is not its `project`

**Frontend**
- **Design tokens only: no raw Tailwind palette literals (`stone-*`, `red-*`, …) and no `dark:` variants** → `docs/architecture/frontend.md`
- APP UI: dense, readable, tables not cards.

## Where to read before touching…

Topic docs state current behaviour, and only what the code cannot say. Read the doc for a subject before changing it.

- **Access** — the glossary, the one rule, whose authority an agent acts with, triggers, turn mode → `docs/architecture/access.md` (indexes the other `access-*.md`); the Turn Context and refusals → `access-turn-context.md`; agent roles, access list, read mode and host sites → `access-agent-roles-and-access-list.md`; enforcement → `roles.md`
- Direct use and admission → `docs/architecture/access-direct-use-and-admission.md`; confinement and act-as-you → `access-confinement-and-act-as.md`; who sees or is in a session, the people brain → `access-sessions-and-people.md`
- Host sites and app entries → `docs/architecture/host-sites.md`; a site as system of record → `host-systems-of-record.md`; server-to-server relay → `host-relay.md`
- **HCP** (`apps/contacts/hcp/`): read `docs/architecture/hcp-service.md` and `hcp-conformance.md` first. A grant is only the person's act; `HCP_SERVICE_AUDIENCE` is read only in `hcp_oauth.audience()`; discovery claims `HCP-v1-Core`, never Interop. Pinned by `tests/test_hcp_docs_evidence.py`, `tests/test_hcp_oauth_security.py`
- Tenancy, principals, users and contacts → `docs/architecture/tenancy.md`; session ACL, artifacts, retention, deletion → `tenancy-session-access-and-retention.md`; sensitive conversations → `tenancy-sensitive-conversations.md`
- Vaults → `docs/architecture/vault.md`; who gets a copy of a key, and how → `vault-key-grants.md`; OAuth connections → `vault-connections.md`; how their tokens stay sealed → `vault-connections-sealing.md`; algorithms, keys, rotation campaigns → `vault-crypto.md`
- One turn from queued to finished, and where to look into one → `docs/architecture/turn-lifecycle.md`
- How a cloud runner updates itself → `docs/architecture/runner-updates.md`; the plain-job sandbox → `runner-jobs.md`; operating a box → `runner/ec2/README.md`
- Runners, opted-in projects, which agents a box may hold → `docs/architecture/runners.md`; a runner leaving or retired → `runner-leaving.md`; routing, pins, the claim → `runner-routing.md`; flags, sensitive-data runners, schedules → `runner-flags-and-schedules.md`
- A turn's credentials, keyless sign-in, the runner software → `docs/architecture/runner-credentials.md`; fleets, account lists, readiness → `runner-fleets.md`; typing into a live laptop session → `runner-chat-delivery.md`
- Chat sessions (status, drafts, liveness, push, presence, how the runner drives a chat) → `docs/architecture/chat-sessions.md`; recording, deletion, forking, transfer → `chat-sessions-recording-and-transfer.md`
- **Child-session ownership** (`managed` vs `handoff`, the reaper and settle) → `docs/architecture/session-ownership.md`. A child declares its mode at birth; only `ownership.transition` changes it; the reaper and settle never close on doubt; every sweep's manual trigger runs its clock's own function.
- Blocked-agent menus and answering them → `docs/architecture/blocked-agent-menus.md`. Code that exists only because of how Claude Code behaves gets a row in `harness-workarounds.md`. MCP tools/auth → `mcp-surface.md`
- **Embedding:** canopy's side → `docs/architecture/embedding-internals.md`; the host guide → `embedding-a-canopy-agent.md`, `embedding-advanced.md`, `embedding-actions-and-access.md`, `embedding-reference.md`, `embedding-app-pages.md`; wire contract → `sdk/python/README.md`
- Deploys, CI, the merge queue, AWS/IAM, migrations → `docs/architecture/deploy.md`. Styling, themes, PWA → `frontend.md`
- Tests: layout, what every test can rely on (fresh cache, restored settings), shared factories, markers, CI shards and random order, the flake policy → `docs/architecture/testing.md` § Backend tests
- Cloud capabilities (leased EC2 machines, pools, the sweep) → `docs/architecture/capabilities.md`; agent tasks (inline calls, schema-validated results) → `agent-tasks.md`; recipes → `recipes.md`
- Production logs → `docs/architecture/logging.md` (read them with `scripts/logs.py`; levels, fields and what a line may never hold)
- Settings audit → `docs/architecture/settings-audit.md`; analytics → `analytics.md`; Pulse (every workspace week by week) → `pulse.md`; products, their areas and area analytics → `products.md` (connecting one: `connecting-a-product.md`; its errors: `product-problems.md`); alerts → `alerts.md`; approvals → `approvals.md`; a person's yes carried into a dispatch → `dispatch-approval.md`
- **Dynamic views** → `docs/architecture/dynamic-views.md`: the frame is never `allow-same-origin`, and a catalog entry is a read every viewer's author may see.
- **Workspace apps** → `docs/architecture/workspace-apps.md` (an app is a manifest, never server code; its roles are workspace permissions; its actions are its only writes); encrypted records → `app-encryption.md`; email → `app-email.md`; model calls → `app-ai.md`; the browser side panel (the page checks every call against the declaration) → `browser-extension.md`; local vs server modes (never a fallback) → `local-and-server-modes.md`
- **Stored agents** → `docs/architecture/stored-agents.md`: publish and rollback are a person's or another admin agent's act (never its own login or a caller token); convert, export and detach a person's only; an agent that creates an agent administers it; every commit goes through `check_tree`; a `git push` makes a draft and never moves `main`.
- Local apps (the server never runs a package; a run reaches only sessions it opened) → `docs/architecture/local-apps.md`; the account menu (one feed, a new `kind`, never a second menu) → `account-menu.md`
- Meetings → `docs/architecture/meetings.md`; the listen relay (ciphertext only) → `listen-relay.md`
- **Canopy Brain** → `docs/architecture/brain.md` (findings → `brain-findings.md`; modes → `brain-modes.md`; session–project links → `brain-links.md`; aggregate learning → `brain-aggregate.md`): consent is person-only, never an MCP tool (`harness.acting_person.refusal`); `eligible` caches nothing and fails closed; a workspace is read for learning only with "Learning reads" on (`brain.learning_reads`, inherited down the tree).
- What canopy knows, as typed facts with provenance, and who may read each → `docs/architecture/brain-knowledge-graph.md`
- Mail domains → `docs/architecture/mail.md` (setup: `docs/runbooks/mail-domain-onboarding.md`); connecting a system → `docs/runbooks/connecting-a-system.md`; Gmail push → `docs/runbooks/gmail-push-provisioning.md`; the mobile loop → `docs/runbooks/mobile-loop-real-emdash.md`
- Pages → `docs/architecture/pages.md`; API by area → `api-surface.md`; the plugin marketplace → `plugin-marketplace.md`; a project's files → `project-files.md`; a specialty (a project agents adopt) → `specialties.md`
- Tasks, projects, triage, views, milestones → `docs/architecture/work.md`; deferred work → `TODOS.md`

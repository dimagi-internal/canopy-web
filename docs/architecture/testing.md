# Testing

## Writing one

What earns a test and what blocks a merge is the same in all our repos: canopy's
testing standard (agent-core/testing.md there). An agent loads the skill testing-a-change from the
project connect/programmer before it writes one, and improving-a-test-suite to judge or speed up many. In short:

- Take the expected answer from what was asked, not from what the code does today.
- Check the value and what was saved, not that something exists or answered 200.
- Test the refusal as well as the yes, and each limit exactly at the limit.
- Fake only what is outside this repo, never our own code.
- Add your case to the test that is already there before writing a new one.
- For access, secrets, money or data loss, prove it: `canopy test-audit mutate` plants small bugs in
  the lines you wrote and says which ones no test noticed.
- **A slow test is often slow code.** Look at what it waits for or computes before you make the test
  smaller: a second here is a second for a person too.

## Backend tests (pytest)

### Layout

- **`tests/`** holds everything that crosses an app's edge: REST and MCP routes, access and
  tenancy sweeps, end-to-end flows, and the structural guards over the source tree and the docs.
  Most tests live here.
- **`apps/<app>/tests/`** holds tests of one app's own internals (its services, models and
  helpers), run against that app alone. A new test of a route, or of two apps together, goes in
  `tests/`.
- **Shared fixtures** live in `tests/fixtures/<area>.py` and are registered in the root
  `conftest.py`'s `pytest_plugins`; plain helpers there are imported by name. No test module
  imports another test module, and no plugin fixture is autouse (`tests/test_no_test_module_imports.py`).
- **A suite-local `conftest.py`** (`apps/<app>/tests/conftest.py`) is for fixtures only that
  directory uses.
- The standalone packages (`packages/*`, `runner/*`, `sdk/python`) run their own suites from
  their own directories; the root config ignores them.

### Factories

Start a test from these rather than writing a local copy:

| Need | Use |
|---|---|
| a new user `name@dimagi.com` | `tests/fixtures/accounts.py::user_named` |
| a test client signed in as a user | `tests/fixtures/accounts.py::logged_in` (add `apps/passkeys/testing.py::grant_step_up` for a step-up route) |
| a user whose password is `pw`, or whose username is their address | `tests/fixtures/accounts.py::user_with_password`, `tests/fixtures/accounts.py::user_at` |
| a client that has just stepped up with a passkey | `tests/fixtures/accounts.py::stepped_up` |
| a new user who is a member of a workspace | `tests/fixtures/accounts.py::member_named` (an existing one: `tests/fixtures/accounts.py::join`) |
| a workspace with one owner | `tests/fixtures/accounts.py::owned_workspace` |
| the default tenant, or an idempotent member of it | the `default_workspace` fixture, `apps/workspaces/testing.py` (`a_user`, `a_workspace`, `a_member`) |
| a person, a workspace and an agent, a runner or a chat beside them | `tests/fixtures/small_worlds.py` |
| an agent, a runner that is online, a turn somebody asked for | `tests/fixtures/agents.py`, `tests/fixtures/runners.py::online_runner`, `tests/fixtures/turns.py::asked_turn` |
| a JSON request, an MCP tool call as somebody | `tests/fixtures/http_calls.py`, `tests/fixtures/mcp_calls.py` |
| a runner enrolled in a workspace | `apps/harness/testing.py` |
| two tenants side by side | `tests/fixtures/two_tenant_world.py` |
| a box that runs an agent, holds its vault key and stores what canopy-web makes for it | `tests/fixtures/vault_mint.py::a_machine` |

A suite that wants its own short name imports one under it
(`from tests.fixtures.accounts import logged_in as _client`). A suite makes its own fixture from a
shared body, under the name its tests ask for: `owner = built_once(jj_signs_up)`. The body is a
plain function whose arguments are the fixtures it needs from that suite; assigning it needs no
`# noqa`, and it applies to that suite alone. One that makes no rows is `pytest.fixture(body)`. A helper whose body differs stays local.

### Isolation

Each test runs in its own transaction, on PostgreSQL in CI (`config/settings/pgtest.py`) and on an
in-memory SQLite database by default on your machine (`config/settings/test.py`). The following hold for every test without asking:

- **An empty cache, and no process memo from the test before** (`conftest.py::_fresh_process_state`).
  The cache outlives a test's rolled-back rows, and SQLite hands the next test the same ids, so a
  counter, rate-limit window or memo keyed by id would otherwise answer for the wrong test. A
  suite never clears the cache itself; a test that clears it mid-test to model a cache expiry
  still does. A new module-level memo keyed by row id or wall time is added to that fixture's
  list.
- **A test that commits** (`transaction=True`) is cleaned up by deleting from the tables that hold
  rows, not by Django's TRUNCATE of every table (`conftest.py::_empty_the_tables_with_rows`).
- **One rate-limit window per test** (`conftest.py::_one_rate_window`): windows count from the test's
  start, so the minute turning over in the middle does not hand it a fresh budget. A limit counts
  through `apps/common/rate_limit.py`, or this does not hold for it.
- **No plan of a slow statement** (`conftest.py::_no_plan_of_a_slow_statement`): explaining one runs
  three more queries, in a test that may be counting them.
- **Settings restored:** change settings through pytest-django's `settings` fixture, never with
  `@override_settings` on the same test (`conftest.py::_settings_are_restored`).
- **No network:** DNS, GitHub plugin and release reads and passkey waits are stubbed for every test
  (the `_no_live_*` fixtures in `conftest.py`); a test of one of those patches its own seam.
- **A migration test puts the schema back** after walking the graph (`needs_migrations`).
- **A file's world is built once, and still every test starts from it fresh.** A fixture that sets up
  rows is written `@built_once` (`tests/fixtures/built_once.py`, the SDK's `canopy_sdk/testing/built_once.py`), not `@pytest.fixture`. Its rows are
  made once per file and worker, inside a transaction that stays open; each test runs in its own
  savepoint over them and gets its own copy of the objects, so a test may change both. Building a world
  per test was a quarter of the suite's time. It may ask for `db`, `client`, other `@built_once`
  fixtures, and fixtures that only switch a setting or patch on; it returns its rows and changes
  nothing else. Keep `@pytest.fixture` for one that hands each test a fake (an AWS or Slack stand-in),
  and for one that yields: the decorator refuses both with the reason.
- Patch a clock, `time.sleep` or a module attribute with `monkeypatch`, so it is undone at
  teardown. A fake that a background thread could also call acts only on the test's own thread.

### Markers

Declared in `pyproject.toml`:

- `guard`: a structural check over the source tree, the docs, or a registry (every model, route
  or table must be listed somewhere). Every PR runs `-m "guard and not slow_guard"`, so a guard
  breaks the PR, not the merge queue behind it. A new test that walks the source, the model
  registry or the route table is a guard: mark it (the function alone, in a file of DB tests);
  `tests/test_guards_are_marked.py` fails if you don't.
- `advisory`: a check on wording, docs or bookkeeping, whose failure hurts nobody using canopy
  (comment history, doc links and evidence, vocabulary, lazy-import counts; the frontend's are
  named `*.advisory.test.ts`). It blocks nothing and does not run on a PR, but for `DOC_CHECKS` in
  `scripts/ci_scope.py` (what a doc cites exists, its links land, it holds no history, each fits its size):
  every PR and every queue run makes those, and only a fault the change made or made worse fails
  (`scripts/ci_new_failures.py`). Run the others yourself when you touch such text. `nightly-walks.yml` keeps one `advisory-checks` issue listing what is off on
  main. A check on access, tenancy, secrets, a published contract or what breaks a page is a
  `guard`, never this.
- `slow_guard`: a guard too slow for every PR (a tenancy sweep over every route). It runs in the
  merge queue only.
- `needs_migrations`: walks the real migration history. CI runs these in `Migrations and packages`,
  outside the sharded job.
- `nightly`: an exhaustive walk run by `nightly-walks.yml`, not the merge queue.
- `CANOPY_LIVE_DIALOG=1`, not a marker: `runner/canopy_runner/tests/test_live_dialog.py` has the real Claude Code draw a question
  dialog and the runner answer it. `live-dialog.yml` runs it every night on Claude Code's newest release.
- `explicit_opt_in`: the test sees the real `ProjectOptIn` default instead of the conftest's
  opt-in for runner owners.

### Running locally

The test tools are the `dev` extra. At the top of the repo uv installs it by default (the `dev` group in
`pyproject.toml` names the extra), so a plain `uv run pytest` works in a fresh clone too; in a part's own folder only
`--extra dev` does, so the commands here say it. The image leaves it out: the `Dockerfile` passes `--no-default-groups`
(`tests/test_image_installs_the_lock.py`). The same command, from the top of the repo or from the part's own folder, runs a test
in any part of it (`runner/`, `packages/`, `sdk/`), one part in each run: each has a `dev` extra (`tests/test_first_test_run.py`). A Python without the
packages is told so, with the command.

```bash
uv run --extra dev pytest -n 4 tests/test_agents.py           # the files you touched
uv run --extra dev python scripts/guards.py                    # the guards (--part 1/4 … 4/4 on a busy machine, one after another: test runs on one machine wait for each other)
uv run --extra dev pytest -n 4 -m advisory                     # the advisory checks (frontend: npm run test:advisory)
uv run --extra dev pytest -n 4 -p randomly tests/test_x.py     # in a random order, as CI runs it
PYTEST_SHARD=2/4 uv run --extra dev pytest -n 4 -p randomly --randomly-seed=<seed>  # replay a CI shard
```

**A clone's first test run puts a check before each push** (`scripts/pre_push.py`, in `.git/hooks/pre-push`):
the lint, the guards that take seconds, the docs' checks, a published package's version and (where
`frontend/node_modules` is there) up to 10 changed frontend tests with late answers, 80 seconds at most (150 on a cloud
machine, where a command may run longer) once another test run on the machine has ended (it waits 30 for that). The
lint, the version, the size limits, bare time limits in changed tests and the access rules take a second: they run before that wait, and an error there stops the push at once. The
guards that name a changed file go first, and where more runs than there are cores, one process does it all. It is installed that way
because git takes no hooks from a repository. It reads the commits pushed; the lint and the guards read the folder, so they are
left to CI when a branch is pushed that is not checked out, and it names that branch. A size or time limit is left to CI too where the
commit pushed holds another version of its guard file than the folder. `git push --no-verify` goes past it. It also names a changed access rule,
whose pull request needs a review in its text (`scripts/access_review.py`), and lets that push go.

`--nomigrations` is the default (`addopts`): without it every worker would replay the migration
history first. A `needs_migrations` test is skipped then; run it with `--migrations`.
Leave the whole suite to CI.

SQLite ignores row locks, runs one writer at a time and is loose about types and lengths, so a test
can pass here and fail in CI. Run it on PostgreSQL as CI does. On Linux `scripts/test_postgres.sh` needs
neither Docker nor root: it builds a private server with pgvector and a migrated database once per
machine (starting from main's own, which CI offers as the artifact `pg-testdb`, when `gh` can read it), and
gives each run its own copies. Once it is there, `scripts/ci_local.py` uses it too.

```bash
scripts/test_postgres.sh tests/test_x.py -n 2   # --setup builds in the background; --stop stops the server
# elsewhere, with Docker:
docker run -d -p 5433:5432 -e POSTGRES_PASSWORD=postgres pgvector/pgvector:pg18
DATABASE_URL=postgres://postgres:postgres@localhost:5433/postgres \
  uv run --extra dev pytest --ds=config.settings.pgtest tests/test_x.py
```

### CI

The `Backend pytest` job runs the suite on PostgreSQL in four shards, each with four xdist workers and
in a fresh random order (`-p randomly`, seed printed at the top of the log). `PYTEST_SHARD=i/N`
splits by whole files before collection, balanced by each file's measured seconds
(`tests/fixtures/shard_weights.json`); a file with no measurement weighs the median, so a stale
weights file only skews the balance. When one shard runs well behind the others, refresh the
weights from the last green queue runs' `backend-junit-*` artifacts (kept 14 days):

```bash
uv run python scripts/refresh_test_shard_weights.py --from-ci 10   # needs gh, signed in
```

Every job takes its database from `.github/actions/postgres-test-db`: main's migrated dump, plus the
migrations the PR adds, cloned once per worker (about 20 seconds). A push to main builds that dump
from nothing, which proves the whole migration graph applies. That push also saves,
once a day, the bytecode the suite compiles to (`.github/actions/python-bytecode`), so a job starts
its tests about 15 seconds sooner. The PR's `PR fast checks` runs the
test files the PR changed on the same database, up to 60 of them; a wider sweep is left to the queue.

**A PR runs the tests about the code it changed too** (`scripts/ci_scope.py`): the whole suite of each folder of
`runner/`, `packages/` and `sdk/` it changed (`suites_of`), and the backend tests that name a changed module, a route
it declares or a changed file, or belong to its app (`about`). Those closest to the change run first, within
`ABOUT_SECONDS`; when more are about it, the job says so and the queue runs them all.
To see them: `git diff --name-only origin/main...HEAD | python3 scripts/ci_scope.py --pr`.

**A PR checks the published schema of each route it changed** (`scripts/contract_check.py`): the weekly
contract run's suite (`tests/contract/`), with a fixed seed, on the routes whose request, its validators, view or answer
differ from main, 30 at most (`MOST_ROUTES`; the rest are named and left to the weekly run). A rule
changed only in a function these call (a service file) is not seen. State a limit in the schema, or declare the status
the route refuses with. Before a push: `scripts/test_postgres.sh --run 0 uv run --extra dev python scripts/contract_check.py origin/main`.

**A PR that changes a doc runs the tests that read it**, the runner's and the packages' included:
`scripts/ci_scope.py --pr` finds the tests whose code names the doc by its path, its file name or
a pattern. To see them: `echo docs/architecture/runner-jobs.md | python3 scripts/ci_scope.py --pr`.
A test that walks every doc is marked `guard`, so it runs on every PR.

**A PR that changes what a runner's root broker runs waits for that broker on a real systemd** (`BROKERS` in
`scripts/ci_scope.py`; about a minute). **One that changes the runner's code waits for its suites on real
Windows** (`REAL_MACHINES`, about 4 minutes), and one that changes its installer for that too (about 12). For any other PR those jobs are skipped, which takes no machine.

**What Windows refuses fails in those suites on Linux and macOS too** (`runner/testing/windows_traps`), when a test
itself does it: a file name it cannot make, `os.getuid()`, `import fcntl`, deleting a read-only file, a file mode
compared with a number, a folder's `as_uri()` taken for its path by `normalize_remote`. A test that is not about Windows says why:
`@pytest.mark.not_on_windows("POSIX file modes")`. One that names the platform (`sys.platform`, `os.name`, a `skipif` on
them) meets no trap. Not seen before the push: what the runner's code does, a path over 260 characters, `/` against `\`,
text read or written without `encoding=`, what a child process or sqlite3 makes.

**A failure main already has is named as main's** (`scripts/ci_new_failures.py` runs the failed files again on
the commit the PR was merged onto). Don't copy its fix into your branch: find the open PR, or open one alone.
A guard still fails the PR then, because the queue would refuse it.

Each file weighs the median of its per-run seconds over the runs that ran it, so one slow run
does not move the plan. The job's `--durations` lists what holds a shard up.

**A queue run leaves out what its changes cannot break.** Each job first runs `scripts/ci_scope.py`,
which compares the queue entry with main as it is at that moment and skips a suite only when every
changed file is in a place listed there as unable to affect it. A place it does not know runs
everything. A change that is all in `frontend/`, `runner/`, `docs/` or `site/` still runs the backend
tests that read or import something there (`tests/_outside.py`), in two shards. `ci.yml` runs the
whole suite on main every night and keeps a `nightly-suite` issue open while that is red; that run
also fails any test that opens a file out there without `tests/_outside.py` knowing. To see what a
change would run: `python3 -c "from scripts.ci_scope import needed; print(needed(['docs/a.md']))"`.

### The time budget

A queue run takes as long as its slowest job, so every job has six minutes, set-up included
(`BUDGET_SECONDS` in `scripts/ci_time_budget.py`). The nightly run takes the median of the last 20
green queue runs and keeps a `ci-over-budget` issue open while a job is over, naming its slowest
steps. Whoever picks it up makes room, in this order:

1. Make the slowest tests cheaper: the pytest step's `--durations` names them, and most of their
   time is usually set-up that a module could share, or a real wait.
2. Refresh the shard weights, when one shard is over and the others are not.
3. Delete a test that another one already covers.
4. Add a shard only with a measurement: each holds one of the organisation's 20 runners.

When jobs wait for a runner at all, that is not this: a CI burst adds machines for a few hours
(`deploy/ci-burst/README.md`).

Raising the number is not on the list.

### Flakes

- A test that fails on unrelated PRs, or on main, is a flake until shown otherwise. Fix its
  cause: the shared state it reads, the clock it races, the thread it leaves.
- Never retry, skip, or sleep a test green. Never loosen a guard over security, access, tenancy,
  vault, crypto, refusals, migrations or CI.
- An order-dependent failure reproduces with its shard and seed (see Running locally). Fix the
  test or the state it leaks, not the order.

## Frontend tests

The SPA and its packages are tested with vitest (`frontend/vite.config.ts`, `test` block); the
browser suite under `frontend/e2e/` is Playwright: § Browser suite below.

### Running them

```bash
cd frontend
npx vitest run src/pages/AgentsPage.test.tsx      # the files you touched
npx vitest related --run src/pages/AgentsPage.tsx # every test that imports a source file
npm run test                                      # the whole suite (CI runs it in one job)
npm run typecheck                                 # the type check CI runs, tests included
# Never --maxWorkers=1: with one worker, mocks leak between files and the vault and API tests fail.
VITEST_SLOW_MOCKS_MS=300 npx vitest run <files>   # the slow-runner model (below)
```

They need Node 22 or later, as CI and the `Dockerfile` use (`vite.config.ts` refuses an older one).

### How a test file runs

- **Pool `vmForks`.** Every test file gets a fresh global, DOM and module graph in its own VM
  context, so nothing leaks between files; the worker process and the packages it has loaded
  (jsdom above all) are reused, which is why a file costs tens of milliseconds to set up rather
  than a second.
- **Environment per file.** A test that renders or touches the DOM starts with
  `// @vitest-environment jsdom`; anything else runs in plain Node, which is cheaper.
- **The DOM's global is the jsdom window.** `window.location` cannot be stubbed or redefined.
  A full-page navigation goes through `leavePage` (`frontend/src/lib/leavePage.ts`), and a test
  watches it with `vi.mock('@/lib/leavePage')`.
- **WebCrypto.** `frontend/vitest.setup.ts` gives a DOM test Node's `crypto` (jsdom's has no
  `subtle`), so the vault and sealing code runs for real.
- **Globals are off.** Import `describe`, `it`, `expect` and `vi` from `vitest`, and call
  `cleanup()` from Testing Library in an `afterEach` in every file that renders.
- `asyncUtilTimeout` is 5 s (`findBy`, `waitFor`) and the test timeout 15 s. A test that needs
  more is slow for a reason worth fixing, not a timeout worth raising.
- **A `waitFor` callback only looks.** One that clicks, focuses or sets an attribute goes in `actUntil`
  (`frontend/src/testing/interact.ts`): `waitFor` asks again on every change to the page, so a callback that
  changes it can ask itself forever, and no timeout gets a turn. `waitForActs.test.ts` holds the rule.
- **A file that hangs is stopped and named.** A test that loops without giving timers a turn cannot be timed
  out by vitest. `frontend/scripts/hangWatchdog.ts` counts from the main process: 150 s without news from a
  running file prints the file, kills the workers and fails the run. `VITEST_HANG_LIMIT_S` changes the limit
  (0 turns it off); watch mode and a debugger have none.

### Where tests live

- Next to what they test: `TasksView.tsx` → `TasksView.test.tsx`; a large component's facets as
  `Foo.<facet>.test.tsx` (`TasksView.done.test.tsx`).
- Repo-wide scans of the source (`designTokens.advisory.test.ts`, `uiVocabulary.advisory.test.ts`,
  `turnContextWords.advisory.test.ts`, `scopedPathLiterals.test.ts`, `dataTableConvention.advisory.test.ts`,
  `typedApiMocks.test.ts`) live at the top of `frontend/src/`. `vitest related` never selects them; the PR job runs them
  all, except an `.advisory.` one, which runs at night.
- A scan that parses source (`uiVocabulary.advisory.test.ts`, `turnContextWords.advisory.test.ts`) first asks a
  cheap question of the whole file, raw and with its escapes read: could any rule's word be in
  it? Only the files that say yes are parsed. The prefilter must stay a superset of the rules,
  and each file has a self-test that spells every word every way a literal can (escapes, line
  continuations, case, JSX text and attributes) and fails if the prefilter would skip one; a new
  rule's words go into the prefilter and the self-test with it. A line scan
  (`designTokens.advisory.test.ts`) splits only the files its
  pattern matches as a whole (multiline, so a per-line match is always a whole-file match).
- Helpers shared by tests live in `frontend/src/testing/` and are imported as
  `@/testing/<module>`. Nothing in the app imports them.

### Shared helpers (`frontend/src/testing/`)

| module | for |
|---|---|
| `render.tsx` | `renderApp(ui, { at, path, me, workspaces })`: the component inside a router (mounted under `path` so `useParams` reads `at`), the real auth context as a signed-in person (`me: null` for a visitor), and the real workspace context over a fixed list (`StaticWorkspaceProvider`); `withApp` for `rerender`. `renderWithRouter(ui, { at, path })` / `withRouter`: the router alone, for a component that reads no person or workspace (several or nested routes: pass the `<Routes>` tree as `ui`, with `at` only) |
| `factories.ts` | `makeRunner`, `makeAgent`, `makeSession`, `makeWorkspace`, `makeMe`: whole API rows typed against the generated schema, overridden per test |
| `partial.ts` | `partial(fields)`: an answer with only the fields the test needs, each checked against the type it stands in for; `DeepPartial<T>` for a helper's overrides |
| `vault.ts` | `sent(body)`: a wrap or seal read back out of a request the code under test sent |
| `interact.ts` | `enabled(el)`: wait until a control disabled while busy is enabled again; `openMenu(trigger)`: open a Base UI menu or popover and wait for it to say so |
| `timers.ts` | `passTime(ms)`: under `vi.useFakeTimers()`, move the clock and let what falls due run (polls, retries) |
| `slowMocks.ts` | the slow-runner model, installed by `vitest.setup.ts` when `VITEST_SLOW_MOCKS_MS` is set |

### Mocks and fixtures

- **No hand-built router.** Render through `renderWithRouter` or `renderApp`, not a file's own
  `MemoryRouter`; only a test that drives the router itself (`createMemoryRouter`,
  `router.navigate`) builds one.
- **Providers are rendered, not mocked.** Give a page its person, workspaces and role through
  `renderApp`; a `vi.mock` of `@/auth/AuthProvider` or `@/workspace/WorkspaceProvider` answers
  whatever the test says, including combinations the app cannot produce. A role test passes
  the role in the workspace the component actually looks up.
- **The API is mocked at its module, typed**, so a test cannot pass against a shape the API no
  longer has. `frontend/src/typedApiMocks.test.ts` refuses a path string or a bare `vi.fn()` in
  a mock of `src/api/`; there is no list of exceptions.

  ```ts
  import type * as AgentsApi from '@/api/agents'
  const api = vi.hoisted(() => ({ listAgents: vi.fn<typeof AgentsApi.listAgents>() }))
  vi.mock(import('@/api/agents'), () => api)
  ```

  The functions are declared through `vi.hoisted` (or before a dynamic `await import` of the
  page) so the hoisted factory can see them. The generic HTTP client (`@/api/client.v2`) is
  the one module mocked by path: its answers have no type of their own.
- **An answer the test only needs part of goes through `partial({...})`**, never `as any` or
  `as unknown as`: what is named is still checked against the API's type, so a renamed or
  retyped field fails `tsc`. Inside a `vi.hoisted` or `vi.mock` factory, call it from the mock's
  body (`vi.fn<typeof X>(async () => partial({...}))`): the factory runs before imports exist.
- **A row comes from a factory.** Name only the fields the behaviour depends on:
  `makeRunner({ status: 'offline' })`. A file with its own baseline wraps one
  (`const runner = (over = {}) => makeRunner({ kind: 'cloud', ...over })`). No
  `as unknown as RunnerOut`: when the server adds a required field, `tsc` fails once, in
  `factories.ts`, and every test's row stays real.
- **A file's own helpers stay in the file** until a second file needs them; then they move to
  `frontend/src/testing/`, or to a `testing.ts(x)` beside the family that shares them
  (`frontend/src/embed/testing.ts`; `chat/testing.tsx` in `canopy-ui`, with its hand-driven
  socket and whole transcript rows).
- **Add a case to the file whose setup it shares**, not a new file with a copy of it. Split a
  component's tests only when a facet needs its own mocks.

### Writing a test that does not flake

A loaded CI runner renders late. A test that is right only because the laptop is fast flakes in
the merge queue, ejecting someone else's PR.

- **Wait for what the person would see, never only for a mock call.** After
  `await waitFor(() => expect(save).toHaveBeenCalled())` the component is still busy: its
  buttons are disabled and a pending save may reset the form. Click through `enabled(...)`,
  type after the form is back (`findByRole`), and assert later effects (`onChange`, a reload's
  call count, a message) inside `waitFor` or with `findBy`.
- **Open menus with `openMenu(trigger)`**, never a bare `fireEvent.click` on a menu trigger: `frontend/vitest.setup.ts` fails
  a test that does.
- **Finish what a test starts.** A test that stops at "the save was called" leaves the save in
  flight, and it lands in the next test (a shared `onChange` called once too often). Wait for
  the save's visible end.
- **Never wait on a real poll or retry interval.** Use fake timers and `passTime(INTERVAL)`,
  then assert synchronously (`waitFor`/`findBy` do not move vitest's fake clock).
- **Never fix a flake with a retry or a bigger timeout.** Find what the test raced.

**The slow-runner model** (`VITEST_SLOW_MOCKS_MS=300`) makes every promise a `vi.fn()` or
`vi.spyOn()` mock returns settle that much later. A test that races a busy component fails
under it every time instead of once in fifty CI runs: run a new interaction test under it
before merging. A check that is only microtask-ordered with instant mocks (a call count read
right after an `act`) can trip it too; wrapping it in `waitFor` is the cheap, safe answer. A
fake-timer test drives time itself, so the model leaves it alone.

**In CI it blocks.** `PR frontend checks` runs the model on the test files the PR adds or
edits (40 or fewer; a sweep across the suite is skipped), after the same files have passed with
instant mocks; each test that fails only under the model fails the job, with an annotation on the
PR and a line in the job summary. It warned only, at first: run across the whole suite (December
2026) the model failed 43 tests in 12 files, which of them failed changed from run to run, and a
blocking step would have failed PRs at random. Those were fixed at their causes, and the whole
suite then passed under the model three runs in a row, so the step graduated to blocking. What
they were, as the patterns to avoid:

- **A check right after a `setTimeout(0)` or a few microtasks**, for something that waits on a
  mock (the `canopy-widget` frame harnesses, `canopy-ui`'s bridge, copy and HTTP-send tests, the
  connection queue): wait for the effect itself (`vi.waitFor` on the message posted, `findBy`
  on the label), not for a tick.
- **A test that ends while its component still has requests in flight**, which then land in the
  next test (`EmbedApp`: its `afterEach` waits for the `fetch` mock's calls to settle after
  `cleanup()`; `ConnectionPage` waits for the page to stop being busy, `aria-busy`).
- **Driving a step before the page could have reached it**: a socket frame pushed before the
  conversation it belongs to is open, a write timed against a lease still opening.
- **A real flicker** (`ChatPage.refusal`): the Turn Context preview was cleared while it re-asked,
  so when the session's details landed after it the read-only label and its one action went away
  for a round trip, leaving a composer that wrote into a caller's conversation.
  `usePreviewRefusal` now keeps the last answer for the session until the new one lands, and a
  test pins it.

A test that only counts many calls in sequence (`connectionCalls`' 600 writes) may answer them
with a plain function: there is nothing to race, and 300 ms each would not fit the timeout.

### Guards worth knowing

Some tests guard rules for the whole app, and none may be weakened to make a change pass:
scoped path literals, wide tables on a phone, contrast, typed API mocks, the generated-API contract, and every test about permissions,
refusals, the vault, passkeys or secrets.

## Browser suite

The browser suite (`.github/workflows/ci.yml`, job `test-e2e`) runs the Playwright specs in `frontend/e2e/`, which drive a real browser against the real API on Postgres, in two shards side by side, each on its own database:

- **chat**: `chat-runner.spec.ts` (with `frontend/e2e/fake_runner.py` answering turns), `vault-new-key.spec.ts`, `agent-connect.spec.ts` and `bundle-pages.spec.ts`, on the `desktop` project.
- **app**: every other spec, on `desktop` and on `mobile` (a Pixel 7: `supervisor`, `mobile-a11y`, `phone-lists` and `phone-chat-header` run there). A new spec in `frontend/e2e/` runs in this shard unless the chat shard names it: `E2E_IGNORE` (read by `frontend/playwright.config.ts`) leaves the chat shard's files out.

The suite runs in the merge queue, unless the change is only tests, docs or runner code no browser sees (§ CI), and on main every night. `Backend tests`, the one check the `main protection` ruleset requires, passes only when both shards pass, so the suite decides whether a PR merges. What each spec covers and how its stand-ins work: `frontend/e2e/README.md`. `mp-shot.spec.ts` is a screenshot harness that asserts nothing and never runs in CI.

### What blocks a merge, and what does not

- **A test that fails every attempt blocks.** In CI a failed test is retried once (`frontend/playwright.config.ts`); failing twice is real breakage, or a flake bad enough to fix now.
- **A flaky test does not block.** Failing and then passing on the retry is reported as flaky and the job passes.
- **An error outside any test blocks**: a server that never started, a report that was never written, a run in which nothing ran.
- **A quarantined test never blocks**, whatever it does. It still runs, and its result is in the job summary.

`frontend/e2e/ci_report.py` gives the verdict from Playwright's JSON report; the step that runs Playwright records its exit code and never fails on its own.

### Where flakes are reported

- **The job summary** lists the run's flaky, failed and quarantined tests with their first error.
- **One open GitHub issue per flaky test**, labelled `flaky-test`, titled `Flaky browser test: <file> › <title>`: opened the first time the test flakes in the queue, and commented on with the run's link every time after. The count of comments is how often it flakes.
- **The `e2e-report` artifact** (HTML report, JSON, traces) is uploaded whenever the job fails or a test flakes. CI records a trace on the retry; open it with `npx playwright show-trace <trace.zip>`.

A flaky test does not block, so its issue is the only thing that makes anyone look: an open `flaky-test` issue is a bug to fix at its cause (waiting on the wrong signal, a poll whose callback throws, a fixed sleep, state left by another test), not to close as noise.

### Quarantine

To park a test that flakes too often while its fix is under way, tag it:

```ts
test('the thing it checks', { tag: '@quarantine' }, async ({ page }) => { ... })
```

A quarantined test must have its `flaky-test` issue (a failing quarantined test comments on it too), and the tag comes off in the PR that fixes it. Quarantine is never a way to merge a change that breaks a test: a test the change broke is fixed in that change.

### Writing a test that survives a retry

The retry runs in a fresh worker against the same database, so a test must not depend on what its first attempt left behind.

- **A test that changes what it was seeded with** (replaces a person's vault key, registers a passkey, connects an agent) runs as `seeded('<name>')` (`frontend/e2e/fixtures.ts`): the first attempt uses `<name>`, the retry its copy `<name>-r1`. `seed.py` and `seed_connect.py` make `SEEDED_ATTEMPTS` copies of each such person; raising the retries means raising it.
- **A test that decides an ask or finishes a task** does it to its own seeded task, never one another test reads: `seededTitle('<title>')` gives `<title>`, then `<title> (r1)` on the retry (`seed.py`'s `TASK_ATTEMPTS`). Find a task by its exact title, never by its key, which is numbered as the seed runs.
- **A test that makes its own data** (a new chat session, an app with a unique key) needs nothing.
- **Open extra browser contexts with the `signedIn` fixture**, never a bare `newContext` on the browser: its contexts close when the test ends, where a leaked one keeps its pages polling for every later test in the worker.
- **Read a write's result only once it is saved**: wait for what the person sees change (the peek stops asking) or for the write's response, never navigate straight after the click.
- **Wait on a signal, never a pause**: a web-first assertion, or `expect.poll` on the API. A poll's callback must not throw on a value that is not there yet (read it with `?.`): a throw ends the poll instead of retrying it. `waitForTimeout` stays only where the pause is the scenario (how long a connection is dropped).

The suite runs with one worker: the specs share one database, one API process and one fake runner, which claims turns one at a time, so parallel workers would mostly queue behind it.

### A picture of a page

To see a page of your branch, signed in and with data in it, one command starts the seeded app, photographs each page on a desktop and a phone, light and dark, and stops the app:

```bash
cd frontend && SHOT_PAGES=/w/dimagi/tasks,/w/dimagi/agents npx playwright test -c playwright.shots.config.ts page-shot
```

The pictures land in `frontend/e2e/.shots/`; `e2e/page-shot.spec.ts` lists the options (who looks, a text to wait for). Never write your own server, seed and browser script for this. It needs no Docker and takes whichever Chromium is on the machine. For a page that is already on the web, `canopy screenshot <address> <out.png>`.

### Running it locally

```bash
cd frontend && npx playwright test e2e/chat-runner.spec.ts --project=desktop
npx playwright test e2e/vault-new-key.spec.ts --project=desktop --repeat-each=10   # hunting a flake
CI=1 npx playwright test e2e/bundle-pages.spec.ts --project=desktop                # CI's retries, reporters and traces
python3 e2e/ci_report.py e2e-report/results.json                                  # CI's verdict on that run
```

```bash
E2E_IGNORE='(chat-runner|vault-new-key|agent-connect|bundle-pages)\.spec\.ts' \
  CI=1 npx playwright test --project=desktop --project=mobile                     # the app shard, as CI runs it
```

Playwright starts the API (`frontend/e2e/backend.sh`) and the dev server itself. An app page's sandbox is the built one, served by Django from the `dist/` that script builds (`e2e/app-pages.spec.ts`). The API runs on Postgres: a throwaway `pgvector/pgvector` container when Docker is up, or `E2E_DATABASE_URL`; SQLite is the last resort (its tables are built from the models, `config/settings/e2e_sqlite.py`), and on it the browser's reads and the runner's writes collide ("database is locked"), so a failure there is not evidence of a flake.

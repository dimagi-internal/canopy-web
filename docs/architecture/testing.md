# Testing

## Frontend tests

The SPA and its packages are tested with vitest (`frontend/vite.config.ts`, `test` block); the
browser suite under `frontend/e2e/` is Playwright and is not covered here.

### Running them

```bash
cd frontend
npx vitest run src/pages/AgentsPage.test.tsx      # the files you touched
npx vitest related --run src/pages/AgentsPage.tsx # every test that imports a source file
npm run test                                      # the whole suite (CI splits it: --shard=N/2)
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

### Where tests live

- Next to what they test: `TasksView.tsx` → `TasksView.test.tsx`; a large component's facets as
  `Foo.<facet>.test.tsx` (`TasksView.done.test.tsx`).
- Repo-wide scans of the source (`designTokens.test.ts`, `uiVocabulary.test.ts`,
  `turnContextWords.test.ts`, `scopedPathLiterals.test.ts`, `dataTableConvention.test.ts`)
  live at the top of `frontend/src/`. `vitest related` never selects them; the PR job runs the
  design-token ratchet by name and the merge queue runs them all.
- Helpers shared by tests live in `frontend/src/testing/` and are imported as
  `@/testing/<module>`. Nothing in the app imports them.

### Shared helpers (`frontend/src/testing/`)

| module | for |
|---|---|
| `render.tsx` | `renderApp(ui, { at, path, me, workspaces })`: the component inside a router (mounted under `path` so `useParams` reads `at`), the real auth context as a signed-in person (`me: null` for a visitor), and the real workspace context over a fixed list (`StaticWorkspaceProvider`); `withApp` for `rerender` |
| `factories.ts` | `makeRunner`, `makeAgent`, `makeSession`, `makeWorkspace`, `makeMe`: whole API rows typed against the generated schema, overridden per test |
| `interact.ts` | `enabled(el)`: wait until a control disabled while busy is enabled again; `openMenu(trigger)`: open a Base UI menu or popover and wait for it to say so |
| `timers.ts` | `passTime(ms)`: under `vi.useFakeTimers()`, move the clock and let what falls due run (polls, retries) |
| `slowMocks.ts` | the slow-runner model, installed by `vitest.setup.ts` when `VITEST_SLOW_MOCKS_MS` is set |

### Mocks and fixtures

- **Providers are rendered, not mocked.** Give a page its person, workspaces and role through
  `renderApp`; a `vi.mock` of `@/auth/AuthProvider` or `@/workspace/WorkspaceProvider` answers
  whatever the test says, including combinations the app cannot produce. A role test passes
  the role in the workspace the component actually looks up.
- **The API is mocked at its module** (`vi.mock('@/api/agents', ...)`) with the functions the
  test drives, declared through `vi.hoisted` (or before a dynamic `await import` of the page)
  so the hoisted factory can see them.
- **A row comes from a factory.** Name only the fields the behaviour depends on:
  `makeRunner({ status: 'offline' })`. A file with its own baseline wraps one
  (`const runner = (over = {}) => makeRunner({ kind: 'cloud', ...over })`). No
  `as unknown as RunnerOut`: when the server adds a required field, `tsc` fails once, in
  `factories.ts`, and every test's row stays real.
- **A file's own helpers stay in the file** until a second file needs them; then they move to
  `frontend/src/testing/`.

### Writing a test that does not flake

A loaded CI runner renders late. A test that is right only because the laptop is fast flakes in
the merge queue, ejecting someone else's PR.

- **Wait for what the person would see, never only for a mock call.** After
  `await waitFor(() => expect(save).toHaveBeenCalled())` the component is still busy: its
  buttons are disabled and a pending save may reset the form. Click through `enabled(...)`,
  type after the form is back (`findByRole`), and assert later effects (`onChange`, a reload's
  call count, a message) inside `waitFor` or with `findBy`.
- **Open menus with `openMenu(trigger)`**, never a bare `fireEvent.click` on a menu trigger.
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

### Guards worth knowing

Some tests guard rules for the whole app, and none may be weakened to make a change pass:
the design-token ratchet, the UI vocabulary and turn-context words, scoped path literals, the
data-table convention, the generated-API contract, and every test about permissions,
refusals, the vault, passkeys or secrets.

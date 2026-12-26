import { defineConfig, devices } from '@playwright/test'

// Overridable so the suite can run on a machine where :8000 is already taken
// (a shared Mac with a second account's dev server on it).
const API_PORT = process.env.E2E_API_PORT ?? '8000'
const CI = !!process.env.CI

// The flake policy (docs/architecture/testing.md § Browser suite). In CI a test that fails
// gets one more try: failing then passing is reported FLAKY and does not fail the run, and
// failing both times does. The retry runs in a fresh worker; a scenario that changes what
// it was seeded with takes the next attempt's own seeded copy (`e2e/fixtures.ts`), so
// raising this means seeding more copies (SEEDED_ATTEMPTS in seed.py and seed_connect.py).
const RETRIES = CI ? 1 : 0

// What a run leaves out: mp-shot and page-shot always (they photograph pages and assert nothing), and
// E2E_IGNORE, a file pattern CI's app shard sets to leave the chat shard's specs to it.
const IGNORE = [/(mp|page)-shot\.spec\.ts/, ...(process.env.E2E_IGNORE ? [new RegExp(process.env.E2E_IGNORE)] : [])]

export default defineConfig({
  testDir: './e2e',
  testIgnore: IGNORE,
  timeout: 30_000,
  expect: { timeout: 10_000 },
  fullyParallel: false,
  workers: 1,
  retries: RETRIES,
  // CI also writes JSON for `e2e/ci_report.py` (the verdict, the job summary and the
  // flaky-test issues) and an HTML report, uploaded with the traces.
  reporter: CI
    ? [['list'], ['json', { outputFile: 'e2e-report/results.json' }], ['html', { outputFolder: 'e2e-report/html', open: 'never' }]]
    : [['list']],
  globalSetup: './e2e/global-setup.ts',
  use: {
    baseURL: 'http://localhost:3000',
    storageState: './e2e/.auth/state.json',
    // CI records the retry, so a flaky test's trace shows the attempt that went wrong
    // again (or right); locally, with no retries, the failed attempt itself.
    trace: CI ? 'on-first-retry' : 'retain-on-failure',
  },
  // Nothing here has ever been tested at phone width. Phase 2 makes /supervisor
  // an installed PWA, so a layout regression has to fail CI before that lands.
  projects: [
    // A project's testIgnore replaces the top-level one, so it repeats it. phone-lists is a
    // phone check: a desktop browser at 390px still has hover and a fine pointer, so it draws
    // the desktop table, which rightly does not fit.
    { name: 'desktop', use: { ...devices['Desktop Chrome'] }, testIgnore: [...IGNORE, /phone-(lists|chat-header)\.spec\.ts/] },
    {
      name: 'mobile',
      use: { ...devices['Pixel 7'] },
      testMatch: /(supervisor|mobile-a11y|phone-lists|phone-chat-header)\.spec\.ts/,
    },
  ],
  webServer: [
    // E2E_SERVER_TIMEOUT: a cold CI box takes longer to boot the API than a laptop.
    { command: 'bash e2e/backend.sh', url: `http://127.0.0.1:${API_PORT}/health/`, timeout: Number(process.env.E2E_SERVER_TIMEOUT ?? 120_000), reuseExistingServer: false },
    { command: 'npm run dev', url: 'http://localhost:3000', timeout: 60_000, reuseExistingServer: false },
  ],
})

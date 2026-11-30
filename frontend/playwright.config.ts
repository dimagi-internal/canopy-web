import { defineConfig, devices } from '@playwright/test'

// Overridable so the suite can run on a machine where :8000 is already taken
// (a shared Mac with a second account's dev server on it).
const API_PORT = process.env.E2E_API_PORT ?? '8000'

export default defineConfig({
  testDir: './e2e',
  // mp-shot is a screenshot harness for judging the multiplayer UI by eye. It
  // asserts nothing, so running it in CI buys latency and a diff in .shots/.
  testIgnore: /mp-shot\.spec\.ts/,
  timeout: 30_000,
  expect: { timeout: 10_000 },
  fullyParallel: false,
  workers: 1,
  retries: 0,
  reporter: [['list']],
  globalSetup: './e2e/global-setup.ts',
  use: {
    baseURL: 'http://localhost:3000',
    storageState: './e2e/.auth/state.json',
    trace: 'retain-on-failure',
  },
  // Nothing here has ever been tested at phone width. Phase 2 makes /supervisor
  // an installed PWA, so a layout regression has to fail CI before that lands.
  projects: [
    { name: 'desktop', use: { ...devices['Desktop Chrome'] } },
    {
      name: 'mobile',
      use: { ...devices['Pixel 7'] },
      testMatch: /(supervisor|mobile-a11y|phone-lists)\.spec\.ts/,
    },
  ],
  webServer: [
    // E2E_SERVER_TIMEOUT: a cold CI box takes longer to boot the API than a laptop.
    { command: 'bash e2e/backend.sh', url: `http://127.0.0.1:${API_PORT}/health/`, timeout: Number(process.env.E2E_SERVER_TIMEOUT ?? 120_000), reuseExistingServer: false },
    { command: 'npm run dev', url: 'http://localhost:3000', timeout: 60_000, reuseExistingServer: false },
  ],
})

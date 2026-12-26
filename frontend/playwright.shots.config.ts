import fs from 'fs'
import os from 'os'
import path from 'path'

import { chromium } from '@playwright/test'

import base from './playwright.config'

/** The browser a picture is taken with: the build this Playwright wants, or else the newest one on the machine.
 *  A test needs the pinned build; a picture does not, and a shared machine carries other builds. */
function installed(): string | undefined {
  if (fs.existsSync(chromium.executablePath())) return undefined
  const cache = process.env.PLAYWRIGHT_BROWSERS_PATH ?? path.join(os.homedir(), '.cache', 'ms-playwright')
  if (!fs.existsSync(cache)) return undefined
  const builds = fs.readdirSync(cache).filter((d) => /^chromium-\d+$/.test(d))
    .sort((a, b) => Number(b.split('-')[1]) - Number(a.split('-')[1]))
  return builds.flatMap((d) => ['chrome-linux64/chrome', 'chrome-linux/chrome'].map((f) => path.join(cache, d, f)))
    .find((f) => fs.existsSync(f))
}

/** Runs ONLY the screenshot harnesses, which the default config ignores:
 *  `page-shot` (any page of this branch) and `mp-shot` (multiplayer).
 *    SHOT_PAGES=/w/dimagi/tasks npx playwright test -c playwright.shots.config.ts page-shot */
export default {
  ...base,
  testIgnore: undefined,
  testMatch: /(mp|page)-shot\.spec\.ts/,
  timeout: 90_000,
  use: { ...base.use, launchOptions: { executablePath: installed() } },
  projects: [{ name: 'shots' }],
}

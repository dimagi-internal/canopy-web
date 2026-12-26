import path from 'path'
import { fileURLToPath } from 'url'

import { devices, expect, test } from '@playwright/test'

/** Not a test: it photographs pages of this branch, as a seeded person sees them, for looking at a change.
 *
 *    SHOT_PAGES=/w/dimagi/tasks,/w/dimagi/agents npx playwright test -c playwright.shots.config.ts page-shot
 *
 *  Playwright starts the seeded API and the dev server, so there is nothing to set up. Each page is taken on a
 *  desktop and a phone, light and dark, into e2e/.shots/ (or $SHOTS_DIR). SHOT_AS picks who looks (a file in
 *  .auth/ without its ending, `state` by default); SHOT_WAIT waits for a text first. */
const here = path.dirname(fileURLToPath(import.meta.url))
const out = process.env.SHOTS_DIR ?? path.join(here, '.shots')
const pages = (process.env.SHOT_PAGES ?? '').split(',').map((p) => p.trim()).filter(Boolean)
const SIZES = { desktop: { viewport: { width: 1280, height: 800 } }, phone: devices['Pixel 7'] }

test('SHOT_PAGES names at least one page', () => {
  expect(pages, 'set SHOT_PAGES=/w/dimagi/tasks,…').not.toEqual([])
})

for (const page of pages) {
  for (const [size, device] of Object.entries(SIZES)) {
    for (const theme of ['light', 'dark'] as const) {
      const name = `${page.replace(/[^a-z0-9]+/gi, '-').replace(/^-|-$/g, '') || 'home'}-${size}-${theme}.png`
      test(name, async ({ browser }) => {
        const ctx = await browser.newContext({
          ...device, colorScheme: theme,
          storageState: path.join(here, '.auth', `${process.env.SHOT_AS ?? 'state'}.json`),
        })
        await ctx.addInitScript((t) => localStorage.setItem('theme', t), theme)
        const p = await ctx.newPage()
        const answer = await p.goto(page)
        expect(answer?.ok(), `${page} answered ${answer?.status()}`).toBeTruthy()
        if (process.env.SHOT_WAIT) await p.getByText(process.env.SHOT_WAIT).first().waitFor()
        await expect(p.locator('#root')).not.toBeEmpty()
        // The first page also waits for the dev server to build it.
        await expect(p.getByText(/^Loading/), `${page} is still loading`).toHaveCount(0, { timeout: 60_000 })
        // A page here keeps polling, so "network idle" may never come: that is no reason to fail.
        await p.waitForLoadState('networkidle', { timeout: 5_000 }).catch(() => {})
        await p.screenshot({ path: path.join(out, name), fullPage: true, animations: 'disabled' })
        await ctx.close()
      })
    }
  }
}

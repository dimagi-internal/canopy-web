import { test, expect } from '@playwright/test'

// On a phone the core lists are cards, not a table cut down to its first
// column, and nothing scrolls sideways. A table that is too wide hides inside its own
// `overflow-x-auto` box, so the page's width alone does not catch it: every horizontally
// scrollable box inside <main> is checked too.
//
// Runs on the mobile project (playwright.config testMatch). PHONE_SHOTS=<dir> also saves a
// full-page screenshot of each list, for a PR's before/after.

const LISTS = ['/w/dimagi/agents', '/w/dimagi/projects', '/w/dimagi/tasks', '/w/dimagi/sessions', '/w/dimagi/activity']

test.use({ viewport: { width: 390, height: 844 } })

for (const path of LISTS) {
  test(`${path} does not scroll sideways at 390px`, async ({ page }) => {
    await page.goto(path)
    await expect(page.locator('main h1')).toHaveCount(1)
    await expect(page.getByText('Loading…')).toHaveCount(0)
    if (process.env.PHONE_SHOTS) {
      await page.screenshot({ path: `${process.env.PHONE_SHOTS}/${path.split('/').pop()}.png`, fullPage: true })
    }
    const wide = await page.evaluate(() => {
      const out: string[] = []
      const doc = document.documentElement
      if (doc.scrollWidth > window.innerWidth + 1) out.push(`page: ${doc.scrollWidth}px wide`)
      for (const el of document.querySelectorAll<HTMLElement>('main *')) {
        const x = getComputedStyle(el).overflowX
        if ((x === 'auto' || x === 'scroll') && el.scrollWidth > el.clientWidth + 1 && el.querySelector('table')) {
          out.push(`${el.tagName.toLowerCase()}.${el.className.split(' ').slice(0, 3).join('.')}: ${el.scrollWidth}px in ${el.clientWidth}px`)
        }
      }
      return out
    })
    expect(wide).toEqual([])
  })
}

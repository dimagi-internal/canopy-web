import { test, expect, type Page } from '@playwright/test'

// Guards for two defects found by driving the DEPLOYED app as an installed PWA on a
// Pixel 7 — neither of which any existing check could see, because both are about
// COMPUTED style rather than markup.
//
// Runs on the mobile project (see playwright.config testMatch).

// A batch view rather than `?waiting=me`: the desktop specs act on these asks, and
// a batch keeps every card (and so its reply box and buttons) whatever ran first.
const ADA_BATCH = '/w/dimagi/agents/ada/tasks?batch=fleet-audit-2026-07-14'
const QUESTION = 'hal: should the 81 be archived or deleted?'
const SURFACES = ['/supervisor?tab=waiting', ADA_BATCH, '/w/dimagi/agents/ada/tasks?waiting=me']

// A task's peek, which is where its decisions and answer box are: opened from the batch and
// waited for until the task inside it has loaded.
async function openQuestion(page: Page) {
  await page.goto(ADA_BATCH)
  await page.getByText(QUESTION, { exact: true }).click()
  const panel = page.getByTestId('task-peek')
  await expect(panel.getByRole('textbox', { name: 'Answer' })).toBeVisible()
  return panel
}

test.describe('mobile', () => {
  // Gate is the real 3:1 bar.
  //
  // What shipped before this: four inputs used `bg-input placeholder:text-foreground-subtle`,
  // and those two tokens are the SAME oklch value in dark mode — contrast 1.00, the hint
  // literally unreadable. A fifth set no placeholder colour and inherited the browser
  // default: 1.08.
  //
  // `--muted-foreground` alone only reached 2.15 in dark, because no single value clears
  // 3:1 against BOTH a dark `--input` (0.374) and a light one (0.869). So placeholders use
  // the `--placeholder` token (`placeholder:text-placeholder`), which is
  // `--foreground-secondary` in dark and `--muted-foreground` in light: 5.68 dark, 3.21 light.
  const MIN_CONTRAST = 3.0

  test('no invisible placeholders', async ({ page }) => {
    // `--foreground-subtle` and `--input` are the SAME oklch value in dark mode, so
    // `bg-input placeholder:text-foreground-subtle` rendered the answer box on a
    // question card as a dead grey blob: contrast 1.00, the hint literally unreadable.
    // Four inputs shipped that combination. This fails if any comes back.
    for (const path of [...SURFACES, 'peek']) {
      if (path === 'peek') await openQuestion(page)
      else {
        await page.goto(path)
        await expect(page.locator('main h1').first()).toBeVisible()
        await expect(page.getByText('Loading…')).toHaveCount(0)
      }
      const bad = await page.evaluate((MIN_CONTRAST) => {
        // Resolve ANY CSS colour (this theme is authored in oklch, which
        // getComputedStyle returns verbatim) to sRGB by letting the canvas
        // rasterise it. Parsing the string by hand silently mis-reads oklch
        // components as RGB — which is exactly how the first version of this
        // test produced meaningless ratios.
        const cvs = document.createElement('canvas')
        cvs.width = cvs.height = 1
        const ctx = cvs.getContext('2d')!
        const rgb = (c: string) => {
          ctx.clearRect(0, 0, 1, 1)
          ctx.fillStyle = '#000'
          ctx.fillStyle = c
          ctx.fillRect(0, 0, 1, 1)
          const [r, g, b] = ctx.getImageData(0, 0, 1, 1).data
          return [r, g, b]
        }
        const lum = (c: string) => {
          const [r, g, b] = rgb(c).map((v) => {
            const x = v / 255
            return x <= 0.03928 ? x / 12.92 : ((x + 0.055) / 1.055) ** 2.4
          })
          return 0.2126 * r + 0.7152 * g + 0.0722 * b
        }
        const out: string[] = []
        document.querySelectorAll('input[placeholder], textarea[placeholder]').forEach((el) => {
          const ph = getComputedStyle(el, '::placeholder').color
          let n: Element | null = el
          let bg = getComputedStyle(document.body).backgroundColor
          while (n) {
            const c = getComputedStyle(n).backgroundColor
            if (c && !/rgba\(0, 0, 0, 0\)/.test(c) && c !== 'transparent') { bg = c; break }
            n = n.parentElement
          }
          const a = lum(ph), b = lum(bg)
          const ratio = (Math.max(a, b) + 0.05) / (Math.min(a, b) + 0.05)
          if (ratio < MIN_CONTRAST) {
            out.push(`"${el.getAttribute('placeholder')}" ${ph} on ${bg} = ${ratio.toFixed(2)}`)
          }
        })
        return out
      }, MIN_CONTRAST)
      expect(bad, `unreadable placeholder(s) on ${path}`).toEqual([])
    }
  })

  test('task action controls are thumb-sized', async ({ page }) => {
    // 44px is the floor Apple and Google both publish. Phone width only: from `sm` up the
    // controls are deliberately compact (`sm:min-h-0`), and the desktop project runs this
    // file too. The actions are a row's done toggle and, in the peek, the decisions and the
    // answer box with its button.
    test.skip(test.info().project.name !== 'mobile', 'a phone-width check')
    const panel = await openQuestion(page)
    const small = await page.evaluate(() => {
      const out: string[] = []
      const controls = [
        ...document.querySelectorAll('[data-task] [data-testid^="toggle-"]'),
        ...document.querySelectorAll('[data-testid="task-decision"] button, [data-testid="task-peek"] textarea'),
        ...[...document.querySelectorAll('[data-testid="task-peek"] button')].filter((b) => b.textContent === 'Answer'),
      ]
      controls.forEach((el) => {
        const r = el.getBoundingClientRect()
        if (r.height > 0 && r.height < 44) {
          out.push(`${el.textContent || el.getAttribute('aria-label')} ${Math.round(r.width)}x${Math.round(r.height)}`)
        }
      })
      return out
    })
    await expect(panel).toBeVisible()
    expect(small, 'task action controls under 44px on a phone').toEqual([])
  })
})

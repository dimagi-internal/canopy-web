import { test, expect, type Page } from '@playwright/test'

import { seededTitle } from './fixtures'

// Asks on tasks: Ada's fleet audit (e2e/seed.py), read back as one batch and answered from
// Waiting on you. An ask is a property of a task; it is decided in the task's peek. Tasks
// are found by title, never by key (keys are numbered as the seed creates them). A test that
// decides an ask decides its own seeded one (`seededTitle`), so the rest stay as seeded.

const BATCH = 'fleet-audit-2026-07-14'
const DISCARD = 'hal: discard 81 junk/stale unread emails'
const LILY = 'hal: ONE buried HUMAN email — Lily Olson'
const QUESTION = 'hal: should the 81 be archived or deleted?'

// A task's row, by its exact title (a seeded copy's title extends the original's).
const row = (page: Page, title: string) =>
  page.locator('[data-task]').filter({ has: page.getByText(title, { exact: true }) })

// The write a click in the peek makes, so a test reads the result only once it is saved.
const saved = (page: Page) =>
  page.waitForResponse((r) => r.request().method() !== 'GET' && /\/api\/.*tasks\//.test(r.url()))

async function peek(page: Page, title: string) {
  await row(page, title).getByRole('button', { name: title, exact: true }).click()
  const panel = page.getByTestId('task-peek')
  await expect(panel.getByRole('heading', { level: 1, name: title })).toBeVisible()
  return panel
}

test('a batch lists its asks, each marked with what it asks', async ({ page }) => {
  await page.goto(`/w/dimagi/agents/ada/tasks?batch=${BATCH}`)
  await expect(row(page, DISCARD)).toContainText('Decide')
  await expect(row(page, LILY)).toContainText('Decide')
  await expect(row(page, QUESTION)).toContainText('Question')
  // No DDD chrome anywhere near it.
  await expect(page.getByText('DDD runs, grouped by narrative')).toHaveCount(0)
})

test('an old /items batch link still opens its sitting', async ({ page }) => {
  await page.goto(`/w/dimagi/agents/ada/items?batch=${BATCH}`)
  await expect(page).toHaveURL(new RegExp(`/agents/ada/tasks\\?batch=${BATCH}$`))
  await expect(row(page, LILY)).toBeVisible()
})

test('a batch permalink still shows what it declined', async ({ page }) => {
  // ?batch= names one sitting and is opened to read back what was decided, so it is not
  // narrowed to open tasks.
  await page.goto('/w/dimagi/agents/ada/tasks?batch=fleet-audit-2026-06-30')
  await expect(row(page, 'hal: an old finding nobody needs to see again')).toBeVisible()
})

test("a review's peek says what it asks and offers the decisions", async ({ page }) => {
  await page.goto('/w/dimagi/agents/ada/tasks?waiting=me')
  const panel = await peek(page, LILY)
  await expect(panel).toContainText('Asks for your decision')
  await expect(panel).toContainText('A real person who never got an answer.')
  for (const name of ['Start now', 'Accept', 'Backlog', 'Snooze', 'Decline']) {
    await expect(panel.getByRole('button', { name, exact: true })).toBeVisible()
  }
})

test('starting a review now takes it off Waiting on you', async ({ page }) => {
  const mine = seededTitle('e2e: a review to start now')
  await page.goto('/w/dimagi/agents/ada/tasks?waiting=me')
  const panel = await peek(page, mine)
  const [res] = await Promise.all([saved(page), panel.getByRole('button', { name: 'Start now', exact: true }).click()])
  expect(res.ok()).toBeTruthy()
  await page.goto('/w/dimagi/agents/ada/tasks?waiting=me')
  await expect(row(page, DISCARD)).toBeVisible()
  await expect(row(page, mine)).toHaveCount(0)
})

test('answering a question closes the ask', async ({ page }) => {
  const mine = seededTitle('e2e: a question to answer')
  await page.goto('/w/dimagi/agents/ada/tasks?waiting=me')
  const panel = await peek(page, mine)
  await expect(panel).toContainText('Archive or delete?')
  await panel.getByRole('textbox', { name: 'Answer' }).fill('Archive them.')
  await panel.getByRole('button', { name: 'Answer', exact: true }).click()
  await expect(panel.getByText('Archive them.')).toBeVisible()
  // The answer closes the ask: the peek stops asking once the server says so.
  await expect(panel.getByText('Asks you a question')).toHaveCount(0)
  await page.goto('/w/dimagi/agents/ada/tasks?waiting=me')
  await expect(row(page, DISCARD)).toBeVisible()
  await expect(row(page, mine)).toHaveCount(0)
})

test('declining a review closes it', async ({ page }) => {
  const mine = seededTitle('e2e: a review to decline')
  await page.goto('/w/dimagi/agents/ada/tasks?waiting=me')
  const panel = await peek(page, mine)
  const [res] = await Promise.all([saved(page), panel.getByRole('button', { name: 'Decline', exact: true }).click()])
  expect(res.ok()).toBeTruthy()
  await page.goto('/w/dimagi/agents/ada/tasks?waiting=me')
  await expect(row(page, DISCARD)).toBeVisible()
  await expect(row(page, mine)).toHaveCount(0)
})

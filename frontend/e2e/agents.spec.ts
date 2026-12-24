import { test, expect, type Page } from '@playwright/test'

import { seededTitle } from './fixtures'

// An agent's pages, against the seed (e2e/seed.py): Echo has project P1 "Connect stories"
// with two of its five tasks; Ada has three open asks. Tasks are found by title, never by
// key: keys are numbered per workspace as the seed creates them.

// A task's row, by its exact title (a seeded copy's title extends the original's).
const row = (page: Page, title: string) =>
  page.locator('[data-task]').filter({ has: page.getByText(title, { exact: true }) })

async function peek(page: Page, title: string) {
  await row(page, title).getByRole('button', { name: title, exact: true }).click()
  const panel = page.getByTestId('task-peek')
  await expect(panel.getByRole('heading', { level: 1, name: title })).toBeVisible()
  return panel
}

test('agents list shows the Echo agent', async ({ page }) => {
  await page.goto('/w/dimagi/agents')
  await expect(page.getByText('Echo').first()).toBeVisible()
})

test('legacy /agents redirects to the active workspace', async ({ page }) => {
  await page.goto('/agents')
  await expect(page).toHaveURL(/\/w\/dimagi\/agents$/)
  await expect(page.getByText('Echo').first()).toBeVisible()
})

test("an agent's rail links its sections", async ({ page }) => {
  await page.goto('/w/dimagi/agents/echo')
  for (const section of ['overview', 'projects', 'tasks', 'turns', 'triggers', 'skills', 'settings']) {
    await expect(page.locator(`a[href$="/agents/echo/${section}"]`)).toBeVisible()
  }
})

test('an agent opens on its overview', async ({ page }) => {
  await page.goto('/w/dimagi/agents/echo')
  await expect(page).toHaveURL(/\/agents\/echo\/overview$/)
  await expect(page.getByRole('button', { name: 'Ask Echo' }).first()).toBeVisible()
  await expect(page.getByText('Nothing from Echo is waiting on you.')).toBeVisible()
})

test("a project page shows that project's tasks", async ({ page }) => {
  await page.goto('/w/dimagi/agents/echo/projects/P1')
  await expect(page.getByRole('heading', { level: 1, name: 'Connect stories' })).toBeVisible()
  await expect(page.getByText('PRIDE cholera story')).toBeVisible()
  await expect(page.getByText('Ideas backlog upkeep')).toBeVisible()
  await expect(page.getByText('ZEGCAWIS polio AFP story')).toHaveCount(0) // a one-off, not in P1
})

test('old addresses land on their successors', async ({ page }) => {
  await page.goto('/w/dimagi/agents/echo/work-products')
  await expect(page).toHaveURL(/\/agents\/echo\/projects$/)
  await page.goto('/w/dimagi/agents/echo/work')
  await expect(page).toHaveURL(/\/agents\/echo\/tasks/)
  await page.goto('/w/dimagi/agents/echo/syncs')
  await expect(page).toHaveURL(/\/agents\/echo\/turns#status-reports$/)
})

test('status reports list the sync with its self-grades', async ({ page }) => {
  await page.goto('/w/dimagi/agents/echo/turns#status-reports')
  await expect(page.getByText('Manager sync 1')).toBeVisible()
  await expect(page.getByText(/C\+/)).toBeVisible()
})

test('skills section lists the catalog', async ({ page }) => {
  await page.goto('/w/dimagi/agents/echo/skills')
  await expect(page.getByText('email-communicator')).toBeVisible()
})

test('Waiting on you lists the asks waiting on you, and nothing else', async ({ page }) => {
  await page.goto('/w/dimagi/agents/ada/tasks?waiting=me')
  await expect(row(page, 'hal: discard 81 junk/stale unread emails')).toContainText('Decide')
  await expect(row(page, 'hal: should the 81 be archived or deleted?')).toContainText('Question')
  // Echo's tasks ask nothing, so none of them waits on the e2e user.
  await page.goto('/w/dimagi/agents/echo/tasks?waiting=me')
  await expect(page.getByRole('tab', { name: /^Waiting on you/ })).toHaveAttribute('aria-selected', 'true')
  await expect(page.getByRole('tab', { name: /^Waiting on you/ })).toHaveText(/0$/)
  await expect(row(page, 'PRIDE cholera story')).toHaveCount(0)
})

test('the task table lists open tasks with their project; Done lists finished ones', async ({ page }) => {
  await page.goto('/w/dimagi/agents/echo/tasks')
  for (const title of ['ZEGCAWIS polio AFP story', 'Brand-voice loop', 'PRIDE cholera story', 'Ideas backlog upkeep']) {
    await expect(row(page, title)).toBeVisible()
  }
  await expect(row(page, 'PRIDE cholera story')).toContainText('Connect stories')
  await expect(row(page, 'Agent workspace shipped')).toHaveCount(0)
  await page.goto('/w/dimagi/agents/echo/tasks?view=done')
  await expect(row(page, 'Agent workspace shipped')).toBeVisible()
})

test("a suggested task's peek gives its rationale and links its source", async ({ page }) => {
  await page.goto('/w/dimagi/agents/echo/tasks')
  const panel = await peek(page, 'ZEGCAWIS polio AFP story')
  await expect(panel).toContainText('Strong near-miss')
  await expect(panel.getByRole('link', { name: 'Source', exact: true })).toHaveAttribute('href', 'https://example.com/zegcawis')
})

test('a reply lands in the task activity for the agent to read', async ({ page }, testInfo) => {
  const words = `Start with the last three edits (attempt ${testInfo.retry + 1}).`
  await page.goto('/w/dimagi/agents/echo/tasks')
  const panel = await peek(page, 'Brand-voice loop')
  await panel.getByRole('textbox', { name: 'Reply' }).fill(words)
  await panel.getByRole('button', { name: 'Reply', exact: true }).click()
  await expect(panel.getByText(words)).toBeVisible()
})

test('mark done moves an open task to Done', async ({ page }) => {
  const mine = seededTitle('e2e: a task to mark done')
  await page.goto('/w/dimagi/agents/echo/tasks')
  // The row changes at once, before the server has the change: a reload then would drop it.
  const saved = page.waitForResponse((r) => r.request().method() === 'PATCH' && r.url().includes('/tasks/'))
  await row(page, mine).getByRole('button', { name: /^Mark .* done$/ }).click()
  // It stays where it was, with an undo, until the list is read again…
  await expect(row(page, mine).getByRole('button', { name: /^Undo/ })).toBeVisible()
  expect((await saved).ok()).toBe(true)
  await page.reload()
  await expect(row(page, 'PRIDE cholera story')).toBeVisible()
  await expect(row(page, mine)).toHaveCount(0)
  // …and is under Done.
  await page.goto('/w/dimagi/agents/echo/tasks?view=done')
  await expect(row(page, mine)).toBeVisible()
})

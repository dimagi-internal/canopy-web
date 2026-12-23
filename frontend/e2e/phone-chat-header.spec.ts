import { api, expect, test } from './fixtures'

// On a phone the chat's ⋯ menu (close, share, move) stays on the screen whatever else the
// header says: a long title, and a status that names the fleet and machine.
// PHONE_SHOTS=<dir> also saves a screenshot, for a PR's before/after.

test.use({ viewport: { width: 390, height: 844 } })

test('a long title and a long status leave the session menu in reach', async ({ page }) => {
  const { id } = await api(page, 'POST', '/api/canopy-sessions/', { agent_slug: 'echo', workspace: 'dimagi' })
  await page.route(
    (url) => url.pathname.replace(/\/$/, '') === `/api/canopy-sessions/${id}`,
    async (route) => {
      if (route.request().method() !== 'GET') return route.fallback()
      const response = await route.fetch()
      await route.fulfill({
        response,
        json: {
          ...(await response.json()),
          title: 'Clarify the vault keys warning and the runner update that removed the command',
          runner_name: 'example-fleet-1-0a1b2c3d4e5f60718',
          runner_location: 'cloud',
          runner_fleet: { id: 'f1', name: 'example-fleet-1', workspace: 'dimagi', instance_id: 'i-0a1b2c3d4e5f60718' },
        },
      })
    },
  )
  // The address Slack, push and mail links carry opens it in /ide.
  await page.goto(`/w/dimagi/sessions/${id}`)
  await expect(page).toHaveURL(new RegExp(`/ide/${id}$`))
  await expect(page.getByTestId('chat-runner-fleet')).toBeVisible()
  await expect(page.getByTestId('session-title')).toContainText('Clarify the vault keys')
  if (process.env.PHONE_SHOTS) await page.screenshot({ path: `${process.env.PHONE_SHOTS}/chat-header.png` })

  const menu = page.getByRole('button', { name: 'Session actions' })
  const box = await menu.boundingBox()
  expect(box!.x + box!.width).toBeLessThanOrEqual(390)
  expect((await page.getByTestId('session-title').boundingBox())!.width).toBeGreaterThan(150)
  await menu.click()
  await expect(page.getByRole('menuitem', { name: /close/i }).first()).toBeVisible()
})

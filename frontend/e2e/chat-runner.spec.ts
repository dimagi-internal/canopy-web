import { api, expect, test } from './fixtures'
import type { Page } from '@playwright/test'

/**
 * A chat with a runner behind it, in a real browser.
 *
 * `e2e/fake_runner.py` answers every send the way a production runner does —
 * claim, a real Claude transcript, rows shipped with `canopy_transcript` — so
 * these drive the server's ingest, the socket, the reducer and the rendering as
 * they run for a person. The message text picks what the agent does
 * (`e2e:tools N`, `e2e:slow N`, `e2e:hang`, `e2e:newfile`; see the runner).
 *
 * Each check is something a person sees: the reply shows up once and in order,
 * the view sits at the newest message, a finished turn stops saying it is
 * working, history you loaded survives a dropped connection.
 */

const WS = 'dimagi'

async function newSession(page: Page): Promise<string> {
  return (await api(page, 'POST', '/api/canopy-sessions/', { agent_slug: 'echo', workspace: WS })).id
}

const sessionUrl = (id: string) => `/w/${WS}/sessions/${id}`

/** Send through the API (not the composer) and wait for the runner to finish the turn. */
async function sendAndSettle(page: Page, id: string, text: string) {
  const { turn_id } = await api(page, 'POST', `/api/canopy-sessions/${id}/send`,
    { text, client_id: `api-${Date.now()}-${Math.random()}` })
  await expect.poll(async () => (await api(page, 'GET', `/api/harness/turns/${turn_id}`)).status,
    { timeout: 30_000 }).toMatch(/done|failed|cancelled/)
}

async function sendFromComposer(page: Page, text: string) {
  const box = page.getByTestId('composer')
  await box.fill(text)
  await box.press('Enter')
}

/** The transcript is scrolled to its newest content. */
async function atBottom(page: Page): Promise<boolean> {
  return page.getByTestId('chat-scroll').evaluate(
    (el) => el.scrollHeight - el.scrollTop - el.clientHeight <= 2)
}

const transcript = (page: Page) => page.getByTestId('chat-scroll')

test.describe('chat with a runner', () => {
  test('a reply arrives live, once, after what was asked', async ({ page }) => {
    const id = await newSession(page)
    await page.goto(sessionUrl(id))
    await expect(page.getByTestId('composer')).toBeVisible()
    await sendFromComposer(page, 'hello there')

    const reply = transcript(page).getByText('echo: hello there')
    await expect(reply).toBeVisible({ timeout: 20_000 })
    await expect(transcript(page).getByText('hello there', { exact: true })).toHaveCount(1)
    const text = await transcript(page).innerText()
    expect(text.indexOf('hello there')).toBeLessThan(text.indexOf('echo: hello there'))
  })

  test('a send pressed while the chat is still connecting goes once it connects', async ({ page }) => {
    // A slow network: the chat's socket opens three seconds after the page.
    await page.routeWebSocket(/\/ws\/canopy-sessions\//, (ws) => {
      setTimeout(() => ws.connectToServer(), 3000)
    })
    const id = await newSession(page)
    await page.goto(sessionUrl(id))
    await expect(page.getByTestId('composer')).toBeVisible()
    await sendFromComposer(page, 'sent before connecting')
    await expect(page.getByTestId('send-waiting')).toBeVisible()

    await expect(transcript(page).getByText('echo: sent before connecting')).toBeVisible({ timeout: 25_000 })
    await expect(page.getByTestId('composer')).toHaveValue('')
    await expect(transcript(page).getByText('sent before connecting', { exact: true })).toHaveCount(1)
  })

  test('a finished turn stops saying it is working', async ({ page }) => {
    const id = await newSession(page)
    await page.goto(sessionUrl(id))
    await expect(page.getByTestId('composer')).toBeVisible()
    await sendFromComposer(page, 'e2e:slow 3')

    await expect(page.getByTestId('pending-reply')).toBeVisible({ timeout: 15_000 })
    await expect(transcript(page).getByText('done after 3 tool calls')).toBeVisible({ timeout: 20_000 })
    await expect(page.getByTestId('pending-reply')).toHaveCount(0, { timeout: 10_000 })
    await expect(page.getByRole('button', { name: /^stop/i })).toHaveCount(0)
  })

  test('Stop ends a turn that would otherwise never finish', async ({ page }) => {
    const id = await newSession(page)
    await page.goto(sessionUrl(id))
    await expect(page.getByTestId('composer')).toBeVisible()
    await sendFromComposer(page, 'e2e:hang')

    await expect(page.getByTestId('pending-reply')).toBeVisible({ timeout: 15_000 })
    await page.getByRole('button', { name: 'Stop' }).click()
    await expect(page.getByTestId('pending-reply')).toHaveCount(0, { timeout: 15_000 })
    // Stop hides the pending line at once, before the server has made the turn the send asked for:
    // until it has, `turn_status` is null. A throw in a poll's callback ends the poll, so read it with `?.`.
    await expect.poll(async () => (await api(page, 'GET', `/api/canopy-sessions/${id}`)).turn_status?.state,
      { timeout: 15_000 }).toBe('cancelled')
    await expect(page.getByTestId('pending-reply')).toHaveCount(0)
  })

  test('watching a long turn keeps the view at the newest row', async ({ page }) => {
    const id = await newSession(page)
    await page.goto(sessionUrl(id))
    await expect(page.getByTestId('composer')).toBeVisible()
    await sendFromComposer(page, 'e2e:slow 8')

    await expect(transcript(page).getByText('done after 8 tool calls')).toBeVisible({ timeout: 30_000 })
    await expect.poll(() => atBottom(page)).toBe(true)
    await expect(page.getByTestId('jump-to-latest')).toHaveCount(0)
  })

  test('opening a tool-heavy chat shows what was asked, at the bottom', async ({ page }) => {
    test.setTimeout(120_000)
    const id = await newSession(page)
    for (const n of [41, 42, 43]) await sendAndSettle(page, id, `e2e:tools ${n}`)

    await page.goto(sessionUrl(id))
    await expect(transcript(page).getByText('done after 43 tool calls')).toBeVisible()
    // Each turn is 87 rows, so a 60-row tail would hold none of these asks.
    for (const n of [41, 42, 43]) {
      await expect(transcript(page).getByText(`e2e:tools ${n}`, { exact: true })).toHaveCount(1)
    }
    await expect.poll(() => atBottom(page)).toBe(true)
    await expect(page.getByTestId('jump-to-latest')).toHaveCount(0)
  })

  test('history you loaded survives a dropped connection', async ({ page, context }) => {
    test.setTimeout(180_000)
    const id = await newSession(page)
    for (const n of [1, 2, 3, 4, 5]) await sendAndSettle(page, id, `e2e:tools 40 #${n}`)

    await page.goto(sessionUrl(id))
    await expect(transcript(page).getByText('e2e:tools 40 #5', { exact: true })).toBeVisible()
    await expect(transcript(page).getByText('e2e:tools 40 #1', { exact: true })).toHaveCount(0)

    await page.getByTestId('chat-session-menu').click()
    await page.getByTestId('menu-load-all').click()
    await expect(transcript(page).getByText('e2e:tools 40 #1', { exact: true })).toHaveCount(1)

    // The outage itself lasts a while: this pause is the scenario, not a wait for something.
    await context.setOffline(true)
    await page.waitForTimeout(1500)
    await context.setOffline(false)
    await sendAndSettle(page, id, 'after the drop')
    await expect(transcript(page).getByText('echo: after the drop')).toBeVisible({ timeout: 20_000 })
    await expect(transcript(page).getByText('e2e:tools 40 #1', { exact: true })).toHaveCount(1)
  })

  test('a conversation that moves to a new transcript stays in order', async ({ page }) => {
    const id = await newSession(page)
    await page.goto(sessionUrl(id))
    await expect(page.getByTestId('composer')).toBeVisible()
    await sendFromComposer(page, 'first ask')
    await expect(transcript(page).getByText('echo: first ask')).toBeVisible({ timeout: 20_000 })
    await sendFromComposer(page, 'e2e:newfile')
    await expect(transcript(page).getByText('echo: e2e:newfile')).toBeVisible({ timeout: 20_000 })

    const order = async () => {
      const text = await transcript(page).innerText()
      return [text.indexOf('echo: first ask'), text.indexOf('echo: e2e:newfile')]
    }
    const [a, b] = await order()
    expect(a).toBeGreaterThanOrEqual(0)
    expect(a).toBeLessThan(b)

    await page.reload()
    await expect(transcript(page).getByText('echo: e2e:newfile')).toBeVisible()
    const [a2, b2] = await order()
    expect(a2).toBeLessThan(b2)
    await expect(transcript(page).getByText('echo: first ask')).toHaveCount(1)
    await expect(transcript(page).getByText('echo: e2e:newfile')).toHaveCount(1)
  })

  test('after a reset, the open chat shows what comes next, once', async ({ page }) => {
    const id = await newSession(page)
    await page.goto(sessionUrl(id))
    await expect(page.getByTestId('composer')).toBeVisible()
    await sendFromComposer(page, 'first ask')
    await expect(transcript(page).getByText('echo: first ask')).toBeVisible({ timeout: 20_000 })
    // The conversation moves to a new transcript file (a failover, a move, /clear), so
    // the rows the page holds are numbered past the ones a rebuild of that file gives.
    await sendFromComposer(page, 'e2e:newfile')
    await expect(transcript(page).getByText('echo: e2e:newfile')).toBeVisible({ timeout: 20_000 })
    await sendFromComposer(page, 'before the reset')
    await expect(transcript(page).getByText('echo: before the reset')).toBeVisible({ timeout: 20_000 })

    await page.getByTestId('chat-session-menu').click()
    await page.getByTestId('menu-reset').click()
    await expect(page.getByText(/Reset — rebuilding/)).toBeVisible()
    // Someone else speaks after the rebuild (here through the API, as a Slack reply does):
    // once the runner has shipped the dropped rows back, not after a guessed pause.
    await expect.poll(async () => {
      const { messages } = await api(page, 'GET', `/api/canopy-sessions/${id}?view=conversation`)
      return (messages as { plaintext: string }[]).some((m) => m.plaintext.includes('echo: before the reset'))
    }, { timeout: 20_000 }).toBe(true)
    await sendAndSettle(page, id, 'after the reset')

    await expect(transcript(page).getByText('echo: after the reset')).toBeVisible({ timeout: 20_000 })
    for (const words of ['before the reset', 'echo: before the reset', 'after the reset', 'echo: after the reset']) {
      await expect(transcript(page).getByText(words, { exact: true })).toHaveCount(1)
    }
    const text = await transcript(page).innerText()
    expect(text.indexOf('echo: before the reset')).toBeLessThan(text.indexOf('after the reset'))
    await expect.poll(() => atBottom(page)).toBe(true)

    // What the open tab shows is what a reload shows.
    const rows = () => page.$$eval('[data-testid="message-row"]',
      (els) => els.map((e) => `${e.getAttribute('data-role')}:${(e as HTMLElement).innerText.trim().slice(0, 40)}`))
    const live = await rows()
    await page.reload()
    await expect(transcript(page).getByText('echo: after the reset')).toBeVisible()
    expect(live).toEqual(await rows())
  })

  test('a dropped connection while your line is on its way keeps it, once, above its reply', async ({ page, context }) => {
    const id = await newSession(page)
    await page.goto(sessionUrl(id))
    await expect(page.getByTestId('composer')).toBeVisible()
    await sendFromComposer(page, 'yes')
    await expect(transcript(page).getByText('echo: yes')).toBeVisible({ timeout: 20_000 })

    // The same words again, and the connection drops while the agent works on them.
    await sendFromComposer(page, 'e2e:slow 4')
    // The outage itself lasts a while: this pause is the scenario, not a wait for something.
    await context.setOffline(true)
    await page.waitForTimeout(1500)
    await context.setOffline(false)
    await expect(transcript(page).getByText('done after 4 tool calls')).toBeVisible({ timeout: 30_000 })
    await sendFromComposer(page, 'yes')
    await expect(transcript(page).getByText('echo: yes')).toHaveCount(2, { timeout: 20_000 })

    await expect(transcript(page).getByText('e2e:slow 4', { exact: true })).toHaveCount(1)
    await expect(transcript(page).getByText('yes', { exact: true })).toHaveCount(2)
    const text = await transcript(page).innerText()
    expect(text.indexOf('e2e:slow 4')).toBeLessThan(text.indexOf('done after 4 tool calls'))

    const rows = () => page.$$eval('[data-testid="message-row"]',
      (els) => els.map((e) => `${e.getAttribute('data-role')}:${(e as HTMLElement).innerText.trim().slice(0, 40)}`))
    const live = await rows()
    await page.reload()
    await expect(transcript(page).getByText('done after 4 tool calls')).toBeVisible()
    await expect.poll(rows).toEqual(live)
  })

  test('a send from another tab shows once in both', async ({ page, context }) => {
    const id = await newSession(page)
    await page.goto(sessionUrl(id))
    const other = await context.newPage()
    await other.goto(sessionUrl(id))
    await expect(page.getByTestId('composer')).toBeVisible()
    await expect(other.getByTestId('composer')).toBeVisible()

    await sendFromComposer(page, 'from tab one')
    for (const p of [page, other]) {
      await expect(transcript(p).getByText('echo: from tab one')).toBeVisible({ timeout: 20_000 })
      await expect(transcript(p).getByText('from tab one', { exact: true })).toHaveCount(1)
    }
  })

  test('the sessions list says a working cloud session is running', async ({ page }) => {
    const id = await newSession(page)
    await api(page, 'POST', `/api/canopy-sessions/${id}/send`, { text: 'e2e:slow 10', client_id: `l-${Date.now()}` })
    await expect.poll(async () => {
      const rows = await api(page, 'GET', `/api/canopy-sessions/?workspace=${WS}`)
      return rows.find((s: { id: string }) => s.id === id)?.running
    }, { timeout: 15_000 }).toBe(true)
  })
})

test.describe('session lists', () => {
  // Every state count (running, input, held, idle) fits beside "New session":
  // they wrap on a narrow rail rather than running underneath the button.
  for (const railWidth of [400, 280]) {
    test(`/ide's header does not overlap at a ${railWidth}px rail`, async ({ page }) => {
      await page.addInitScript((w) => {
        try { localStorage.setItem('canopy.ide.v1', JSON.stringify({ railWidth: w })) } catch { /* private mode */ }
      }, railWidth)
      await page.goto('/ide')
      await expect(page.getByTestId('ide-state-totals')).toBeVisible()
      const overlaps = await page.evaluate(() => {
        const totals = document.querySelector('[data-testid="ide-state-totals"]')!.getBoundingClientRect()
        const button = [...document.querySelectorAll('button')].find((b) => /New session/.test(b.textContent ?? ''))!
        const r = button.getBoundingClientRect()
        return totals.right > r.left + 1 && totals.top < r.bottom && totals.bottom > r.top
      })
      expect(overlaps).toBe(false)
    })
  }

  // The title comes first: the reason beside it takes only the room the title leaves.
  for (const why of ['1 managed session running', 'waiting for a-runner-with-a-long-name']) {
    test(`/ide keeps a row's title beside "${why}"`, async ({ page }) => {
      const id = await newSession(page)
      await page.addInitScript(() => {
        try { localStorage.setItem('canopy.ide.v1', JSON.stringify({ railWidth: 400 })) } catch { /* private mode */ }
      })
      await page.route(/\/api\/me\/sessions\//, async (route) => {
        const res = await route.fetch()
        const rows = (await res.json()) as { id: string }[]
        await route.fulfill({
          response: res,
          json: rows.map((r) => r.id !== id ? r : {
            ...r, title: 'Quarterly plan', runner_name: 'a-runner-with-a-long-name',
            attention: { move: 'working', why, qualifier: '', blocking: false, unseen: false },
          }),
        })
      })
      await page.goto('/ide')
      const title = page.getByTestId(`ide-row-${id}`).getByText('Quarterly plan', { exact: true })
      await expect(page.getByTestId(`ide-why-${id}`)).toHaveText(why)
      // Text squeezed to nothing is still in the DOM, so measure it.
      expect(await title.evaluate((el) => el.getBoundingClientRect().width)).toBeGreaterThan(50)
    })
  }
})

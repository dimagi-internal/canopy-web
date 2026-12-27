import { api, expect, seeded, test, withAuthenticator } from './fixtures'
import type { Page } from '@playwright/test'

// An app with an encrypted collection (docs/architecture/app-encryption.md), as two people meet it: real passkeys,
// real crypto in the browser, the real API. The first sets the encryption up and writes; the server is asked what it
// holds; the second, who has the app's role, reads nothing until the first lets them in; a new version opens nothing
// until a holder accepts it; and a holder whose role is taken away is left out of the changed key.

const SECRET = 'plaintext-marker-e2e'

const PAGE_JS = `
const { ready } = canopy
ready.then(async ({ app }) => {
  const show = async () => {
    try {
      const rows = await app.query('entry')
      document.querySelector('p').textContent = 'rows: ' + rows.map((r) => r.title).join('|')
    } catch (e) { document.querySelector('p').textContent = 'error: ' + e.message }
  }
  document.querySelector('button').addEventListener('click', async () => {
    await app.act('add_entry', { input: { title: '${SECRET}' } })
    await show()
  })
  await show()
})
`

const release = (key: string, version: string, heading: string, fixtures = {}) => ({
  manifest: {
    fixtures,
    key, name: 'Ledger e2e', version,
    roles: { keeper: { description: 'Reads and writes the ledger' } },
    collections: { entry: { read: 'keeper', encrypted: true, fields: { title: { type: 'text', required: true } } } },
    actions: { add_entry: { role: 'keeper', op: 'create', collection: 'entry', input: ['title'] } },
    pages: [{ slug: 'home', title: 'Home', audience: 'member', role: 'keeper', kind: 'bundle', entry: 'home/index.html' }],
  },
  files: [
    { path: 'home/index.html', text: `<!doctype html><html><body><h1>${heading}</h1><button>Add</button><p>…</p><script src="home.js"></script></body></html>` },
    { path: 'home/home.js', text: PAGE_JS },
  ],
})

/** A passkey, a vault key it opens, and the recovery code that whoever sets an app's encryption up needs. */
async function hasVaultKey(page: Page, { recovery }: { recovery: boolean }) {
  await withAuthenticator(page, true)
  await page.goto('/settings#passkeys')
  await page.getByTestId('passkey-register').click()
  await expect(page.getByTestId('passkey-add-another')).toBeVisible()
  await page.goto('/settings#vault-key')
  await page.reload()
  await page.getByTestId('new-key-open').click()
  await page.getByTestId('new-key-without').check()
  await page.getByTestId('new-key-create').click()
  await expect(page.getByTestId('new-key')).toBeHidden({ timeout: 20_000 })
  if (!recovery) return
  await page.reload()
  await page.getByTestId('security-recovery-create').click()
  await page.getByTestId('security-recovery-saved').check({ timeout: 20_000 })
  await page.getByTestId('security-recovery-keep').click()
  await expect(page.getByTestId('security-recovery-ok')).toBeVisible({ timeout: 20_000 })
}

test('an encrypted app: set up, written, let in, updated and re-keyed, with nothing readable on the server', async ({ signedIn }) => {
  test.setTimeout(180_000)
  const [first, second] = [seeded('app-key-first'), seeded('app-key-second')]
  const a = await (await signedIn(first)).newPage()
  const b = await (await signedIn(second)).newPage()
  await hasVaultKey(a, { recovery: true })
  await hasVaultKey(b, { recovery: false })

  const key = `enc-${Date.now().toString(36)}`
  const at = `/api/workspace-apps/dimagi/${key}`
  await api(a, 'POST', '/api/workspace-apps/dimagi/', release(key, '1', 'One'))
  try {
    await api(a, 'POST', `${at}/grants`, { email: `e2e-${first}@dimagi.com`, role: 'keeper' })
    const theirs = await api(a, 'POST', `${at}/grants`, { email: `e2e-${second}@dimagi.com`, role: 'keeper' })
    const home = `/w/dimagi/apps/${key}/home`
    const text = (p: Page) => p.frameLocator('iframe[title="Home"]').locator('p')

    // The first person sets it up and writes a record.
    await a.goto(home)
    await a.getByTestId('app-key-setup').click()
    await expect(text(a)).toHaveText('rows:', { timeout: 20_000 })
    await a.frameLocator('iframe[title="Home"]').getByRole('button', { name: 'Add' }).click()
    await expect(text(a)).toHaveText(`rows: ${SECRET}`)

    // What the server gives back, to the very person who wrote it, is ciphertext, here and in the history.
    const stored = await api(a, 'GET', `${at}/query?collection=entry`)
    expect(stored).toHaveLength(1)
    expect(stored[0]._sealed).toMatch(/^zk1:/)
    const history = await api(a, 'GET', `${at}/records/${stored[0].id}/history`)
    expect(JSON.stringify([stored, history])).not.toContain(SECRET)

    // A reload forgets the key; one touch opens it again.
    await a.reload()
    await expect(a.getByTestId('app-key-unlock')).toBeVisible()
    await expect(a.locator('iframe[title="Home"]')).toHaveCount(0)
    await a.getByTestId('app-key-unlock').click()
    await expect(text(a)).toHaveText(`rows: ${SECRET}`, { timeout: 20_000 })

    // The second has the role, and that opens nothing.
    await b.goto(home)
    await expect(b.getByTestId('app-key-gate')).toContainText('Waiting to be let in')
    await expect(b.getByTestId('app-key-gate')).toContainText(`e2e-${first}@dimagi.com`)
    await expect(b.locator('iframe[title="Home"]')).toHaveCount(0)

    // The first lets them in, having checked whose key it is.
    await a.getByTestId('app-key-waiting').getByRole('button', { name: 'Let them in' }).click()
    await expect(a.getByTestId('person-trust')).toContainText('the key to this app’s data')
    await a.getByTestId('person-trust-ok').click()
    await expect(a.getByTestId('app-key-waiting')).toHaveCount(0, { timeout: 20_000 })
    await b.getByTestId('app-key-recheck').click()
    await b.getByTestId('app-key-unlock').click()
    await expect(text(b)).toHaveText(`rows: ${SECRET}`, { timeout: 20_000 })

    // A new version: its code runs only once a holder accepts it, and that covers the other.
    await api(a, 'POST', `${at}/versions`, release(key, '2', 'Two'))
    await b.reload()
    await b.getByTestId('app-key-unlock').click()
    await expect(b.getByTestId('app-key-gate')).toContainText('Version 2 is new', { timeout: 20_000 })
    await expect(b.locator('iframe[title="Home"]')).toHaveCount(0)
    await b.getByTestId('app-key-approve').click()
    await expect(b.frameLocator('iframe[title="Home"]').locator('h1')).toHaveText('Two', { timeout: 20_000 })
    await a.reload()
    await a.getByTestId('app-key-unlock').click()
    await expect(text(a)).toHaveText(`rows: ${SECRET}`, { timeout: 20_000 })

    // The second loses the role: the first is told to change the key, and does.
    await api(a, 'DELETE', `${at}/grants/${theirs.id}`)
    await a.reload()
    await a.getByTestId('app-key-unlock').click()
    await expect(a.getByTestId('app-key-rotate')).toBeVisible({ timeout: 20_000 })
    await a.getByTestId('app-key-change').click()
    await expect(a.getByTestId('app-key-rotate')).toHaveCount(0, { timeout: 20_000 })
    await expect(a.getByTestId('app-key-status')).toHaveText('Encrypted. Opens for you only.', { timeout: 20_000 })
    const [moved] = await api(a, 'GET', `${at}/query?collection=entry`)
    expect(moved._dk).toBe(2)
    expect(moved._sealed).not.toBe(stored[0]._sealed)
    await a.getByTestId('app-key-lock').click()
    await a.getByTestId('app-key-unlock').click()
    await expect(text(a)).toHaveText(`rows: ${SECRET}`, { timeout: 20_000 })

    // Now the only holder, they replace their own vault key: the app's data comes with them.
    await a.goto('/settings#vault-key')
    await a.reload()
    await a.getByTestId('new-key-open').click()
    await expect(a.getByTestId('new-key-apps')).toContainText('only you can open it')
    await a.getByTestId('new-key-without').check()
    await expect(a.getByTestId('new-key-lose-apps')).toBeVisible()
    await expect(a.getByTestId('new-key-create')).toBeDisabled()
    await a.getByTestId('new-key-carry').check()
    await a.getByTestId('new-key-create').click()
    await expect(a.getByTestId('new-key')).toBeHidden({ timeout: 30_000 })
    await a.goto(home)
    await a.getByTestId('app-key-unlock').click()
    await expect(text(a)).toHaveText(`rows: ${SECRET}`, { timeout: 20_000 })

    // Left alone, it locks itself.
    await a.clock.install()
    await a.reload()
    await a.getByTestId('app-key-unlock').click()
    await expect(text(a)).toHaveText(`rows: ${SECRET}`, { timeout: 20_000 })
    await a.clock.fastForward('16:00')
    await expect(a.getByTestId('app-key-gate')).toContainText('Locked after 15 minutes without use')
    await expect(a.locator('iframe[title="Home"]')).toHaveCount(0)
  } finally {
    await api(a, 'DELETE', at)
  }
})

test('practice: someone with no role in an encrypted app tries it and its locking screens, all in their browser', async ({ signedIn }) => {
  const page = await (await signedIn(seeded('app-practice'))).newPage()
  await page.goto('/')
  const key = `prac-${Date.now().toString(36)}`
  const at = `/api/workspace-apps/dimagi/${key}`
  await api(page, 'POST', '/api/workspace-apps/dimagi/', release(key, '1', 'One', { entry: [{ title: 'made-up row' }] }))
  try {
    const text = page.frameLocator('iframe[title="Home"]').locator('p')
    await page.goto(`/w/dimagi/apps/${key}`)
    await page.getByTestId('app-practice').click()
    await expect(page.getByTestId('test-copy-banner')).toContainText('PRACTICE')
    await expect(text).toHaveText('rows: made-up row', { timeout: 20_000 })

    // What they add is in this page only: every request that left it is searched for the words.
    const sent: string[] = []
    page.on('request', (r) => sent.push(r.url() + (r.postData() ?? '')))
    await page.frameLocator('iframe[title="Home"]').getByRole('button', { name: 'Add' }).click()
    await expect(text).toHaveText(`rows: ${SECRET}|made-up row`)
    expect(sent.join()).not.toContain(SECRET)

    // The real locking screens, with test keys and no passkey asked.
    await page.getByTestId('locking-scenario').selectOption('setup')
    await page.getByTestId('app-key-setup').click()
    await expect(text).toHaveText('rows: made-up row', { timeout: 20_000 })
    await page.getByTestId('locking-scenario').selectOption('admit')
    await page.getByTestId('app-key-unlock').click()
    await page.getByRole('button', { name: 'Let them in' }).click()
    await page.getByTestId('person-trust-ok').click()
    await expect(page.getByTestId('app-key-status')).toContainText('made-up colleague', { timeout: 20_000 })

    // Started empty, then left.
    await page.getByTestId('practice-restart').click()
    await expect(text).toHaveText('rows:', { timeout: 20_000 })
    await page.getByTestId('practice-leave').click()
    await expect(page.getByTestId('test-copy-banner')).toHaveCount(0)
    await expect(page.getByTestId('app-practice')).toBeVisible()
  } finally {
    await api(page, 'DELETE', at)
  }
})

import fs from 'fs'
import path from 'path'
import { fileURLToPath } from 'url'
import { test as base, expect, type BrowserContext, type CDPSession, type Page, type TestInfo } from '@playwright/test'

// What the specs share: the seeded sign-ins in `.auth/`, the API with CSRF, a virtual
// authenticator, and a `signedIn` fixture whose browser contexts close with the test.
// Import `test` and `expect` from here, not from '@playwright/test'.

const here = path.dirname(fileURLToPath(import.meta.url))
const BASE_URL = 'http://localhost:3000'

/** A file the seeds wrote into `.auth/` (a session key, a Secret Key). */
export const readAuth = (file: string) => fs.readFileSync(path.join(here, '.auth', `${file}.txt`), 'utf8').trim()

/** The session cookie for a seeded sign-in. */
export const sessionCookie = (file: string) => ({
  name: 'sessionid', value: readAuth(file),
  domain: 'localhost', path: '/', expires: Math.floor(Date.now() / 1000) + 86400,
  httpOnly: true, secure: false, sameSite: 'Lax' as const,
})

/** Copies of each stateful scenario's people the seeds make (SEEDED_ATTEMPTS in seed.py and
 *  seed_connect.py): one per attempt, as many as the config's CI retries allow. */
export const SEEDED_ATTEMPTS = 2

/** The seeded name this attempt uses. A scenario that changes its person (replaces their key,
 *  registers a passkey, connects their agent) cannot run again on the same one, so a retry takes
 *  the next copy: `vault-prf` first, then `vault-prf-r1`. */
export function seeded(name: string, testInfo: TestInfo = test.info()): string {
  const attempt = testInfo.retry
  if (attempt >= SEEDED_ATTEMPTS) {
    throw new Error(`attempt ${attempt + 1} of "${name}" has no seeded copy: seed more (SEEDED_ATTEMPTS)`)
  }
  return attempt === 0 ? name : `${name}-r${attempt}`
}

/** The seeded task title this attempt uses (seed.py's TASK_ATTEMPTS copies): a test that
 *  decides or finishes a task takes "<title>" first, then "<title> (r1)" on a retry. */
export function seededTitle(title: string, testInfo: TestInfo = test.info()): string {
  const name = seeded('t', testInfo)
  return name === 't' ? title : `${title} (${name.slice(2)})`
}

/** `/api/csrf/` sets Django's CSRF cookie; a write needs it echoed back. */
export async function csrf(page: Page): Promise<string> {
  await page.request.get('/api/csrf/')
  return (await page.context().cookies()).find((c) => c.name === 'csrftoken')?.value ?? ''
}

/** A call to the API as the page's person; fails the test on anything but 2xx. */
export async function api(page: Page, method: 'GET' | 'POST' | 'DELETE', url: string, data?: unknown) {
  const res = await page.request.fetch(url, {
    method, data, headers: { 'X-CSRFToken': await csrf(page), 'Content-Type': 'application/json' },
  })
  expect(res.ok(), `${method} ${url} → ${res.status()} ${await res.text()}`).toBeTruthy()
  return res.status() === 204 ? null : res.json()
}

/** A one-page PDF, each entry `[x, y from the bottom, text]`: made up here, so no real document is in the repo. */
export function makePdf(texts: [number, number, string][]): string {
  const body = texts.map(([x, y, t]) => `BT /F1 10 Tf ${x} ${y} Td (${t}) Tj ET`).join('\n')
  const objects = ['<< /Type /Catalog /Pages 2 0 R >>', '<< /Type /Pages /Kids [4 0 R] /Count 1 >>',
    '<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>',
    '<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Contents 5 0 R /Resources << /Font << /F1 3 0 R >> >> >>',
    `<< /Length ${body.length} >>\nstream\n${body}\nendstream`]
  let out = '%PDF-1.4\n'
  const at = objects.map((o, i) => { const pos = out.length; out += `${i + 1} 0 obj\n${o}\nendobj\n`; return pos })
  const xref = out.length
  out += `xref\n0 6\n0000000000 65535 f \n${at.map((n) => `${String(n).padStart(10, '0')} 00000 n \n`).join('')}`
  return `${out}trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n${xref}\n%%EOF`
}

const authenticators = new WeakMap<Page, { cdp: CDPSession; id: string }>()

async function addAuthenticator(cdp: CDPSession, prf: boolean): Promise<string> {
  const { authenticatorId } = await cdp.send('WebAuthn.addVirtualAuthenticator', { options: {
    protocol: 'ctap2', ctap2Version: 'ctap2_1', transport: 'internal', hasResidentKey: true,
    hasUserVerification: true, isUserVerified: true, automaticPresenceSimulation: true, hasPrf: prf,
  } })
  return authenticatorId
}

/** A virtual authenticator on the page. `hasPrf: false` behaves like a password manager's
 *  passkey: it signs, but gives no PRF output, so it cannot hold a vault key. */
export async function withAuthenticator(page: Page, prf: boolean) {
  const cdp = await page.context().newCDPSession(page)
  await cdp.send('WebAuthn.enable')
  authenticators.set(page, { cdp, id: await addAuthenticator(cdp, prf) })
}

/** The same passkey, now giving no PRF output: it said it could at registration, or never
 *  said (a password manager's), so only an actual unlock finds out. Its PRF output does not
 *  survive the move, so nothing can reopen a PRF seal in the new authenticator. */
export async function passkeyStopsGivingPrf(page: Page) {
  const { cdp, id } = authenticators.get(page)!
  const { credentials } = await cdp.send('WebAuthn.getCredentials', { authenticatorId: id })
  await cdp.send('WebAuthn.removeVirtualAuthenticator', { authenticatorId: id })
  const next = await addAuthenticator(cdp, false)
  for (const credential of credentials) await cdp.send('WebAuthn.addCredential', { authenticatorId: next, credential })
  authenticators.set(page, { cdp, id: next })
}

type Fixtures = {
  /** A new browser context signed in as a seeded person, closed when the test ends. A context
   *  left open keeps its pages live (sockets, polls) for every later test in the worker. */
  signedIn: (file: string) => Promise<BrowserContext>
}

export const test = base.extend<Fixtures>({
  // Playwright's fixture callback, named `provide` rather than its usual `use` so the React
  // hooks lint does not read it as a hook.
  signedIn: async ({ browser }, provide) => {
    const made: BrowserContext[] = []
    await provide(async (file) => {
      const context = await browser.newContext({
        baseURL: BASE_URL, storageState: { cookies: [sessionCookie(file)], origins: [] },
      })
      made.push(context)
      return context
    })
    await Promise.all(made.map((c) => c.close()))
  },
})

export { expect }

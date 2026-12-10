import { describe, expect, it, vi } from 'vitest'
import { BrowserError, ExtensionLink } from './extensionBridge'
import { ExtensionClient, panelTransport, SIGN_IN_TIMEOUT_MS, tabTransport } from './extensionClient'

const ORIGIN = 'chrome-extension://lkbpnpoflndilnhefmhjpmdibdcopcfo'

describe('panel transport', () => {
  function panel() {
    const parent = {}
    const posted: Record<string, unknown>[] = []
    const timers: { ms: number }[] = []
    const link = new ExtensionLink([ORIGIN], {
      parent, ancestor: ORIGIN, post: (m) => posted.push(m), newId: () => 'id1',
      setTimeout: (_fn, ms) => { timers.push({ ms }); return 1 }, clearTimeout: () => {},
    })
    const answer = (data: Record<string, unknown>) => link.receive({ source: parent, origin: ORIGIN, data: { type: 'canopy-ext:response', v: 1, id: 'id1', ...data } })
    return { client: new ExtensionClient(() => panelTransport(link)), posted, timers, answer }
  }

  it('sends the wire message with an id and reads the response', async () => {
    const { client, posted, answer } = panel()
    const p = client.token('salesforce', { fresh: true })
    expect(posted[0]).toEqual({ type: 'canopy-ext:token', v: 1, id: 'id1', provider: 'salesforce', fresh: true })
    answer({ ok: true, result: { token: '00D!x', account: 'jj@x.org', extra: { instanceUrl: 'https://d.my.salesforce.com' } } })
    await expect(p).resolves.toEqual({ token: '00D!x', account: 'jj@x.org', extra: { instanceUrl: 'https://d.my.salesforce.com' } })
  })

  it('sign_in carries the click and waits for the consent window', async () => {
    const { client, posted, timers, answer } = panel()
    const p = client.signIn('google')
    expect(posted[0]).toMatchObject({ type: 'canopy-ext:sign_in', provider: 'google', click: true })
    expect(timers[0].ms).toBe(SIGN_IN_TIMEOUT_MS)
    answer({ ok: true, result: { signedIn: true, account: 'jj@dimagi.com' } })
    await expect(p).resolves.toEqual({ signedIn: true, account: 'jj@dimagi.com' })
  })

  it("the extension's refusal keeps its code", async () => {
    const { client, answer } = panel()
    const p = client.token('google')
    answer({ ok: false, error: { code: 'signed_out', message: 'Not signed in' } })
    await expect(p).rejects.toMatchObject({ code: 'signed_out' })
  })
})

describe('tab transport', () => {
  it('asks each allowed id; the first that answers is used from then on', async () => {
    const runtime: { lastError?: unknown; sendMessage: ReturnType<typeof vi.fn<(id: string, msg: unknown, reply: (a: unknown) => void) => void>> } = { sendMessage: vi.fn() }
    runtime.sendMessage.mockImplementation((id, _msg, reply) => {
      if (id === 'a') { runtime.lastError = { message: 'no' }; reply(undefined); runtime.lastError = undefined; return }
      reply({ ok: true, result: { providers: { google: { signedIn: true, account: 'jj@dimagi.com' }, salesforce: { signedIn: false } } } })
    })
    const client = new ExtensionClient(() => tabTransport(() => ['a', 'b'], { chrome: { runtime } }))
    await expect(client.signinStatus()).resolves.toEqual({ google: { signedIn: true, account: 'jj@dimagi.com' }, salesforce: { signedIn: false } })
    expect(runtime.sendMessage.mock.calls.map((c) => c[0])).toEqual(['a', 'b'])
    expect(runtime.sendMessage.mock.calls[1][1]).toEqual({ type: 'canopy-ext:signin_status', v: 1 })
  })

  it('no extension is not_installed', async () => {
    const client = new ExtensionClient(() => tabTransport(() => ['a'], { chrome: {} }))
    await expect(client.signinStatus()).rejects.toBeInstanceOf(BrowserError)
    await expect(client.signinStatus()).rejects.toMatchObject({ code: 'not_installed' })
  })

  it('an answer without a token is signed_out', async () => {
    const runtime = { sendMessage: vi.fn((_id: string, _m: unknown, reply: (a: unknown) => void) => reply({ ok: true, result: {} })) }
    const client = new ExtensionClient(() => tabTransport(() => ['a'], { chrome: { runtime } }))
    await expect(client.token('google')).rejects.toMatchObject({ code: 'signed_out' })
  })
})

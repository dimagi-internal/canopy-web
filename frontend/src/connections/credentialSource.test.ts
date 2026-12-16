import { describe, expect, it, vi } from 'vitest'
import { ApiError } from '@/api/problem'
import { CallQueue, ConnectionCalls, type CallContext, type ConnectionClient } from '@/dynamicViews/connectionCalls'
import { BrowserError } from '@/ext/extensionBridge'
import { ExtensionClient, type Transport } from '@/ext/extensionClient'
import { ChoicesStore, type Choices } from './choices'
import { credentialSource, withCredential, type CredentialSource } from './credentialSource'

const VIEW = { kind: 'view' as const, id: 7, version: 3 }
const BODY = { method: 'GET', path: 'query', surface: VIEW, as: 'viewer' as const }

const SIGNINS = [{ provider: 'salesforce', title: 'Salesforce' }, { provider: 'google', title: 'Google' }]
function store(signin_path: Choices['signin_path']) {
  const c = { signin_path, gmail_mode: {}, browser_signins: SIGNINS }
  return new ChoicesStore({ load: async () => c, save: async () => c })
}

function extension(answer: (op: string, fields: Record<string, unknown>) => unknown) {
  const ask = vi.fn(async (op: string, fields: Record<string, unknown>) => {
    const a = answer(op, fields)
    if (a instanceof Error) throw a
    return a
  })
  return { client: new ExtensionClient(() => ({ ask } as Transport)), ask }
}

describe('credentialFor: the one branch', () => {
  it("canopy-web's path never asks the extension", async () => {
    const { client, ask } = extension(() => ({ token: 't', account: 'a' }))
    await expect(credentialSource(store('canopy_web'), client).credentialFor('salesforce')).resolves.toEqual({ kind: 'canopy_web' })
    expect(ask).not.toHaveBeenCalled()
  })

  it("the extension's path gets a token and the org", async () => {
    const { client, ask } = extension(() => ({ token: '00D!x', account: 'jj@x.org', extra: { instanceUrl: 'https://d.my.salesforce.com' } }))
    await expect(credentialSource(store('extension'), client).credentialFor('salesforce', { fresh: true }))
      .resolves.toEqual({ kind: 'browser', token: '00D!x', extra: { instanceUrl: 'https://d.my.salesforce.com' } })
    expect(ask).toHaveBeenCalledWith('token', { provider: 'salesforce', fresh: true }, expect.any(Number))
  })

  it("a shared call, or a provider canopy-web's registry has no browser sign-in for, stays on canopy-web's path", async () => {
    const { client, ask } = extension(() => ({ token: 't', account: 'a' }))
    const src = credentialSource(store('extension'), client)
    await expect(src.credentialFor('salesforce', { as: 'shared' })).resolves.toEqual({ kind: 'canopy_web' })
    await expect(src.credentialFor('github')).resolves.toEqual({ kind: 'canopy_web' })
    expect(ask).not.toHaveBeenCalled()
  })

  it('signed out, or not set up, is said to the server; no extension at all is canopy-web', async () => {
    const out = extension(() => new BrowserError('signed_out', 'no'))
    await expect(credentialSource(store('extension'), out.client).credentialFor('google')).resolves.toEqual({ kind: 'browser', signin: 'signed_out' })
    const unset = extension(() => new BrowserError('not_configured', 'no'))
    await expect(credentialSource(store('extension'), unset.client).credentialFor('google')).resolves.toEqual({ kind: 'browser', signin: 'not_configured' })
    const none = extension(() => new BrowserError('not_installed', 'no'))
    await expect(credentialSource(store('extension'), none.client).credentialFor('google')).resolves.toEqual({ kind: 'canopy_web' })
  })

  it('withCredential adds only what the credential carries', () => {
    expect(withCredential(BODY, { kind: 'canopy_web' })).toEqual(BODY)
    expect(withCredential(BODY, { kind: 'browser', token: 'ya29.t', extra: {} })).toEqual({ ...BODY, browser_token: 'ya29.t' })
    expect(withCredential(BODY, { kind: 'browser', token: '00D!x', extra: { instanceUrl: 'https://d.my.salesforce.com' } }))
      .toEqual({ ...BODY, browser_token: '00D!x', browser_extra: { instanceUrl: 'https://d.my.salesforce.com' } })
    expect(withCredential(BODY, { kind: 'browser', signin: 'signed_out' })).toEqual({ ...BODY, browser_signin: 'signed_out' })
  })
})

describe('ConnectionCalls on a browser token', () => {
  const READ = { provider: 'salesforce', method: 'GET', path: 'query' }
  const ctx: CallContext = { surface: VIEW, declared: [{ provider: 'salesforce', as: 'viewer', reads: [{ method: 'GET', path: 'query' }] }], canConnect: true }
  const ended = () => new ApiError(409, 'ended', { error: 'session_ended', detail: 'ended' })

  function setup(credentials: CredentialSource, request: ConnectionClient['request']) {
    const client: ConnectionClient = { request: vi.fn(request), openOperation: vi.fn() }
    return { calls: new ConnectionCalls(client, () => ctx, { queue: new CallQueue(), credentials }), client }
  }

  it('attaches the token to the call', async () => {
    const creds = { credentialFor: vi.fn(async () => ({ kind: 'browser' as const, token: 'tok', extra: {} })) }
    const { calls, client } = setup(creds, async () => ({ status: 200 }))
    await calls.handle(READ)
    expect(client.request).toHaveBeenCalledWith('salesforce', expect.objectContaining({ browser_token: 'tok' }), expect.anything())
  })

  it('session_ended on a browser token: asks once for a fresh one and calls again', async () => {
    const creds = { credentialFor: vi.fn(async (_p: string, o?: { fresh?: boolean }) => ({ kind: 'browser' as const, token: o?.fresh ? 'new' : 'old', extra: {} })) }
    const request = vi.fn<ConnectionClient['request']>().mockRejectedValueOnce(ended()).mockResolvedValueOnce({ status: 200 })
    const { calls, client } = setup(creds, request)
    await expect(calls.handle(READ)).resolves.toEqual({ status: 200 })
    expect(client.request).toHaveBeenCalledTimes(2)
    expect((client.request as ReturnType<typeof vi.fn>).mock.calls[1][1]).toMatchObject({ browser_token: 'new' })
    expect(creds.credentialFor).toHaveBeenLastCalledWith('salesforce', { as: 'viewer', fresh: true })
  })

  it('only once, and never on canopy-web\'s path', async () => {
    const browser = { credentialFor: vi.fn(async () => ({ kind: 'browser' as const, token: 't', extra: {} })) }
    const twice = setup(browser, async () => { throw ended() })
    await expect(twice.calls.handle(READ)).rejects.toThrow('ended')
    expect(twice.client.request).toHaveBeenCalledTimes(2)
    const web = { credentialFor: vi.fn(async () => ({ kind: 'canopy_web' as const })) }
    const once = setup(web, async () => { throw ended() })
    await expect(once.calls.handle(READ)).rejects.toThrow('ended')
    expect(once.client.request).toHaveBeenCalledTimes(1)
  })

  it('a page behind the choice (browser_not_chosen) reads it again and calls once more on canopy-web\'s way', async () => {
    let chosen: 'extension' | 'canopy_web' = 'extension'
    const creds = {
      refresh: vi.fn(async () => { chosen = 'canopy_web' }),
      credentialFor: vi.fn(async () => (chosen === 'extension'
        ? { kind: 'browser' as const, signin: 'signed_out' as const }
        : { kind: 'canopy_web' as const })),
    }
    const notChosen = new ApiError(409, 'no', { error: 'browser_not_chosen', detail: 'no' })
    const request = vi.fn<ConnectionClient['request']>().mockRejectedValueOnce(notChosen).mockResolvedValueOnce({ status: 200 })
    const { calls, client } = setup(creds, request)
    await expect(calls.handle(READ)).resolves.toEqual({ status: 200 })
    expect(creds.refresh).toHaveBeenCalledTimes(1)
    const second = (client.request as ReturnType<typeof vi.fn>).mock.calls[1][1]
    expect(second).not.toHaveProperty('browser_signin')
    expect(second).not.toHaveProperty('browser_token')
  })
})

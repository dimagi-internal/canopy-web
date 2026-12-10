import { describe, expect, it, vi } from 'vitest'

import { AppTokenRefused, exchangeAppToken, installAppTokenFetch, isCanopyApi } from './appToken'

const ORIGIN = 'https://canopy.example'

function json(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

describe('the exchange', () => {
  it('posts the site token as a bearer and returns the app token and viewer', async () => {
    const fetchImpl = vi.fn(async () => json(200, { token: 'cdt_app', expires_at: 'soon', viewer_email: 'a@x', viewer_name: 'A' }))
    const got = await exchangeAppToken('', 'cdt_site', { workspace: 'connect', key: 'lib', page: 'program' }, fetchImpl as never)
    expect(got).toEqual({ token: 'cdt_app', expiresAt: 'soon', viewer: { email: 'a@x', name: 'A' } })
    const [url, init] = fetchImpl.mock.calls[0] as unknown as [string, RequestInit]
    expect(url).toBe('/api/embed/app-token')
    expect((init.headers as Record<string, string>).Authorization).toBe('Bearer cdt_site')
  })

  it('tells a visitor without a canopy account (a contact) plainly why', async () => {
    const fetchImpl = vi.fn(async () => json(401, { detail: 'Authentication required' }))
    const p = exchangeAppToken('', 'cct_contact', { workspace: 'connect', key: 'lib', page: 'program' }, fetchImpl as never)
    await expect(p).rejects.toBeInstanceOf(AppTokenRefused)
    await expect(p).rejects.toThrow(/without a canopy account/)
  })

  it("passes canopy's own refusal on", async () => {
    const fetchImpl = vi.fn(async () => json(403, { detail: 'you can\'t open “Program” in Library' }))
    await expect(exchangeAppToken('', 't', { workspace: 'c', key: 'k', page: 'p' }, fetchImpl as never))
      .rejects.toThrow(/can't open/)
  })
})

describe('the token rides only on canopy\'s own API calls', () => {
  it('matches canopy API paths on this origin only, and never the exchange itself', () => {
    expect(isCanopyApi('/api/workspace-apps/c/k/query', ORIGIN, '')).toBe(true)
    expect(isCanopyApi(`${ORIGIN}/canopy/api/x`, ORIGIN, '/canopy')).toBe(true)
    expect(isCanopyApi('https://evil.example/api/x', ORIGIN, '')).toBe(false)
    expect(isCanopyApi('/assets/x.js', ORIGIN, '')).toBe(false)
    expect(isCanopyApi('/api/embed/app-token', ORIGIN, '')).toBe(false)
  })

  it('adds the bearer, and on a 401 refreshes once and sends the body again', async () => {
    const seen: Array<{ url: string; auth: string | null; body: string }> = []
    const target = {
      fetch: vi.fn(async (req: Request) => {
        seen.push({ url: req.url, auth: req.headers.get('Authorization'), body: await req.text() })
        return seen.length === 1 ? json(401, {}) : json(200, { ok: true })
      }) as unknown as typeof fetch,
    }
    const undo = installAppTokenFetch(target, {
      origin: ORIGIN, base: '', current: async () => 'old', refresh: async () => 'new',
    })
    const res = await target.fetch(`${ORIGIN}/api/workspace-apps/c/k/actions/save`, { method: 'POST', body: '{"a":1}' })
    expect(res.status).toBe(200)
    expect(seen.map((s) => s.auth)).toEqual(['Bearer old', 'Bearer new'])
    expect(seen.map((s) => s.body)).toEqual(['{"a":1}', '{"a":1}'])
    await target.fetch('https://evil.example/api/x')
    expect(seen.at(-1)).toEqual({ url: 'https://evil.example/api/x', auth: null, body: '' })
    undo()
  })
})

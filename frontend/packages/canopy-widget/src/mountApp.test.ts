// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { mountApp, type AppEvent } from './mountApp'
import { SOURCE } from './protocol'

const CANOPY = 'https://canopy.example'

function harness(overrides: Record<string, unknown> = {}) {
  const posted: Array<{ message: Record<string, unknown>; targetOrigin: string }> = []
  const events: AppEvent[] = []
  const el = document.createElement('div')
  document.body.appendChild(el)
  const handle = mountApp({
    el, baseUrl: CANOPY, app: 'ace-web', tokenUrl: '/ace/api/canopy/token?page=app', workspace: 'connect',
    appKey: 'povgrad-library', page: 'program', params: { program: 'p1' }, onEvent: (e) => events.push(e),
    ...overrides,
  } as Parameters<typeof mountApp>[0])
  const iframe = el.querySelector('iframe') as HTMLIFrameElement
  const frameWindow = { postMessage: (message: Record<string, unknown>, targetOrigin: string) => posted.push({ message, targetOrigin }) }
  Object.defineProperty(iframe, 'contentWindow', { value: frameWindow, configurable: true })
  async function fromFrame(data: unknown, opts: { origin?: string; source?: unknown } = {}) {
    window.dispatchEvent(new MessageEvent('message', {
      data, origin: opts.origin ?? CANOPY,
      source: (opts.source === undefined ? frameWindow : opts.source) as Window,
    }))
    await new Promise((r) => setTimeout(r, 0))
  }
  return { el, handle, iframe, posted, events, fromFrame }
}

beforeEach(() => {
  document.body.innerHTML = ''
  vi.stubGlobal('fetch', vi.fn(async () => ({ ok: true, status: 200, json: async () => ({ token: 'site-tok', expires_at: 'later' }) })))
})

afterEach(() => {
  vi.unstubAllGlobals()
  vi.restoreAllMocks()
})

describe('canopy.mountApp', () => {
  it('frames the app page shell, with no token in the URL', () => {
    const { iframe } = harness()
    expect(iframe.src).toBe(`${CANOPY}/embed/app?app=ace-web&ws=connect&key=povgrad-library&page=program`)
    expect(iframe.src).not.toContain('tok')
  })

  it('mints at the host on ready and hands canopy the token and params, to canopy only', async () => {
    const { fromFrame, posted } = harness({ height: '600px' })
    await fromFrame({ source: SOURCE, type: 'ready' })
    // The host mints before it answers, so init comes once the mint settles.
    const init = await vi.waitFor(() => {
      const found = posted.find((p) => p.message.type === 'init')
      expect(found).toBeDefined()
      return found!
    })
    expect(init.targetOrigin).toBe(CANOPY)
    expect(init.message).toMatchObject({ token: 'site-tok', params: { program: 'p1' }, fill: true })
    const [url, request] = (fetch as unknown as ReturnType<typeof vi.fn>).mock.calls[0]
    expect(url).toBe('/ace/api/canopy/token?page=app')
    expect(request.method).toBe('POST')
  })

  it('calls onEvent with a host event from its own frame at canopy\'s origin only', async () => {
    const { fromFrame, events } = harness()
    const event = { source: SOURCE, type: 'canopy:app-event', name: 'start-run', payload: { program_id: 'p1' },
                    page: 'program', appKey: 'povgrad-library', workspace: 'connect' }
    await fromFrame(event, { origin: 'https://evil.example' })
    await fromFrame(event, { source: window })
    await fromFrame({ ...event, name: 'Not A Name' })
    expect(events).toEqual([])
    await fromFrame(event)
    expect(events).toEqual([{ name: 'start-run', payload: { program_id: 'p1' }, page: 'program',
                              appKey: 'povgrad-library', workspace: 'connect' }])
  })

  it('follows the page height when auto, and not when the host fixed it', async () => {
    const auto = harness()
    await auto.fromFrame({ source: SOURCE, type: 'resize', height: 900 })
    expect(auto.iframe.style.height).toBe('900px')
    const fixed = harness({ height: '400px' })
    await fixed.fromFrame({ source: SOURCE, type: 'resize', height: 900 })
    expect(fixed.iframe.style.height).toBe('400px')
  })

  it('sends new params after the handshake, and destroy removes the frame', async () => {
    const { fromFrame, posted, handle, el } = harness()
    await fromFrame({ source: SOURCE, type: 'ready' })
    // The handshake is done once the host has answered with init (after its mint).
    await vi.waitFor(() => expect(posted.some((p) => p.message.type === 'init')).toBe(true))
    handle.setParams({ program: 'p2', n: 2, gone: null })
    expect(posted.at(-1)).toEqual({ message: { source: SOURCE, type: 'params', params: { program: 'p2', n: '2' } }, targetOrigin: CANOPY })
    handle.destroy()
    expect(el.querySelector('iframe')).toBeNull()
  })
})

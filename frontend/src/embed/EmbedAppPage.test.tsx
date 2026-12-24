// @vitest-environment jsdom
import { act, cleanup, render, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import type { HostLink } from './hostLink'

/**
 * A bundle page framed on a site (the PovGrad library in ace-web's Program design tab) switched its own
 * view with `canopy.page.setParams`; the embed fed those params back into the frame's address, the frame
 * loaded a second time, and canopy stopped answering it ("navigated its frame away"), so the page's Start
 * Build Run was unreachable. The page's own params write must not redraw the frame; the host's params and
 * a `canopy.open` to another page draw a fresh one.
 */

const frames: Array<{ id: number; page: string; params: Record<string, string>; onParams?: (p: Record<string, string>) => void; onGo: (page: string, p: Record<string, string>) => void }> = []
let mounts = 0
vi.mock('@/workspaceApps/AppFrame', async () => {
  const { useRef } = await import('react')
  return {
    AppFrame: (props: { page: { slug: string }; params: Record<string, string>; onParams?: (p: Record<string, string>) => void; onGo: (page: string, p: Record<string, string>) => void }) => {
      const id = useRef(0)
      if (!id.current) id.current = ++mounts
      frames.push({ id: id.current, page: props.page.slug, params: props.params, onParams: props.onParams, onGo: props.onGo })
      return <div data-testid="frame">{props.page.slug}</div>
    },
  }
})
vi.mock(import('@/api/workspaceApps'), () => ({
  getInstalledApp: async () => partial({
    key: 'povgrad-library', name: 'PovGrad', host_events: [], my_roles: ['viewer'], data_model: {}, settings: {},
    pages: [{ slug: 'program', audience: 'member' }, { slug: 'programs', audience: 'member' }],
  }),
}))
vi.mock('./appToken', () => ({
  AppTokenRefused: class extends Error {},
  exchangeAppToken: async () => ({ token: 't', viewer: { email: 'a@b.c', name: 'A' } }),
  installAppTokenFetch: () => () => undefined,
}))

import { partial } from '@/testing/partial'
import { EmbedAppPage } from './EmbedAppPage'

function link(): HostLink & { pushParams: (p: Record<string, string>) => void } {
  let onParams: ((p: Record<string, string>) => void) | null = null
  return {
    waitForInit: async () => ({ token: 'tok', actions: [], params: { program: 'p1' } }),
    requestToken: async () => ({ token: 'tok', expiresAt: '' }),
    onParams: (fn: (p: Record<string, string>) => void) => { onParams = fn; return () => { onParams = null } },
    emitAppEvent: () => true,
    requestHeight: () => undefined,
    pushParams: (p: Record<string, string>) => onParams?.(p),
  } as unknown as HostLink & { pushParams: (p: Record<string, string>) => void }
}

vi.stubGlobal('ResizeObserver', class { observe() {} disconnect() {} })
afterEach(() => { cleanup(); frames.length = 0; mounts = 0 })

describe('EmbedAppPage params', () => {
  it("the page's own canopy.page.setParams keeps the same frame and the same address", async () => {
    render(<EmbedAppPage link={link()} site="ace-web" workspace="connect" appKey="povgrad-library" page="program" />)
    await waitFor(() => expect(frames.length).toBeGreaterThan(0))
    const first = frames.at(-1)!
    expect(first.params).toEqual({ program: 'p1' })
    act(() => first.onParams!({ program: 'p1', view: 'preview', doc: 'summary' }))
    const last = frames.at(-1)!
    expect(last.id).toBe(first.id)
    expect(last.params).toEqual({ program: 'p1' })
  })

  it('params from the host, and a canopy.open to another page, draw a fresh frame', async () => {
    const l = link()
    render(<EmbedAppPage link={l} site="ace-web" workspace="connect" appKey="povgrad-library" page="program" />)
    await waitFor(() => expect(frames.length).toBeGreaterThan(0))
    const first = frames.at(-1)!
    act(() => l.pushParams({ program: 'p2' }))
    const second = frames.at(-1)!
    expect(second.params).toEqual({ program: 'p2' })
    expect(second.id).not.toBe(first.id)
    act(() => second.onGo('programs', {}))
    const third = frames.at(-1)!
    expect(third.page).toBe('programs')
    expect(third.id).not.toBe(second.id)
  })
})

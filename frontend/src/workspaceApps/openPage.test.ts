// @vitest-environment jsdom
/**
 * An app is loaded with one page's code; another's is fetched when it is opened, once, and never mixed with
 * another version of the app.
 */
import { act, cleanup, renderHook, waitFor } from '@testing-library/react'
import { useState } from 'react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import type * as Api from '@/api/workspaceApps'
import { partial } from '@/testing/partial'

const api = vi.hoisted(() => ({ getInstalledApp: vi.fn<typeof Api.getInstalledApp>() }))
vi.mock(import('@/api/workspaceApps'), () => api)
import { useOpenPage, withPage } from './openPage'

type App = Api.InstalledApp
const app = (version: number, sent: string) => partial<App>({
  key: 'notes', live_version: version, draft: null,
  pages: ['one', 'two'].map((slug) => partial<Api.AppPage>({
    slug, code: slug === sent ? `${slug} v${version}` : '', code_left_out: slug !== sent })),
})
const codes = (a: App) => a.pages.map((p) => p.code)

beforeEach(() => { api.getInstalledApp.mockReset() })
afterEach(cleanup)

function open(first: App, slug: string) {
  return renderHook(({ at }) => {
    const [now, setNow] = useState(first)
    const got = useOpenPage('team', now, now.pages.find((p) => p.slug === at), null, setNow)
    return { now, ...got }
  }, { initialProps: { at: slug } })
}

it('adds the page to the same version, and replaces the whole app for another', () => {
  expect(codes(withPage(app(1, 'one'), app(1, 'two'), 'two'))).toEqual(['one v1', 'two v1'])
  const newer = app(2, 'two')
  expect(withPage(app(1, 'one'), newer, 'two')).toBe(newer)
  expect(withPage(app(1, 'one'), partial<App>({ ...newer, live_version: 1, pages: [] }), 'two').pages).toEqual([])
})

it('asks for a page once, when it is opened, and keeps the ones it has', async () => {
  api.getInstalledApp.mockResolvedValue(app(1, 'two'))
  const h = open(app(1, 'one'), 'one')
  expect(h.result.current.ready).toBe(true)
  expect(api.getInstalledApp).not.toHaveBeenCalled()
  h.rerender({ at: 'two' })
  expect(h.result.current.ready).toBe(false)
  await waitFor(() => expect(h.result.current.ready).toBe(true))
  expect(codes(h.result.current.now)).toEqual(['one v1', 'two v1'])
  h.rerender({ at: 'one' })
  h.rerender({ at: 'two' })
  expect(h.result.current.ready).toBe(true)
  expect(api.getInstalledApp).toHaveBeenCalledTimes(1)
  expect(api.getInstalledApp).toHaveBeenCalledWith('team', 'notes', null, 'two')
})

it('a version published in between never runs beside the one that was open', async () => {
  api.getInstalledApp.mockResolvedValue(app(2, 'two'))
  const h = open(app(1, 'one'), 'two')
  await waitFor(() => expect(h.result.current.ready).toBe(true))
  expect(h.result.current.now.live_version).toBe(2)
  expect(codes(h.result.current.now)).toEqual(['', 'two v2'])
})

it('says why a page did not open, and does not ask again and again', async () => {
  api.getInstalledApp.mockRejectedValue(new Error('offline'))
  const h = open(app(1, 'one'), 'two')
  await waitFor(() => expect(h.result.current.error).toBe('offline'))
  await act(async () => { await Promise.resolve() })
  expect(api.getInstalledApp).toHaveBeenCalledTimes(1)
  expect(h.result.current.ready).toBe(false)
})

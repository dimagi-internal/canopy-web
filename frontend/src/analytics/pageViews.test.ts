import { describe, expect, it, vi } from 'vitest'
import type * as ProductsApi from '@/api/products'

const recordPageViews = vi.fn<typeof ProductsApi.recordPageViews>(async () => {})
vi.mock(import('@/api/products'), () => ({ recordPageViews: (...a) => recordPageViews(...a) }))

const { flushPageViews, notePageView, pendingPageViews, routeOf } = await import('./pageViews')

describe('page views', () => {
  it('sends a page’s route pattern, never its address', () => {
    expect(routeOf('/w/dimagi/brain')).toBe('/w/:workspace/brain')
    expect(routeOf('/w/dimagi/agents/new')).toBe('/w/:workspace/agents/new')
    expect(routeOf('/w/dimagi/tasks/ACME-12')).toBe('/w/:workspace/tasks/:taskKey')
    expect(routeOf('/nowhere/at/all')).toBeNull()
  })

  it('counts views per page and workspace and flushes them as one batch', async () => {
    notePageView('/w/dimagi/brain', 'dimagi')
    notePageView('/w/dimagi/brain', 'dimagi')
    notePageView('/home', 'dimagi')
    notePageView('/home', null)
    expect(pendingPageViews()).toEqual([
      { route: '/w/:workspace/brain', workspace: 'dimagi', n: 2 },
      { route: '/home', workspace: 'dimagi', n: 1 },
    ])
    await flushPageViews()
    expect(recordPageViews).toHaveBeenCalledTimes(1)
    expect(pendingPageViews()).toEqual([])
  })
})

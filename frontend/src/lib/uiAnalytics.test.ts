// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { matchRoutes, type RouteObject } from 'react-router-dom'
import { routeTable } from '../router'
import {
  appViewEvents,
  SETTLE_MS,
  configureUiAnalytics,
  flushPageview,
  isRedirectRoute,
  resetUiAnalyticsForTests,
  routeTemplate,
  safeReferrer,
  templateFromPattern,
  trackAppView,
  trackPageview,
} from './uiAnalytics'

const CONFIG = { host_url: 'https://umami.example/umami/', website_id: '11111111-2222-3333-4444-555555555555' }
const SESSION = '0b7e3d0c-6a43-4b8e-9d3f-2f6a0c1e9a77'

function isRedirect(path: string): boolean {
  return isRedirectRoute(matchRoutes(routeTable as RouteObject[], path) ?? [])
}

function templateOf(path: string): string {
  return routeTemplate(matchRoutes(routeTable as RouteObject[], path) ?? [])
}

function sent(fetchMock: ReturnType<typeof vi.fn>) {
  return fetchMock.mock.calls.map(([url, init]) => ({ url, body: JSON.parse((init as RequestInit).body as string) }))
}

describe('route templates', () => {
  it('sends the route, never the slug or id in the path', () => {
    expect(templateOf(`/w/marshellis/sessions/${SESSION}`)).toBe('/w/{workspace}/sessions/{id}')
    expect(templateOf('/w/marshellis/apps/home/today')).toBe('/w/{workspace}/apps/{appKey}/{page}')
    expect(templateOf('/w/marshellis/apps')).toBe('/w/{workspace}/apps')
    expect(templateOf('/settings/profile')).toBe('/settings/{section}')
  })

  it('drops an optional segment the URL did not fill', () => {
    expect(templateOf('/w/marshellis/apps/home')).toBe('/w/{workspace}/apps/{appKey}')
    expect(templateFromPattern('/a/:b?/c', {})).toBe('/a/c')
    expect(templateFromPattern('/files/*', { '*': 'x/y' })).toBe('/files/{path}')
  })

  it('templates every route in the table: no parameter value can survive', () => {
    const patterns: string[] = []
    const walk = (routes: RouteObject[]) => routes.forEach((r) => {
      if (r.path) patterns.push(r.path)
      if (r.children) walk(r.children)
    })
    walk(routeTable as RouteObject[])
    expect(patterns.length).toBeGreaterThan(50)
    for (const p of patterns) {
      const t = templateFromPattern(p, new Proxy({}, { get: () => 'filled' }))
      expect(t, p).not.toMatch(/[:*?]/)
    }
  })

  it('names an unmatched page without its path', () => {
    expect(routeTemplate([])).toBe('/{unmatched}')
  })

  it('keeps only the origin of another site, and nothing of canopy\'s own referrer', () => {
    expect(safeReferrer('https://mail.google.com/mail/u/0/#inbox/abc', 'https://canopy.dimagi.com')).toBe('https://mail.google.com/')
    expect(safeReferrer(`https://canopy.dimagi.com/w/x/sessions/${SESSION}`, 'https://canopy.dimagi.com')).toBe('')
    expect(safeReferrer('not a url', 'https://canopy.dimagi.com')).toBe('')
  })
})

describe('app events', () => {
  const view = { workspace: 'marshellis', app: 'home', page: 'today', surface: 'member' }

  it('opens an app once, then a page event for every page', () => {
    expect(appViewEvents(null, view)).toEqual([
      ['app-open', { workspace: 'marshellis', app: 'home', surface: 'member' }],
      ['app-page', { workspace: 'marshellis', app: 'home', page: 'today', surface: 'member' }],
    ])
    expect(appViewEvents('marshellis/home', { ...view, page: 'week' })).toEqual([
      ['app-page', { workspace: 'marshellis', app: 'home', page: 'week', surface: 'member' }],
    ])
    expect(appViewEvents('marshellis/home', { ...view, app: 'crm' })[0][0]).toBe('app-open')
  })
})

describe('beacons', () => {
  let fetchMock: ReturnType<typeof vi.fn>
  beforeEach(() => {
    resetUiAnalyticsForTests()
    vi.useFakeTimers()
    fetchMock = vi.fn(() => Promise.resolve(new Response('{}')))
    vi.stubGlobal('fetch', fetchMock)
  })
  afterEach(() => {
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })

  it('sends nothing when analytics is off, or the visitor is signed out', () => {
    trackPageview('/w/{workspace}/apps', '/w/marshellis/apps')
    configureUiAnalytics(null, 7)
    trackAppView(null, { workspace: 'marshellis', app: 'home', page: 'today', surface: 'member' })
    resetUiAnalyticsForTests()
    trackPageview('/home', '/home')
    configureUiAnalytics(CONFIG, null)
    expect(fetchMock).not.toHaveBeenCalled()
  })

  it('holds the first page view until configured, then sends templates, the user id and nothing else', () => {
    trackPageview('/w/{workspace}/sessions/{id}', `/w/marshellis/sessions/${SESSION}`)
    vi.advanceTimersByTime(SETTLE_MS)
    expect(fetchMock).not.toHaveBeenCalled()
    configureUiAnalytics(CONFIG, 42)
    trackPageview('/w/{workspace}/apps/{appKey}/{page}', '/w/marshellis/apps/home/today')
    vi.advanceTimersByTime(SETTLE_MS)
    trackAppView(null, { workspace: 'marshellis', app: 'home', page: 'today', surface: 'member' })

    const calls = sent(fetchMock)
    expect(calls.map((c) => c.url)).toEqual(Array(4).fill('https://umami.example/umami/api/send'))
    const [first, second, open, page] = calls.map((c) => c.body.payload)
    expect(first).toMatchObject({ website: CONFIG.website_id, url: '/w/{workspace}/sessions/{id}', id: '42' })
    expect(second).toMatchObject({ url: '/w/{workspace}/apps/{appKey}/{page}', referrer: '/w/{workspace}/sessions/{id}' })
    expect(open).toMatchObject({ name: 'app-open', url: '/w/{workspace}/apps/{appKey}/{page}', data: { workspace: 'marshellis', app: 'home', surface: 'member' } })
    expect(page).toMatchObject({ name: 'app-page', data: { page: 'today' } })
    for (const c of calls) {
      expect(c.body.type).toBe('event')
      expect(c.body.payload).not.toHaveProperty('title')
      const raw = JSON.stringify(c.body)
      expect(raw).not.toContain(SESSION)
      expect(raw).not.toContain('?')
      expect(raw).not.toContain('#')
      expect(raw).not.toMatch(/@/)
    }
  })

  it('does not count a query-only change as a new page', () => {
    configureUiAnalytics(CONFIG, 42)
    trackPageview('/w/{workspace}/apps/{appKey}/{page}', '/w/marshellis/apps/home/today')
    trackPageview('/w/{workspace}/apps/{appKey}/{page}', '/w/marshellis/apps/home/today')
    vi.advanceTimersByTime(SETTLE_MS)
    expect(fetchMock).toHaveBeenCalledTimes(1)
  })

  it('counts one view for a click that redirects, on the route it settles on', () => {
    configureUiAnalytics(CONFIG, 42)
    trackPageview('/w/{workspace}/apps', '/w/marshellis/apps')
    vi.advanceTimersByTime(SETTLE_MS)
    // One click on /agents/hal: three client-side hops, the second with the same template twice.
    trackPageview('/agents/{path}', '/agents/hal')
    vi.advanceTimersByTime(50)
    trackPageview('/w/{workspace}/agents/{slug}', '/w/dimagi/agents/hal')
    vi.advanceTimersByTime(50)
    trackPageview('/w/{workspace}/agents/{slug}', '/w/connect/agents/hal')
    vi.advanceTimersByTime(50)
    trackPageview('/w/{workspace}/agents/{slug}/overview', '/w/connect/agents/hal/overview')
    vi.advanceTimersByTime(SETTLE_MS)
    const views = sent(fetchMock).map((c) => c.body.payload)
    expect(views.map((p) => p.url)).toEqual(['/w/{workspace}/apps', '/w/{workspace}/agents/{slug}/overview'])
    expect(views[1].referrer).toBe('/w/{workspace}/apps')
  })

  it('never counts a redirect stub, however long its redirect waits on a fetch', () => {
    configureUiAnalytics(CONFIG, 42)
    trackPageview('/w/{workspace}/apps', '/w/marshellis/apps')
    vi.advanceTimersByTime(SETTLE_MS)
    // /agents/hal waits for the workspace list before it redirects: well past SETTLE_MS.
    trackPageview('/agents/{path}', '/agents/hal', isRedirect('/agents/hal'))
    vi.advanceTimersByTime(3 * SETTLE_MS)
    trackPageview('/w/{workspace}/agents/{slug}', '/w/connect/agents/hal')
    vi.advanceTimersByTime(50)
    trackPageview('/w/{workspace}/agents/{slug}/overview', '/w/connect/agents/hal/overview')
    vi.advanceTimersByTime(SETTLE_MS)
    const views = sent(fetchMock).map((c) => c.body.payload)
    expect(views.map((p) => p.url)).toEqual(['/w/{workspace}/apps', '/w/{workspace}/agents/{slug}/overview'])
    expect(views[1].referrer).toBe('/w/{workspace}/apps')
  })

  it('marks the redirect-only routes, and only them', () => {
    for (const path of ['/', '/app', '/agents/hal', '/ddd/x', '/huddles/y', '/brain', '/apps', '/runners/r1']) {
      expect(isRedirect(path), path).toBe(true)
    }
    for (const path of ['/home', '/w/connect/agents/hal/overview', '/w/connect/apps', '/settings/profile']) {
      expect(isRedirect(path), path).toBe(false)
    }
  })

  it('sends a held view when the page goes away before it settled', () => {
    configureUiAnalytics(CONFIG, 42)
    trackPageview('/home', '/home')
    flushPageview()
    vi.advanceTimersByTime(SETTLE_MS)
    expect(sent(fetchMock).map((c) => c.body.payload.url)).toEqual(['/home'])
  })
})

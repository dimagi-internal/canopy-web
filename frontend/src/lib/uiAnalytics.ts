/**
 * UI analytics: page views and app events, sent to canopy-web's OWN website on the
 * self-hosted Umami. Design and the privacy rules: docs/architecture/analytics.md
 * § UI analytics (Umami).
 *
 * What leaves the browser is decided here and nowhere else:
 *   - a page is its ROUTE TEMPLATE (`/w/{workspace}/sessions/{id}`), never the path —
 *     canopy paths carry workspace slugs, session uuids, task and record ids;
 *   - no query string, no hash, no page title;
 *   - a referrer from another site keeps only its origin; one from canopy is the
 *     previous page's template, or nothing;
 *   - the person is their canopy user id (`/api/me/`'s `user_id`), never an email or name;
 *   - an event carries feature names and ids (workspace slug, app key, page name), never content.
 *
 * Only the route a navigation SETTLES on is a page view: a route left within `SETTLE_MS` is a
 * client-side redirect hop (`/agents/hal` → `/w/{workspace}/agents/{slug}` → `…/overview`), so
 * its view is held and the next navigation replaces it, keeping its referrer.
 *
 * No Umami script runs on canopy's origin: this module POSTs the beacon itself, so the
 * analytics host can never execute code in canopy. No session replay, no heatmaps.
 *
 * Off is silent: until `configureUiAnalytics` is called with a config, beacons queue
 * (a few, for the first page view); with none — analytics off, or a signed-out visitor —
 * the queue is dropped and every call is a no-op.
 */

export interface UiAnalyticsConfig {
  host_url: string
  website_id: string
}

type EventData = Record<string, string | number | boolean>

interface Beacon {
  url: string
  referrer: string
  name?: string
  data?: EventData
}

interface Target {
  send: string
  website: string
  userId: string
}

/** A route left sooner than this after it was reached is a redirect hop, not a page view. */
export const SETTLE_MS = 1000

/** Beacons held until the config is known (the first page view lands before `/api/me/` answers). */
const QUEUE_LIMIT = 20

let target: Target | null = null
let off = false
let queue: Beacon[] = []
/** The template of the page the person is on: the next page view's referrer, and every event's url. */
let currentTemplate = ''
let lastPathname: string | null = null
/** A page view waiting for its navigation to settle. `template: null` = a redirect stub. */
let pending: { template: string | null; referrer: string } | null = null
let timer: ReturnType<typeof setTimeout> | null = null

/** Turn analytics on for this browser (a config and a user id) or off for good (null). */
export function configureUiAnalytics(config: UiAnalyticsConfig | null | undefined, userId: number | null | undefined): void {
  if (!config || !config.host_url || !config.website_id || userId == null) {
    off = true
    target = null
    queue = []
    return
  }
  off = false
  target = {
    send: `${config.host_url.replace(/\/+$/, '')}/api/send`,
    website: config.website_id,
    userId: String(userId),
  }
  const held = queue
  queue = []
  held.forEach(send)
}

/** A route pattern as React Router holds it, made a template: `:param` → `{param}`. An optional
 *  segment the URL did not fill is dropped; a splat is `{path}`. Static segments stay as they are. */
export function templateFromPattern(pattern: string, params: Record<string, string | undefined> = {}): string {
  const out: string[] = []
  for (const segment of pattern.split('/')) {
    if (segment === '') continue
    if (segment === '*') {
      if (params['*']) out.push('{path}')
      continue
    }
    if (segment.startsWith(':')) {
      const optional = segment.endsWith('?')
      const name = segment.slice(1, optional ? -1 : undefined)
      if (optional && !params[name]) continue
      out.push(`{${name}}`)
      continue
    }
    // A static segment with `?` (React Router's optional static segment) — keep the word.
    out.push(segment.replace(/\?$/, ''))
  }
  return '/' + out.join('/')
}

interface RouteMatchLike {
  route: { path?: string; handle?: unknown }
  params: Record<string, string | undefined>
}

/** The template of the page the router matched: its route paths joined (a child's path is
 *  relative to its parent's unless it starts with `/`), then templated. No match → `/{unmatched}`. */
export function routeTemplate(matches: readonly RouteMatchLike[]): string {
  let pattern: string | null = null
  let params: Record<string, string | undefined> = {}
  for (const match of matches) {
    const path = match.route.path
    params = match.params
    if (path == null || path === '') continue
    pattern = path.startsWith('/') || pattern == null ? path : `${pattern.replace(/\/$/, '')}/${path}`
  }
  if (pattern == null) return '/{unmatched}'
  return templateFromPattern(pattern, params)
}

/** A referrer, made safe: another site's is its origin only; canopy's own is never sent as a
 *  path (it would carry ids), only as the previous page's template, which the caller passes. */
export function safeReferrer(referrer: string, ownOrigin: string): string {
  if (!referrer) return ''
  let parsed: URL
  try {
    parsed = new URL(referrer)
  } catch {
    return ''
  }
  if (parsed.origin === ownOrigin) return ''
  if (parsed.protocol !== 'https:' && parsed.protocol !== 'http:') return ''
  return `${parsed.origin}/`
}

function send(beacon: Beacon): void {
  if (off) return
  if (!target) {
    if (queue.length < QUEUE_LIMIT) queue.push(beacon)
    return
  }
  const payload: Record<string, unknown> = {
    website: target.website,
    hostname: window.location.hostname,
    language: navigator.language,
    screen: `${window.screen.width}x${window.screen.height}`,
    url: beacon.url,
    id: target.userId,
  }
  if (beacon.referrer) payload.referrer = beacon.referrer
  if (beacon.name) payload.name = beacon.name
  if (beacon.data) payload.data = beacon.data
  try {
    void fetch(target.send, {
      method: 'POST',
      mode: 'cors',
      credentials: 'omit',
      keepalive: true,
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ type: 'event', payload }),
    }).catch(() => {})
  } catch {
    // Analytics never breaks a page.
  }
}

function clearTimer(): void {
  if (timer != null) clearTimeout(timer)
  timer = null
}

/** Send the held page view now (its navigation settled, or the page is going away). */
export function flushPageview(): void {
  clearTimer()
  const held = pending
  if (!held || held.template == null) return
  pending = null
  currentTemplate = held.template
  send({ url: held.template, referrer: held.referrer })
}

/** One navigation. `pathname` only decides whether this is a new page (a query-only change,
 *  such as an app writing its params into the URL, is not); it is never sent. The view is
 *  sent once the route has settled for `SETTLE_MS`; a redirect hop before then replaces it.
 *  A redirect stub (`redirect`) is never a view, however long its redirect takes: it only
 *  carries the referrer to the page it leads to. */
export function trackPageview(template: string, pathname: string, redirect = false): void {
  if (pathname === lastPathname) return
  const first = lastPathname == null
  lastPathname = pathname
  const referrer = pending
    ? pending.referrer
    : first
      ? safeReferrer(document.referrer, window.location.origin)
      : currentTemplate
  clearTimer()
  if (redirect) {
    pending = { template: null, referrer }
    return
  }
  pending = { template, referrer }
  timer = setTimeout(flushPageview, SETTLE_MS)
}

/** True when the matched page is a redirect stub (`handle: { analytics: 'redirect' }` in router.tsx). */
export function isRedirectRoute(matches: readonly RouteMatchLike[]): boolean {
  const handle = matches[matches.length - 1]?.route.handle as { analytics?: string } | undefined
  return handle?.analytics === 'redirect'
}

/** A named event on the current page. `data` is feature names and ids only — never content. */
export function trackEvent(name: string, data: EventData): void {
  send({ url: pending?.template ?? (currentTemplate || '/{unmatched}'), referrer: '', name, data })
}

/** Page views for every navigation of a data router (`router.subscribe`). */
export function trackRouter(router: {
  state: { location: { pathname: string }; matches: readonly RouteMatchLike[] }
  subscribe: (fn: (state: { location: { pathname: string }; matches: readonly RouteMatchLike[] }) => void) => unknown
}): void {
  const view = (state: { location: { pathname: string }; matches: readonly RouteMatchLike[] }) =>
    trackPageview(routeTemplate(state.matches), state.location.pathname, isRedirectRoute(state.matches))
  view(router.state)
  router.subscribe(view)
  // A page left before it settled is still a page view: send it on the way out.
  window.addEventListener('pagehide', flushPageview)
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'hidden') flushPageview()
  })
}

/** For tests: forget everything. */
export function resetUiAnalyticsForTests(): void {
  clearTimer()
  pending = null
  target = null
  off = false
  queue = []
  currentTemplate = ''
  lastPathname = null
}

/** One workspace-app page the parent shows in the sandboxed frame. The frame has an opaque origin
 *  and no network, so nothing inside it can be (or is) tracked: the PARENT reports what it shows. */
export interface AppPageView {
  workspace: string
  app: string
  page: string
  /** member, preview, public, link, extension, embed */
  surface: string
}

/** The events showing `view` sends, given the app this frame showed last (`workspace/app`, or null):
 *  `app-open` when the app is new to the frame, then `app-page` every time. */
export function appViewEvents(previousApp: string | null, view: AppPageView): Array<[string, EventData]> {
  const events: Array<[string, EventData]> = []
  if (previousApp !== appViewKey(view)) {
    events.push(['app-open', { workspace: view.workspace, app: view.app, surface: view.surface }])
  }
  events.push(['app-page', { workspace: view.workspace, app: view.app, page: view.page, surface: view.surface }])
  return events
}

export function appViewKey(view: Pick<AppPageView, 'workspace' | 'app'>): string {
  return `${view.workspace}/${view.app}`
}

/** Send `view`'s events; returns the key to pass as `previousApp` next time. */
export function trackAppView(previousApp: string | null, view: AppPageView): string {
  for (const [name, data] of appViewEvents(previousApp, view)) trackEvent(name, data)
  return appViewKey(view)
}

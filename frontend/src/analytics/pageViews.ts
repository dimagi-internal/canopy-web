import { matchPath } from 'react-router-dom'

import { SURFACES } from '@/guide/surfaces'
import { recordPageViews, type PageView } from '@/api/products'

// PAGE VIEWS: which of canopy's pages people open, so canopy's own product areas (Brain, Pulse, the board, …) have a
// usage signal (`docs/architecture/products.md` § Page views). Only the page's route PATTERN leaves the browser
// (`/w/:workspace/brain`), never the address, an id or a query; the server keeps a pattern only if it is a page.

/** The page's route pattern for `pathname`: the registry's most specific match, or null when no page matches. */
export function routeOf(pathname: string): string | null {
  let best: string | null = null
  let score = -1
  for (const s of SURFACES) {
    if (!matchPath({ path: s.path, end: true }, pathname)) continue
    const literal = s.path.split('/').filter((p) => p && !p.startsWith(':')).length
    if (literal > score) { best = s.path; score = literal }
  }
  return best
}

const MAX_BATCH = 50
let queue = new Map<string, PageView>()

/** Count one view of `pathname` in `workspace` (the URL's, or the one the person is working in). */
export function notePageView(pathname: string, workspace: string | null): void {
  const route = routeOf(pathname)
  if (!route || !workspace) return
  const k = `${workspace} ${route}`
  const v = queue.get(k)
  if (v) v.n = Math.min(500, v.n + 1)
  else queue.set(k, { route, workspace, n: 1 })
  if (queue.size >= MAX_BATCH) void flushPageViews()
}

/** Send what is queued; a failure drops it (a view is never worth a retry loop). */
export async function flushPageViews(): Promise<void> {
  const views = [...queue.values()]
  queue = new Map()
  try { await recordPageViews(views) } catch { /* telemetry: dropped */ }
}

/** What is waiting to be sent (tests). */
export function pendingPageViews(): PageView[] { return [...queue.values()] }

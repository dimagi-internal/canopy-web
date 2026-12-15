import { scopedPath } from './scopedLinks'
import { UNSAFE_createBrowserHistory, type Location, type To } from 'react-router-dom'

/** The router's history interface (not exported by name). */
type History = ReturnType<typeof UNSAFE_createBrowserHistory>

/**
 * A team's pages are addressed UNDER the workspace it is in:
 * `/w/<workspace>/teams/<key>/…`, never `/w/<team>/…` beside the workspaces.
 * (docs/architecture/teams.md § Its address.)
 *
 * The app itself keeps working in `/w/<slug>/…` — the team's slug is its
 * primary key, every page reads it as `:workspace`, and every API call is
 * keyed on it. Only the address bar differs: `teamHistory` wraps the browser
 * history so the router sees the canonical path and the person sees the
 * nested one. A link or bookmark in the old flat form still opens, and its
 * address is rewritten to the nested one as soon as the team is known.
 *
 * `<key>` is the team's slug without its workspace's prefix (a team made in
 * `strategy` is `strategy-<words>-<hex>`, `apps/workspaces/teams.py::_slug`),
 * so `/w/strategy/teams/virtual-board-94a5` is `strategy-virtual-board-94a5`
 * even before the caller's workspace list has loaded (an anonymous viewer of a
 * team's public link never loads it).
 */

/** Each team the caller is in → the workspace it is in. */
const parents = new Map<string, string>()
let onRegister: (() => void) | null = null

const NESTED = /^\/w\/([^/?#]+)\/teams\/([^/?#]+)(?=[/?#]|$)/
const FLAT = /^\/w\/([^/?#]+)(?=[/?#]|$)/

function teamKey(slug: string, parent: string): string {
  return slug.startsWith(`${parent}-`) ? slug.slice(parent.length + 1) : slug
}

/** Learn which of `workspaces` are teams, and where each is. */
export function registerTeams(workspaces: { slug: string; kind?: string | null; parent?: string | null }[]): void {
  parents.clear()
  for (const w of workspaces) if (w.kind === 'team' && w.parent) parents.set(w.slug, w.parent)
  onRegister?.()
}

/** The canonical `/w/<team>/…` for a nested `/w/<workspace>/teams/<key>/…`; anything else unchanged. */
export function canonicalPath(pathname: string): string {
  const m = NESTED.exec(pathname)
  if (!m) return pathname
  const [whole, parent, key] = m
  let slug = `${parent}-${key}`
  for (const [s, p] of parents) if (p === parent && teamKey(s, p) === key) slug = s
  return scopedPath(slug, pathname.slice(whole.length))
}

/** The nested address of a canonical `/w/<team>/…`; a workspace's path, or an unknown slug, unchanged. */
export function displayPath(pathname: string): string {
  if (NESTED.test(pathname)) return pathname
  const m = FLAT.exec(pathname)
  if (!m) return pathname
  const slug = decodeURIComponent(m[1])
  const parent = parents.get(slug)
  if (!parent) return pathname
  return scopedPath(parent, `/teams/${encodeURIComponent(teamKey(slug, parent))}${pathname.slice(m[0].length)}`)
}

/** `fn` applied to the part of `pathname` after `basename` ("/" or "/canopy"). */
function underBase(basename: string, pathname: string, fn: (p: string) => string): string {
  const base = basename === '/' ? '' : basename
  if (base && !(pathname === base || pathname.startsWith(`${base}/`))) return pathname
  return base + fn(pathname.slice(base.length) || '/')
}

function mapTo(to: To, fn: (p: string) => string): To {
  if (typeof to === 'string') {
    const i = to.search(/[?#]/)
    return i < 0 ? fn(to) : fn(to.slice(0, i)) + to.slice(i)
  }
  return to.pathname === undefined ? to : { ...to, pathname: fn(to.pathname) }
}

/**
 * `inner` (the browser's history), seen by the router in canonical paths and
 * shown to the person in nested ones. Once the team list arrives, an address
 * still in the flat form is rewritten in place (same history entry, same state).
 */
export function teamHistory(inner: History, basename: string, win?: Pick<Window, 'location' | 'history'>): History {
  const canonical = (p: string) => underBase(basename, p, canonicalPath)
  const display = (p: string) => underBase(basename, p, displayPath)
  const canon = (l: Location): Location => ({ ...l, pathname: canonical(l.pathname) })
  onRegister = () => {
    const w = win ?? (typeof window === 'undefined' ? undefined : window)
    if (!w) return
    const { pathname, search, hash } = w.location
    const shown = display(canonical(pathname))
    if (shown !== pathname) w.history.replaceState(w.history.state, '', shown + search + hash)
  }
  return {
    get action() { return inner.action },
    get location() { return canon(inner.location) },
    createHref: (to) => inner.createHref(mapTo(to, display)),
    createURL: (to) => inner.createURL(to),
    encodeLocation: (to) => inner.encodeLocation(to),
    push: (to, state) => inner.push(mapTo(to, display), state),
    replace: (to, state) => inner.replace(mapTo(to, display), state),
    go: (delta) => inner.go(delta),
    listen: (fn) => inner.listen(({ action, location, delta }) => fn({ action, location: canon(location), delta })),
  }
}

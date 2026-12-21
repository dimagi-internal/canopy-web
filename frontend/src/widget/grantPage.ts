/**
 * Which canopy page the widget is on, as the key canopy's server looks up when
 * it decides whether the agent may act as you there.
 *
 * canopy-web is a host of its own MCP (`apps/host_grants/self_host.py`): on a
 * registered page, the widget's token mint also gets canopy a short grant to
 * call canopy's own tools AS you — read-only, except the close review (/ide, /supervisor), whose
 * one write is a button you press in the panel. The server owns the registry —
 * `PAGE_SCOPES` there maps each key to its scopes, and a key it does not know
 * gets no grant. This only NAMES the page; it cannot widen anything, because
 * the scopes come from the server and the tools run with your own access.
 *
 * Keep the keys in step with `PAGE_SCOPES` (a test on each side names them).
 * Every page here declares its selection with `usePageState` and a
 * `backingTool` among its scope's tools.
 */
const RULES: Array<[RegExp, string]> = [
  [/^\/w\/[^/]+\/agents\/[^/]+\/tasks\/?$/, 'agent.tasks'],
  [/^\/w\/[^/]+\/agents\/[^/]+\/skills\/history\/?$/, 'agent.skill_history'],
  [/^\/ide(\/[^/]+)?\/?$/, 'ide'],
  [/^\/supervisor\/?$/, 'supervisor'],
]

/** The grant page key for a router pathname, or '' for a page with none. */
export function grantPageFor(pathname: string): string {
  for (const [pattern, key] of RULES) {
    if (pattern.test(pathname)) return key
  }
  return ''
}

/** The workspace a canopy page belongs to (`/w/<slug>/…`), or ''. */
export function pageWorkspaceFor(pathname: string): string {
  return /^\/w\/([^/]+)/.exec(pathname)?.[1] ?? ''
}

/** The workspace app a canopy page belongs to (`/w/<slug>/apps/<key>/…`), or ''. */
export function pageAppFor(pathname: string): string {
  return /^\/w\/[^/]+\/apps\/([^/?#]+)/.exec(pathname)?.[1] ?? ''
}

/** The widget's token URL for the page on screen now: `page=` when the page has a
 *  grant, and `workspace=` when it is in one — the panel then offers that
 *  workspace's agents (the site's own list in the site's own workspace). On a
 *  workspace app's page, `app=` too: the panel offers the agents bound to that app,
 *  and a conversation started there is held in it. The server checks you may open
 *  it; naming one cannot widen anything. */
export function tokenUrlFor(base: string, pathname: string): string {
  const page = grantPageFor(pathname)
  const workspace = pageWorkspaceFor(pathname)
  const app = workspace ? pageAppFor(pathname) : ''
  const query = [
    page ? `page=${encodeURIComponent(page)}` : '',
    workspace ? `workspace=${encodeURIComponent(workspace)}` : '',
    app ? `app=${encodeURIComponent(app)}` : '',
  ].filter(Boolean).join('&')
  return query ? `${base}?${query}` : base
}

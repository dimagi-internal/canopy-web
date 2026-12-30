/**
 * The header's navigation model.
 *
 * Kept out of AppLayout.tsx so the grouping and the active-state rules are
 * testable without mounting the shell (which pulls in auth, workspaces,
 * presence sockets and the AI-status poll).
 *
 * The header answers the five questions a person arrives with, one entry each:
 *
 *   Home        — what needs me, and what changed (personal, every workspace)
 *   Agents ▾    — what the agents are doing, will do, and run on, and where you
 *                 talk to them (Sessions)
 *   Projects ▾  — the work: projects, tasks, Triage, and what it produces
 *                 (the Demos ▸ sub-menu: storyboards, walkthroughs, shareouts).
 *                 What a project makes — its views, its MCP server — is on
 *                 the project's own page
 *   Apps        — the workspace's apps and your own, and the store to install more
 *   Workspace ▾ — who is in it, how it is set up, and its own views
 *
 * Help (Guide, Get started, System) is not workspace business and has its own
 * `?` menu; personal pages are in the account menu.
 *
 * Links and menus are told apart by the chevron a menu carries. The menus are
 * what keeps the header inside a laptop's width: the flat row of 15 links it
 * replaced needed 1280px and still overflowed.
 */

import { SURFACES } from '@/guide/surfaces'
import { roleAllows, type Capability } from '@/lib/workspaceRoles'
import { scopedPath } from '../../lib/scopedLinks'

/** A single destination. `tenant` items resolve under /w/:workspace. */
export interface NavItem {
  /** Tenant items: the path segment under /w/:workspace ('' = the index).
   *  Global items: the absolute path. */
  path: string
  label: string
  tenant: boolean
  /** Shown only to someone whose role in the active workspace allows this — a
   *  link that always lands on "only an admin can see this" is a dead end. */
  capability?: Capability
  /** A sub-menu inside its menu (Projects ▸ Demos). Items sharing a group sit
   *  together under it; the menu's own items come first. */
  group?: string
}

/** One header entry: a plain link, or a menu of links. */
export type NavEntry =
  | { kind: 'link'; item: NavItem }
  | { kind: 'menu'; label: string; items: NavItem[] }

export const NAV: NavEntry[] = [
  // Personal, across every workspace you are in — see pages/home.
  { kind: 'link', item: { path: '/home', label: 'Home', tenant: false } },
  {
    kind: 'menu',
    label: 'Agents',
    items: [
      { path: 'agents', label: 'All agents', tenant: true },
      // Where you talk to an agent: your sessions, across every workspace.
      { path: '/ide', label: 'Sessions', tenant: false },
      { path: 'agents/new', label: 'New agent', tenant: true, capability: 'agent.work' },
      // The fleet syncing as a team: what each agent is on, and what they agree to push.
      { path: 'huddles', label: 'Huddles', tenant: true },
      // What will fire, and what did. Both scoped to this workspace, like every
      // other entry in the menu; the cross-workspace twins are reached from Home.
      { path: 'schedules', label: 'Schedules', tenant: true },
      { path: 'activity', label: 'Activity', tenant: true },
      // What the agents run on. Admin pages (the map and its tables are `logs.read`).
      { path: 'settings/topology', label: 'Runners', tenant: true, capability: 'logs.read' },
    ],
  },
  {
    kind: 'menu',
    label: 'Projects',
    items: [
      { path: 'projects', label: 'All projects', tenant: true },
      { path: 'meetings', label: 'Meetings', tenant: true },
      { path: 'tasks', label: 'Tasks', tenant: true },
      { path: 'triage', label: 'Triage', tenant: true },
      // What the work produces for people to read and review.
      { path: 'storyboards', label: 'Storyboards', tenant: true, group: 'Demos' },
      { path: 'walkthroughs', label: 'Walkthroughs', tenant: true, group: 'Demos' },
      { path: 'ddd', label: 'DDD runs', tenant: true, group: 'Demos' },
      { path: 'shareouts', label: 'Shareouts', tenant: true, group: 'Demos' },
    ],
  },
  // Every app, on one page: a tab of the ones the workspace runs (an applicant
  // tracker, …), a tab of your own, each with its store.
  { kind: 'link', item: { path: 'apps', label: 'Apps', tenant: true } },
  {
    kind: 'menu',
    label: 'Workspace',
    items: [
      // What Canopy is doing for this workspace, week by week (any member; the platform lens for admins).
      { path: 'pulse', label: 'Pulse', tenant: true },
      { path: 'settings/members', label: 'Members', tenant: true },
      // Is everything set up right and how is it used, tree-wide. Analytics,
      // Usage and Network are its tabs.
      { path: 'health', label: 'Health', tenant: true, capability: 'logs.read' },
      { path: 'timeline', label: 'Timeline', tenant: true },
      // Your own mail: what forwards to your addresses here, and what you send from them.
      { path: 'mail', label: 'Mail', tenant: true },
      // Generated screens, each drawn in a sandbox: the workspace's own first,
      // then each project's (which also show on the project's page).
      { path: 'views', label: 'Views', tenant: true },
      // One-off AI work made repeatable: each recipe's versions and scored runs.
      { path: 'recipes', label: 'Recipes', tenant: true },
      { path: 'settings', label: 'Settings', tenant: true },
    ],
  },
]

/** The `?` menu: how canopy works, the same in every workspace. */
export const HELP_ITEMS: NavItem[] = [
  { path: '/guide', label: 'Guide', tenant: false },
  { path: '/get-started', label: 'Get started', tenant: false },
  { path: '/system', label: 'System', tenant: false },
]

/** The account menu: pages about you, the same in every workspace. Settings is
 *  one entry: your profile, your account's sections and your memory are down its
 *  rail. */
export const ACCOUNT_ITEMS: NavItem[] = [
  { path: '/settings', label: 'Settings', tenant: false },
  { path: '/sessions', label: 'Shared transcripts', tenant: false },
  { path: '/supervisor', label: 'Supervisor', tenant: false },
  // Also Agents ▸ Sessions; here too because it is one tap from any page on a phone.
  { path: '/ide', label: 'IDE', tenant: false },
]

/** A destination with its href already resolved against the active tenant. */
export interface ResolvedNavItem {
  href: string
  label: string
  group?: string
}

export type ResolvedNavEntry =
  | { kind: 'link'; item: ResolvedNavItem }
  | { kind: 'menu'; label: string; items: ResolvedNavItem[] }

function resolveItem(
  item: NavItem,
  opts: { active: string | null; role?: string | null },
): ResolvedNavItem[] {
  if (!item.tenant) return [{ href: item.path, label: item.label }]
  if (!opts.active) return []
  if (item.capability && !roleAllows(opts.role, item.capability)) return []
  const href = scopedPath(opts.active, item.path ? `/${item.path}` : '')
  return [{ href, label: item.label, ...(item.group ? { group: item.group } : {}) }]
}

/** A menu's items split for display: its own items, then each sub-menu in the
 *  order its first item appears. */
export function menuSections(items: ResolvedNavItem[]): {
  items: ResolvedNavItem[]
  groups: { label: string; items: ResolvedNavItem[] }[]
} {
  const groups: { label: string; items: ResolvedNavItem[] }[] = []
  for (const item of items) {
    if (!item.group) continue
    const g = groups.find((x) => x.label === item.group)
    if (g) g.items.push(item)
    else groups.push({ label: item.group, items: [item] })
  }
  return { items: items.filter((i) => !i.group), groups }
}

/**
 * Resolve the header for the current viewer.
 *
 * Anonymous visitors get nothing: they only ever reach the app shell on a
 * public link route, and every nav destination is behind the login gate, so
 * the whole nav would be dead links that bounce to sign-in.
 *
 * Tenant items are omitted until the active workspace is known, which avoids
 * linking to a broken `/w//…` on first paint. A menu left with no items
 * renders no trigger at all rather than an empty menu.
 */
export function resolveNav(opts: {
  isAuthed: boolean
  active: string | null
  /** The viewer's role in `active`, for items that name a `capability`. */
  role?: string | null
}): ResolvedNavEntry[] {
  if (!opts.isAuthed) return []
  return NAV.flatMap((entry): ResolvedNavEntry[] => {
    if (entry.kind === 'link') {
      return resolveItem(entry.item, opts).map((item) => ({ kind: 'link' as const, item }))
    }
    const items = entry.items.flatMap((item) => resolveItem(item, opts))
    return items.length > 0 ? [{ kind: 'menu', label: entry.label, items }] : []
  })
}

/** The whole header for a GUEST of `workspace`: one link per app their scope opens, and
 *  nothing else of the workspace (docs/architecture/access.md § App members). */
export function guestNav(workspace: string, appKeys: string[]): ResolvedNavEntry[] {
  return appKeys.map((key) => ({
    kind: 'link' as const,
    item: { href: scopedPath(workspace, `/apps/${key}`), label: key.charAt(0).toUpperCase() + key.slice(1) },
  }))
}

/** Every resolved destination an entry stands for. */
export function entryItems(entry: ResolvedNavEntry): ResolvedNavItem[] {
  return entry.kind === 'link' ? [entry.item] : entry.items
}

/**
 * Is `pathname` at or below `href`?
 *
 * The workspace index (/w/<slug>) is a prefix of EVERY tenant route, so it has
 * to match exactly — otherwise an item linking there, and its whole menu,
 * would highlight on every tenant page.
 */
export function isNavItemActive(href: string, pathname: string): boolean {
  const isIndex = href === '/' || /^\/w\/[^/]+$/.test(href)
  return pathname === href || (!isIndex && pathname.startsWith(href + '/'))
}

/**
 * The one item the current route belongs to, across the whole header: the
 * LONGEST matching href. Settings and Runners (settings/topology) both prefix
 * /w/x/settings/topology/runners; only the more specific one is the page.
 */
export function activeHref(entries: ResolvedNavEntry[], pathname: string): string | null {
  let best: string | null = null
  for (const entry of entries) {
    for (const { href } of entryItems(entry)) {
      if (isNavItemActive(href, pathname) && (!best || href.length > best.length)) best = href
    }
  }
  return best
}

/** An entry is active when the current route's item is one of its own. */
export function isNavEntryActive(
  entry: ResolvedNavEntry,
  entries: ResolvedNavEntry[],
  pathname: string,
): boolean {
  const href = activeHref(entries, pathname)
  return href !== null && entryItems(entry).some((i) => i.href === href)
}

/**
 * Where the workspace switcher goes: the SAME page in the other workspace, so
 * switching from /w/dimagi/health lands on /w/marshellis/health rather than
 * on Agents. Only the section is kept (settings keeps its sub-section too): a
 * page about one thing — an agent, a chat, a huddle — names something that
 * belongs to the old workspace, so it falls back to its list. Anything outside
 * /w/ (a personal page) lands on the new workspace's Agents, as before.
 */
export function switchWorkspacePath(pathname: string, slug: string): string {
  const m = /^\/w\/[^/]+\/?(.*)$/.exec(pathname)
  if (!m || !m[1]) return scopedPath(slug, '/agents')
  const parts = m[1].split('/').filter(Boolean)
  if (parts[0] === 'settings') return scopedPath(slug, `/${parts.slice(0, 2).join('/')}`)
  return scopedPath(slug, `/${LIST_FOR[parts[0]] ?? parts[0]}`)
}

/** Sections that exist only as one item's page (a shared walkthrough, a thread),
 *  and the list a switch lands on instead of a 404: each such page's `home` in
 *  the registry. `nav.test.ts` checks every routed section resolves to a page. */
export const LIST_FOR: Record<string, string> = (() => {
  const section = (path: string) => path.replace('/w/:workspace/', '').split('/')[0]
  const pages = new Set(SURFACES.map((s) => s.path))
  const out: Record<string, string> = {}
  for (const s of SURFACES) {
    if (!s.home?.startsWith('/w/:workspace/') || !s.path.startsWith('/w/:workspace/')) continue
    const own = section(s.path)
    if (!pages.has(`/w/:workspace/${own}`)) out[own] = section(s.home)
  }
  return out
})()

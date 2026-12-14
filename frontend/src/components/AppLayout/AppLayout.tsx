import { useEffect, useLayoutEffect, useState, useRef } from 'react'
import { Outlet, Link, Navigate, matchPath, useLocation, useNavigationType, useParams, useNavigate, useSearchParams } from 'react-router-dom'
import { clsx } from 'clsx'
import { ChevronDown, CircleHelp } from 'lucide-react'
import { PresenceBadge, pageKeyFor, usePresence } from 'canopy-ui/presence'
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSub,
  DropdownMenuSubContent,
  DropdownMenuSubTrigger,
  DropdownMenuTrigger,
} from 'canopy-ui/ui'
import { useAuth } from '@/auth/AuthProvider'
import { useTheme } from '@/theme/ThemeProvider'
import { WorkspaceProvider, useGuestWorkspace, useWorkspace, useWorkspaceRole } from '@/workspace/WorkspaceProvider'
import { guestAppKeys } from '@/api/guests'
import { getMenuAgents, menuEntryHref, setMenuAgents, type AccountMenuEntry, type MenuAgent } from '@/api/accountMenu'
import { buildMenu, MORE, type MenuDecl } from '@/workspaceApps/appNav'
import { errorText } from '@/api/problem'
import { refreshAccountMenu, setAccountMenu, useAccountMenu } from './accountMenuStore'
import { scopedPath } from '@/lib/scopedLinks'
import { wsUrl } from '@/lib/wsUrl'
import { usePresenceReconnectNonce } from '@/presence/usePresenceReconnectNonce'
import { canopyPresenceRules } from '@/presence/routes'
import { CanopyWidget } from '@/widget/CanopyWidget'
import { CommandPalette } from '@/components/work/CommandPalette'
import { KeyboardHelp } from '@/components/work/KeyboardHelp'
import { ACCOUNT_ITEMS, HELP_ITEMS, activeHref, guestNav, isNavEntryActive, menuSections, resolveNav, switchWorkspacePath, type ResolvedNavEntry, type ResolvedNavItem } from './nav'
import { CanopyWordmark } from '@/brand/CanopyWordmark'
import { useAppBarHidden } from './appBarStore'
import { isAppPagePath, useAppChrome } from '@/workspaceApps/appChrome'

/** Most agents a menu item lists; the server holds the same limit. */
const MENU_MAX_AGENTS = 12
const agentRef = (a: { workspace: string; slug: string }) => `${a.workspace}/${a.slug}`

/**
 * The account menu's entries (`docs/architecture/account-menu.md`): one list, whatever the app, in the
 * person's order. A local app adds the items they turned on in its settings; a workspace app, from any of
 * their workspaces, is there because they added it (the star on its header, or Settings → Your menu). An
 * entry with a sub-menu opens to show it (a second tap, not a hover, so it works on a phone): an agent item
 * lists its agents beside any links (Meeting, under Voice assistant), and "Choose agents…" picks which; a
 * workspace app lists its pages grouped as its own header groups them (`buildMenu`). The entries come from a
 * store loaded with the page, so they're there at once.
 */
export function AccountMenuItems({ onNavigate }: { onNavigate: () => void }) {
  const menu = useAccountMenu()
  const [openId, setOpenId] = useState<string | null>(null)
  const [choosing, setChoosing] = useState<string | null>(null)

  // Shown from the store at once; refreshed in the background each time the menu opens.
  useEffect(() => { void refreshAccountMenu() }, [])

  if (!menu?.items.length) return null
  const manyWorkspaces = new Set(menu.items.filter((e) => e.workspace).map((e) => e.workspace)).size > 1
  const row = 'block w-full px-3 py-2 text-left text-sm text-foreground-secondary hover:bg-muted'
  const sub = 'block w-full py-1.5 pl-6 pr-3 text-left text-sm text-foreground-secondary hover:bg-muted'
  const heading = 'pb-0.5 pl-6 pr-3 pt-1.5 text-[10px] font-semibold uppercase tracking-wider text-muted-foreground'
  return (
    <div className="border-t border-border" data-testid="app-menu-items">
      {menu.items.map((entry) => {
        const where = manyWorkspaces && entry.workspace_name
          ? <span className="ml-1.5 text-xs text-muted-foreground">{entry.workspace_name}</span>
          : null
        const agents = entry.pick === 'agent'
        if (!agents && !entry.links.length && !entry.pages.length) {
          return (
            <Link key={entry.id} to={menuEntryHref(entry)} onClick={onNavigate} className={row}>
              {entry.label}{where}
            </Link>
          )
        }
        const expanded = openId === entry.id
        const grouped = entry.pages.length ? buildMenu(entry.pages, entry.page_menu as MenuDecl | null) : null
        const page = (p: { slug: string; title: string; path: string }) => (
          <Link key={p.slug} to={p.path} onClick={onNavigate} className={sub}>{p.title}</Link>
        )
        return (
          <div key={entry.id}>
            <button
              type="button"
              aria-expanded={expanded}
              onClick={() => { setOpenId(expanded ? null : entry.id); setChoosing(null) }}
              className={clsx(row, 'flex items-center justify-between')}
            >
              <span>{entry.label}{where}</span>
              <ChevronDown className={clsx('h-3.5 w-3.5 transition-transform', expanded && 'rotate-180')} aria-hidden />
            </button>
            {expanded && choosing === entry.id && (
              <ChooseAgents entry={entry} onDone={() => setChoosing(null)} />
            )}
            {expanded && choosing !== entry.id && (
              <div className="pb-1">
                {entry.links.map((link) => (
                  <Link key={link.path} to={link.path} onClick={onNavigate} className={sub}>
                    {link.label}
                  </Link>
                ))}
                {grouped && (
                  <>
                    {grouped.primary.map(page)}
                    {grouped.groups.map((g) => (
                      <div key={g.label} role="group" aria-label={g.label}>
                        <div className={heading}>{g.label}</div>
                        {g.pages.map(page)}
                      </div>
                    ))}
                    {grouped.more.length > 0 && (
                      <div role="group" aria-label={MORE}>
                        {(grouped.primary.length > 0 || grouped.groups.length > 0) && <div className={heading}>{MORE}</div>}
                        {grouped.more.map(page)}
                      </div>
                    )}
                  </>
                )}
                {agents && entry.agents.length === 0 && (
                  <div className="py-1.5 pl-6 pr-3 text-xs text-muted-foreground">No agents you can use yet</div>
                )}
                {agents && entry.agents.map((agent) => (
                  <Link key={agentRef(agent)} to={menuEntryHref(entry, agent)} onClick={onNavigate} className={sub}>
                    {agent.name}
                  </Link>
                ))}
                {agents && (
                  <button type="button" onClick={() => setChoosing(entry.id)} className={clsx(sub, 'text-xs text-muted-foreground')}>
                    Choose agents…
                  </button>
                )}
              </div>
            )}
          </div>
        )
      })}
    </div>
  )
}

/** Tick the agents a menu item lists. The ones it lists now come first, in their order. */
function ChooseAgents({ entry, onDone }: { entry: AccountMenuEntry; onDone: () => void }) {
  const [all, setAll] = useState<MenuAgent[] | null>(null)
  const [picked, setPicked] = useState<string[]>(() => (entry.chosen ? entry.agents.map(agentRef) : []))
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)

  useEffect(() => {
    let live = true
    getMenuAgents()
      .then((agents) => { if (live) setAll(agents) })
      .catch((e: unknown) => { if (live) setError(errorText(e, 'Failed to load your agents')) })
    return () => { live = false }
  }, [])

  const order = new Map(picked.map((r, i) => [r, i]))
  const shown = [...(all ?? [])].sort((a, b) => (order.get(agentRef(a)) ?? 1e9) - (order.get(agentRef(b)) ?? 1e9))

  function toggle(ref: string) {
    setPicked((p) => (p.includes(ref) ? p.filter((r) => r !== ref) : [...p, ref]))
  }

  async function save(refs: string[]) {
    setBusy(true)
    setError(null)
    try {
      const agents = refs.map((r) => { const [workspace, slug] = r.split('/'); return { workspace, slug } })
      setAccountMenu(await setMenuAgents(entry, agents))
      onDone()
    } catch (e) {
      setError(errorText(e, 'Failed to save your agents'))
    } finally {
      setBusy(false)
    }
  }

  return (
    <div className="pb-2 pl-6 pr-3" data-testid="choose-agents">
      <div className="py-1 text-xs text-muted-foreground">
        {picked.length ? `Showing ${picked.length}` : 'Showing every agent you can use'}
      </div>
      {all === null && !error && <div className="py-1 text-xs text-muted-foreground">Loading…</div>}
      <div className="max-h-64 overflow-y-auto">
        {shown.map((agent) => {
          const ref = agentRef(agent)
          const on = picked.includes(ref)
          return (
            <label key={ref} className="flex min-h-9 cursor-pointer items-center gap-2 text-sm text-foreground-secondary">
              <input
                type="checkbox"
                checked={on}
                disabled={busy || (!on && picked.length >= MENU_MAX_AGENTS)}
                onChange={() => toggle(ref)}
              />
              <span className="truncate">{agent.name}</span>
            </label>
          )
        })}
      </div>
      {error && <div role="alert" className="py-1 text-xs text-destructive">{error}</div>}
      <div className="mt-1 flex items-center gap-2">
        <button type="button" disabled={busy} onClick={() => void save(picked)}
          className="rounded-md bg-primary px-2.5 py-1 text-xs font-medium text-primary-foreground disabled:opacity-50">
          Save
        </button>
        <button type="button" disabled={busy} onClick={onDone} className="px-1 py-1 text-xs text-muted-foreground hover:text-foreground">
          Cancel
        </button>
        {entry.chosen && (
          <button type="button" disabled={busy} onClick={() => void save([])}
            className="ml-auto px-1 py-1 text-xs text-muted-foreground hover:text-foreground">
            Show all
          </button>
        )}
      </div>
    </div>
  )
}

function UserMenu() {
  const auth = useAuth()
  const { theme, setTheme } = useTheme()
  const [open, setOpen] = useState(false)
  const menuRef = useRef<HTMLDivElement>(null)

  // Close on outside click.
  useEffect(() => {
    if (!open) return
    function handleClick(e: MouseEvent) {
      if (menuRef.current && !menuRef.current.contains(e.target as Node)) {
        setOpen(false)
      }
    }
    document.addEventListener('mousedown', handleClick)
    return () => document.removeEventListener('mousedown', handleClick)
  }, [open])

  // Load what apps add to the menu before it's opened, so it doesn't wait on the server.
  const signedIn = auth.status === 'authenticated'
  useEffect(() => { if (signedIn) void refreshAccountMenu() }, [signedIn])

  if (auth.status !== 'authenticated') return null

  const csrfToken = (document.cookie.match(/(?:^|;\s*)csrftoken=([^;]+)/)?.[1] ?? '')
  const initials = (auth.user.name || auth.user.email).slice(0, 1).toUpperCase()

  const segBtn = (active: boolean) =>
    clsx(
      'flex-1 rounded-md border px-2 py-1.5 text-xs capitalize transition-colors disabled:opacity-50',
      active
        ? 'border-primary/30 bg-primary/10 text-primary font-medium'
        : 'border-border text-muted-foreground hover:bg-muted hover:text-foreground-secondary',
    )

  return (
    <div className="relative" ref={menuRef}>
      <button
        type="button"
        onClick={() => setOpen(!open)}
        aria-label="Account menu"
        className="flex min-h-11 min-w-11 shrink-0 items-center justify-center gap-2 rounded-full border border-border bg-card p-1 hover:bg-muted sm:min-h-0 sm:min-w-0 sm:justify-start sm:pr-3"
      >
        {auth.user.avatar_url ? (
          <img src={auth.user.avatar_url} alt="" className="h-6 w-6 shrink-0 rounded-full object-cover" />
        ) : (
          <span className="h-6 w-6 shrink-0 rounded-full bg-primary text-primary-foreground text-xs font-semibold flex items-center justify-center">
            {initials}
          </span>
        )}
        <span className="hidden sm:inline text-xs text-foreground-secondary max-w-[12rem] truncate">{auth.user.email}</span>
      </button>

      {open && (
        <div className="absolute right-0 top-full mt-1 w-64 overflow-hidden rounded-lg border border-input bg-card shadow-lg z-50">
          <div className="border-b border-border px-3 py-2 text-xs text-muted-foreground">
            Signed in as
            <div className="truncate text-foreground-secondary">{auth.user.email}</div>
          </div>

          {/* Theme */}
          <div className="border-b border-border px-3 py-2">
            <div className="mb-1.5 text-[10px] font-semibold uppercase tracking-wider text-muted-foreground">Theme</div>
            <div className="flex gap-1">
              {(['light', 'dark'] as const).map((t) => (
                <button key={t} type="button" onClick={() => setTheme(t)} className={segBtn(theme === t)}>
                  {t}
                </button>
              ))}
            </div>
          </div>

          {/* Personal pages: yours in every workspace, so they sit with your
              account rather than in the workspace nav. Supervisor is the phone
              and menubar view of Home. Every entry shows at every width. */}
          {ACCOUNT_ITEMS.map(({ path, label }) => (
            <Link
              key={path}
              to={path}
              onClick={() => setOpen(false)}
              className="block px-3 py-2 text-sm text-foreground-secondary hover:bg-muted"
            >
              {label}
            </Link>
          ))}

          <AccountMenuItems onNavigate={() => setOpen(false)} />
          <Link to="/settings/account#menu-apps" onClick={() => setOpen(false)} data-testid="menu-add-apps"
                className="block border-t border-border px-3 py-2 text-xs text-muted-foreground hover:bg-muted">
            Arrange this menu, add apps…
          </Link>

          <form method="post" action="/accounts/logout/" className="border-t border-border">
            <input type="hidden" name="csrfmiddlewaretoken" value={decodeURIComponent(csrfToken)} />
            <button
              type="submit"
              className="w-full px-3 py-2 text-left text-sm text-foreground-secondary hover:bg-muted"
            >
              Sign out
            </button>
          </form>
        </div>
      )}
    </div>
  )
}

// The `?` menu — Guide, Get started, System: how canopy works, the same in
// every workspace, so not filed under any of them.
function HelpMenu() {
  return (
    <DropdownMenu>
      <DropdownMenuTrigger
        aria-label="Help"
        className="hidden min-h-11 items-center rounded px-2 text-muted-foreground hover:bg-card/50 hover:text-foreground-secondary sm:min-h-0 md:flex md:py-1.5"
      >
        <CircleHelp className="h-4 w-4" aria-hidden="true" />
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" className="min-w-40">
        {HELP_ITEMS.map((item) => (
          <DropdownMenuItem key={item.path} className="cursor-pointer" render={<Link to={item.path} />}>
            {item.label}
          </DropdownMenuItem>
        ))}
      </DropdownMenuContent>
    </DropdownMenu>
  )
}

// Workspace switcher and create affordance. Anyone in a workspace gets the
// picker, even with only one in it: it is what says which workspace you are in
// (a bare "+ Workspace" read as "you are in none"), and create is its last
// option. With no workspace at all, create is the only control.
/** Navigation state the switcher sets, so the move notice knows the person chose it. */
export const SWITCHED = { workspaceSwitch: true } as const

function WorkspaceSwitcher() {
  const { workspaces, active, remember } = useWorkspace()
  const navigate = useNavigate()
  const { pathname } = useLocation()
  const [params] = useSearchParams()
  // Home spans every workspace, so here the switcher is Home's scope: "All
  // workspaces" by default, and picking one filters Home (and moves the menus
  // with it) instead of leaving for that workspace's Agents.
  const onHome = pathname === '/home'
  const homeScope = params.get('workspace') ?? ''
  // TWO independent decisions, which is the entire point of this component.
  // Whether to show the PICKER depends on being in a workspace at all.
  // Whether to offer CREATE does not depend on anything. Conflating them is what
  // left a one-workspace user with no path to a second and a zero-workspace user
  // with no path at all — and the first fix of it left a five-workspace user
  // with no path to a sixth.
  //
  // With a switcher, CREATE is its last option rather than a second control
  // beside it: the top bar on a phone had no room for both, and "+ Workspace"
  // broke onto two lines between the picker and the avatar.
  if (workspaces.length > 0) {
    return (
      <select
        aria-label="Workspace"
        className="min-h-11 max-w-40 rounded border border-input bg-input px-2 py-1 text-[13px] text-foreground sm:min-h-0"
        value={onHome ? homeScope : (active ?? '')}
        onChange={(e) => {
          const v = e.target.value
          if (v === NEW_WORKSPACE) navigate('/new-workspace')
          else if (onHome) {
            if (v) remember(v)
            navigate(v ? `/home?workspace=${encodeURIComponent(v)}` : '/home', { state: SWITCHED })
          } else navigate(switchWorkspacePath(pathname, v), { state: SWITCHED })
        }}
      >
        {onHome && <option value="">All workspaces</option>}
        {/* Plain names, tree ORDER only: a division follows its parent, but carries
            no glyph or indent — someone who is only in CommCare should just see
            "CommCare", not a branch marker pointing at an org they can't open. */}
        {workspaceTree(workspaces).map(({ w }) => (
          <option key={w.slug} value={w.slug}>
            {w.kind === 'team' ? `${w.display_name} (team)` : w.display_name}
          </option>
        ))}
        <option value={NEW_WORKSPACE}>+ New workspace…</option>
      </select>
    )
  }
  return <NewWorkspaceLink />
}

// Opening something that lives in another workspace (a Connect session from
// Dimagi's list) moves the switcher with it. Say so, once, with the way back,
// rather than letting the header change under the person. A move the person
// made with the switcher, or by going Back, needs no notice.
function WorkspaceMoveNotice() {
  const { workspaces, active } = useWorkspace()
  const location = useLocation()
  const navType = useNavigationType()
  const navigate = useNavigate()
  const prev = useRef<string | null>(null)
  const [moved, setMoved] = useState<{ from: string; to: string } | null>(null)
  const chosen = (location.state as { workspaceSwitch?: boolean } | null)?.workspaceSwitch === true || navType === 'POP'
  useEffect(() => {
    const before = prev.current
    prev.current = active
    if (!before || !active || before === active) return
    setMoved(chosen ? null : { from: before, to: active })
    // Only a change of workspace counts; `chosen` is read as of that change.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [active])
  useEffect(() => {
    if (!moved) return
    const t = setTimeout(() => setMoved(null), 10_000)
    return () => clearTimeout(t)
  }, [moved])
  if (!moved) return null
  const name = (slug: string) => workspaces.find((w) => w.slug === slug)?.display_name ?? slug
  return (
    <div role="status" className="border-b border-border bg-primary/5 text-[13px]">
      <div className="mx-auto flex max-w-7xl items-center gap-3 px-4 py-1.5 sm:px-6">
        <span className="min-w-0 flex-1 text-foreground-secondary">
          Opened in <span className="font-medium text-foreground">{name(moved.to)}</span>: it lives there,
          so the switcher moved from {name(moved.from)}.
        </span>
        <button type="button" onClick={() => navigate(-1)} className="shrink-0 font-medium text-primary hover:underline">
          Back
        </button>
        <button type="button" onClick={() => setMoved(null)} aria-label="Dismiss" className="shrink-0 text-muted-foreground hover:text-foreground">
          ×
        </button>
      </div>
    </div>
  )
}

// Workspaces nest (an org above its divisions), so the switcher lists them as a
// tree: each child directly under its parent (ordering only; the switcher shows
// plain names). A workspace whose parent
// the caller cannot see (a division owner, not an org member) is a root here.
export function workspaceTree<T extends { slug: string; parent?: string | null }>(
  workspaces: T[],
): { w: T; depth: number }[] {
  const visible = new Set(workspaces.map((w) => w.slug))
  const out: { w: T; depth: number }[] = []
  const walk = (parent: string | null, depth: number) => {
    for (const w of workspaces) {
      const p = w.parent && visible.has(w.parent) ? w.parent : null
      if (p === parent && depth < 8) {
        out.push({ w, depth })
        walk(w.slug, depth + 1)
      }
    }
  }
  walk(null, 0)
  return out
}

// Not a legal workspace slug (slugs are [a-z0-9-]), so it cannot collide with one.
const NEW_WORKSPACE = '__new__'

/** The one affordance that must never be conditional on how many workspaces
 *  you already have. Routes to the first-run screen, which owns the form. */
function NewWorkspaceLink() {
  return (
    <Link
      to="/new-workspace"
      className="whitespace-nowrap text-xs text-muted-foreground hover:text-foreground"
    >
      + Workspace
    </Link>
  )
}

// One presence socket per tab, mounted here so it persists across
// navigation (usePresence re-keys on pathname change without reconnecting).
//
// Keyed by `reconnectNonce` from the parent: the PresenceConsumer only
// re-reads the user's visibility preference on `presence.enter` — i.e. on
// the NEXT navigation (see apps/realtime/presence_consumer.py). A user who
// just opted out via the Settings toggle would otherwise still show as
// visible on whatever page they're already on, until they happen to
// navigate somewhere. Bumping `reconnectNonce` changes this component's
// `key`, which makes React tear down the old instance (closing its socket
// in the `usePresence` cleanup) and mount a fresh one — a full reconnect
// that sends a brand new `presence.enter` under the just-saved preference.
// Simplest correct fix that needs no new imperative API on the shared
// `usePresence` hook from canopy-ui.
function PresenceHeaderBadge() {
  const { pathname } = useLocation()
  const location = pageKeyFor('canopy', pathname, canopyPresenceRules)
  const { viewers } = usePresence({ url: wsUrl('ws/presence/'), location })
  return <PresenceBadge viewers={viewers} />
}

const triggerClass = (active: boolean) =>
  clsx(
    'flex shrink-0 items-center gap-1 rounded px-3 py-1.5 text-sm font-medium transition-colors',
    active
      ? 'text-foreground bg-card'
      : 'text-muted-foreground hover:text-foreground-secondary hover:bg-card/50',
  )

// The phone menu is one flat list, so a section header has to read as a
// divider, not as one more muted row: a rule above it, full-contrast text,
// and links indented under it.
const MOBILE_SECTION = 'flex flex-col gap-0.5 mt-2 border-t border-border pt-3 pb-1 [&>a]:pl-5'
const MOBILE_SECTION_HEADER = 'px-3 pb-1 text-xs font-bold uppercase tracking-wider text-foreground'
// A sub-menu (Projects ▸ Demos) on the phone: a quieter label, its links indented once more.
const MOBILE_SUBSECTION_HEADER = 'pl-5 pr-3 pt-2 pb-1 text-xs font-semibold text-muted-foreground'

function DesktopNavEntry({ entry, nav }: { entry: ResolvedNavEntry; nav: ResolvedNavEntry[] }) {
  const { pathname } = useLocation()
  const active = isNavEntryActive(entry, nav, pathname)
  if (entry.kind === 'link') {
    return (
      <Link to={entry.item.href} className={triggerClass(active)} aria-current={active ? 'page' : undefined}>
        {entry.item.label}
      </Link>
    )
  }
  const current = activeHref(nav, pathname)
  const { items, groups } = menuSections(entry.items)
  const menuItem = (item: ResolvedNavItem) => (
    <DropdownMenuItem
      key={item.href}
      className={clsx('cursor-pointer', item.href === current && 'text-foreground font-medium')}
      render={<Link to={item.href} />}
    >
      {item.label}
    </DropdownMenuItem>
  )
  return (
    <DropdownMenu>
      <DropdownMenuTrigger className={triggerClass(active)}>
        {entry.label}
        <ChevronDown className="h-3.5 w-3.5 opacity-60" aria-hidden="true" />
      </DropdownMenuTrigger>
      <DropdownMenuContent align="start" className="min-w-44">
        {items.map(menuItem)}
        {groups.map((group) => (
          <DropdownMenuSub key={group.label}>
            <DropdownMenuSubTrigger
              className={clsx(group.items.some((i) => i.href === current) && 'text-foreground font-medium')}
            >
              {group.label}
            </DropdownMenuSubTrigger>
            <DropdownMenuSubContent className="min-w-40">{group.items.map(menuItem)}</DropdownMenuSubContent>
          </DropdownMenuSub>
        ))}
      </DropdownMenuContent>
    </DropdownMenu>
  )
}

export function AppLayout() {
  // Read the workspace off the address, not the matched route's params: an
  // address no route matches (a stale or mistyped /w/<slug>/… link) has no
  // :workspace param, and the header then showed the LAST workspace used while
  // the page said "not found" — naming the wrong tenant on the page you are on.
  const { workspace } = useParams()
  const { pathname } = useLocation()
  const fromPath = matchPath({ path: '/w/:workspace', end: false }, pathname)?.params.workspace
  return (
    <WorkspaceProvider urlSlug={workspace ?? fromPath ?? null}>
      <AppShell />
    </WorkspaceProvider>
  )
}

function AppShell() {
  const location = useLocation()
  // The page subtree is keyed on the tenant. React Router reuses a route's
  // element when only a PARAM changes, so switching /w/a/agents → /w/b/agents
  // kept AgentsPage (and every other tenant page that fetches on mount) alive
  // showing workspace a's rows under workspace b's name. Keying here fixes it
  // for every tenant page at once instead of asking each to depend on the slug.
  const { workspace: tenantKey } = useParams()
  const auth = useAuth()
  const { active } = useWorkspace()
  const [mobileOpen, setMobileOpen] = useState(false)
  // See `PresenceHeaderBadge` above for why bumping this forces a full
  // socket reconnect rather than something lighter.
  const presenceReconnectNonce = usePresenceReconnectNonce()

  // Anonymous visitors only ever reach the app shell on a public link route
  // (/w/:ws/walkthrough/:id, /w/:ws/review/:id — see AuthProvider). Every nav destination
  // is behind the login gate, so the whole nav (inline + mobile hamburger)
  // would be dead links that bounce to sign-in. Show just the wordmark instead.
  const isAuthed = auth.status === 'authenticated'

  // See `nav.ts` for the grouping and why the header is menus rather than a
  // flat row of links.
  const role = useWorkspaceRole(active)
  // A guest of the workspace in the address (never a member of it) sees only the apps their
  // scope opens; anywhere else in that workspace sends them to the first of them.
  const guest = useGuestWorkspace(tenantKey)
  const guestApps = guestAppKeys(guest)
  const nav = guest ? guestNav(guest.slug, guestApps) : resolveNav({ isAuthed, active, role })
  const currentHref = activeHref(nav, location.pathname)
  const guestElsewhere = !!guest && guestApps.length > 0
    && !guestApps.some((k) => matchPath({ path: scopedPath(guest.slug, `/apps/${k}`), end: false }, location.pathname))

  // Collapse the mobile menu whenever the route changes (e.g. tapping a link).
  useEffect(() => {
    setMobileOpen(false)
  }, [location.pathname])

  function navLinkClass(path: string, block: boolean) {
    return clsx(
      'text-sm font-medium rounded transition-colors',
      block ? 'block px-3 py-2' : 'px-3 py-1.5',
      path === currentHref
        ? 'text-foreground bg-card'
        : 'text-muted-foreground hover:text-foreground-secondary hover:bg-card/50',
    )
  }

  // Full-bleed surfaces own their scroll: the shell is exactly one screen
  // tall and the page scrolls inside it. Everything else flows and the
  // document scrolls.
  const fullBleed =
    location.pathname.startsWith('/ddd') ||
    location.pathname.startsWith('/review') ||
    /^\/w\/[^/]+\/review\//.test(location.pathname) ||
    location.pathname.startsWith('/timeline') ||
    // The session IDE: a project tree beside the open chat, each scrolling itself.
    location.pathname.startsWith('/ide') ||
    // Your own page (/me, /people/me, /settings/…): a rail beside the open section.
    /^\/(me|people\/me|settings)(\/|$)/.test(location.pathname) ||
    // An individual Agent Workspace (/agents/<slug>) is a full-bleed workbench
    // like DDD; the bare /agents LIST stays in the standard container.
    /^\/agents\/[^/]+/.test(location.pathname) ||
    // The standalone live chat (/w/:ws/sessions/:id) is a full-height surface —
    // the composer must sit at the viewport bottom with the list scrolling
    // above it, not flow inside the padded max-w container.
    /\/sessions\/[^/]+/.test(location.pathname)
  // /ide can fold the app bar away for vertical room; its own ☰ brings it back.
  const appBarHidden = useAppBarHidden() && location.pathname.startsWith('/ide')
  // An installed app's page takes the whole width, unpadded: its own header and frame lay it out
  // (`WorkspaceAppPage`). One whose page asks for it lets this bar fold away (`appChrome.ts`): sticky,
  // sliding up while the person scrolls down, gone while the app's toggle has folded it.
  const appPage = isAppPagePath(location.pathname)
  const chrome = useAppChrome()
  const collapsible = appPage && chrome.collapsible
  const chromeFolded = collapsible && chrome.folded
  const chromeAway = collapsible && chrome.away && !mobileOpen
  const headerRef = useRef<HTMLElement>(null)
  // The bar's height, for the app header that sticks under it (`--canopy-header-h`).
  useLayoutEffect(() => {
    const el = headerRef.current
    if (!collapsible || !el) return
    const root = document.documentElement
    const publish = () => root.style.setProperty('--canopy-header-h', `${el.offsetHeight}px`)
    publish()
    const observer = typeof ResizeObserver === 'undefined' ? null : new ResizeObserver(publish)
    observer?.observe(el)
    return () => {
      observer?.disconnect()
      root.style.removeProperty('--canopy-header-h')
    }
  }, [collapsible, chromeFolded])

  return (
    <div
      className={clsx(
        'bg-background text-foreground-secondary',
        fullBleed ? 'flex h-dvh flex-col overflow-hidden' : 'min-h-screen',
      )}
    >
      {!appBarHidden && !chromeFolded && (
      <header
        ref={headerRef}
        data-testid="canopy-top-bar"
        className={clsx(
          'shrink-0 border-b border-border bg-background',
          collapsible ? 'sticky top-0 z-30 transition-transform duration-200' : 'relative',
          chromeAway && '-translate-y-full',
        )}
      >
        <div className={clsx('mx-auto px-4 sm:px-6 py-3 flex items-center justify-between gap-3', appPage ? 'max-w-none' : 'max-w-7xl')}>
          {isAuthed ? (
            <Link to="/home" className="flex min-h-11 shrink-0 items-center text-lg font-semibold text-foreground sm:min-h-0"><CanopyWordmark /></Link>
          ) : (
            <span className="text-lg font-semibold text-foreground shrink-0"><CanopyWordmark /></span>
          )}
          <div className="flex min-w-0 items-center gap-2 md:gap-3">
            {/* Home and Sessions are links; Agents, Projects and Workspace are
                menus (they carry the chevron). See `nav.ts`. */}
            <nav className="hidden md:flex gap-0.5" aria-label="Main">
              {nav.map((entry) => (
                <DesktopNavEntry key={entry.kind === 'link' ? entry.item.href : entry.label} entry={entry} nav={nav} />
              ))}
            </nav>
            {isAuthed && <HelpMenu />}
            {isAuthed && <WorkspaceSwitcher />}
            {isAuthed && <PresenceHeaderBadge key={presenceReconnectNonce} />}
            <UserMenu />
            {isAuthed && (
            <button
              type="button"
              onClick={() => setMobileOpen((o) => !o)}
              aria-label="Toggle navigation menu"
              aria-expanded={mobileOpen}
              className="-mr-1 flex min-h-11 min-w-11 items-center justify-center rounded text-foreground-secondary hover:bg-card hover:text-foreground-secondary md:hidden"
            >
              <svg className="h-5 w-5" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round">
                {mobileOpen ? (
                  <>
                    <line x1="6" y1="6" x2="18" y2="18" />
                    <line x1="6" y1="18" x2="18" y2="6" />
                  </>
                ) : (
                  <>
                    <line x1="3" y1="6" x2="21" y2="6" />
                    <line x1="3" y1="12" x2="21" y2="12" />
                    <line x1="3" y1="18" x2="21" y2="18" />
                  </>
                )}
              </svg>
            </button>
            )}
          </div>
        </div>
        {mobileOpen && (
          <>
            {/* Backdrop: tap anywhere outside the panel to dismiss. */}
            <button
              type="button"
              aria-hidden="true"
              tabIndex={-1}
              onClick={() => setMobileOpen(false)}
              // Hung off the header (`top-full`), not a fixed `top-[53px]`: the
              // header is 69px on a phone, so the constant left a strip of the
              // header covered by the backdrop.
              className="md:hidden absolute left-0 right-0 top-full h-dvh z-30 bg-background/40 cursor-default"
            />
            {/* One flat scrolling list under section headers — deliberately
                not an accordion. The desktop grouping survives as labels, but
                every destination stays one tap away, which is what matters on
                a phone. */}
            <nav
              aria-label="Main"
              className="md:hidden absolute left-0 right-0 top-full z-40 border-b border-border bg-background px-3 py-2 shadow-lg flex flex-col gap-1 max-h-[calc(100dvh-69px)] overflow-y-auto"
            >
              {nav.map((entry) =>
                entry.kind === 'link' ? (
                  <Link key={entry.item.href} to={entry.item.href} className={navLinkClass(entry.item.href, true)}>
                    {entry.item.label}
                  </Link>
                ) : (
                  <div key={entry.label} className={MOBILE_SECTION}>
                    <div className={MOBILE_SECTION_HEADER}>
                      {entry.label}
                    </div>
                    {menuSections(entry.items).items.map((item) => (
                      <Link key={item.href} to={item.href} className={navLinkClass(item.href, true)}>
                        {item.label}
                      </Link>
                    ))}
                    {menuSections(entry.items).groups.map((group) => (
                      <div key={group.label} className="flex flex-col gap-0.5 [&>a]:pl-8">
                        <div className={MOBILE_SUBSECTION_HEADER}>{group.label}</div>
                        {group.items.map((item) => (
                          <Link key={item.href} to={item.href} className={navLinkClass(item.href, true)}>
                            {item.label}
                          </Link>
                        ))}
                      </div>
                    ))}
                  </div>
                ),
              )}
              <div className={MOBILE_SECTION}>
                <div className={MOBILE_SECTION_HEADER}>
                  Help
                </div>
                {HELP_ITEMS.map((item) => (
                  <Link key={item.path} to={item.path} className={navLinkClass(item.path, true)}>
                    {item.label}
                  </Link>
                ))}
              </div>
            </nav>
          </>
        )}
      </header>
      )}
      {isAuthed && !appBarHidden && (
        <WorkspaceMoveNotice />
      )}
      {fullBleed ? (
        // DDD (and the narrative editor at /review) is a full-bleed workspace:
        // persistent left rail + wide main. The page owns its own scroll.
        // `flex-1 min-h-0` under an `h-dvh` column, NOT `h-[calc(100vh-53px)]`.
        // 53px was the DESKTOP header. On a phone the 44px tap targets make it
        // 69px, so every full-bleed page was 16px taller than the screen and
        // scrolled past its own bottom. `dvh` also follows the mobile URL bar,
        // which `vh` does not.
        <main className="min-h-0 flex-1">{guestElsewhere ? <Navigate to={nav[0].kind === 'link' ? nav[0].item.href : '/home'} replace /> : <Outlet key={tenantKey ?? ''} />}</main>
      ) : appPage ? (
        // An app page: the whole width, no gutter or top padding of the shell's own (the app's header
        // and frame set their own), so the app starts right under the bar.
        <main className="w-full">{guestElsewhere ? <Navigate to={nav[0].kind === 'link' ? nav[0].item.href : '/home'} replace /> : <Outlet key={tenantKey ?? ''} />}</main>
      ) : (
        // `px-6` unconditionally, on top of the `p-6` several pages set for
        // themselves, spent 96px of a 375px screen on padding — a quarter of the
        // width, before any content. The gutter now scales with the viewport;
        // the header above already did this.
        <main className="mx-auto max-w-7xl px-4 py-6 sm:px-6 sm:py-8">{guestElsewhere ? <Navigate to={nav[0].kind === 'link' ? nav[0].item.href : '/home'} replace /> : <Outlet key={tenantKey ?? ''} />}</main>
      )}
      {/* Inside the authenticated shell only: it mints a token for the signed-in
          user, and a launcher on a chrome-less public viewer (/share, /storyboard,
          /invite) would be both useless and wrong. Renders nothing unless the
          deployment turns it on — see GET /api/embed/self. */}
      <CanopyWidget />
      {/* ⌘K and `?`: signed-in only; the palette searches the active workspace. */}
      {isAuthed && active && <CommandPalette workspace={active} nav={nav} />}
      {isAuthed && <KeyboardHelp />}
    </div>
  )
}

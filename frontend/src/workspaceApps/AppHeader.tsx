/**
 * An installed app's header on canopy (`WorkspaceAppPage`): one compact row of the app's name, its
 * page menu and its few actions, so the app's own screen starts right under it.
 *
 * - Wide: the pages are tabs. The manifest's `menu` (`appNav.ts::buildMenu`) puts its primary pages
 *   first and each named group in a menu; whatever does not fit the row folds into "More", measured
 *   (`fitCount`), so the row never wraps. The page you are on always stays a tab (`splitTabs`).
 * - Phone: one menu named after the page you are on, listing every page under its group. A
 *   scrolling strip of eleven tabs hides most of them with no sign they are there; a menu shows them
 *   all in one tap and keeps the row to a single line.
 * - What the screen may do in your accounts is an info button, not a line of its own; Customize and
 *   the public pages fold into a "…" menu on a phone; Canopy AI is an icon there.
 * - On a page that lets canopy's chrome collapse (`appChrome.ts`), the header sticks to the top and
 *   carries the toggle that folds canopy's top bar away.
 */
import { useLayoutEffect, useMemo, useRef, useState, type CSSProperties } from 'react'
import { Link } from 'react-router-dom'
import { clsx } from 'clsx'
import { ChevronDown, ChevronsDown, ChevronsUp, Ellipsis, Star } from 'lucide-react'
import {
  Button,
  buttonVariants,
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from 'canopy-ui/ui'
import type { DeclaredConnection } from '@/dynamicViews/connectionCalls'
import { DeclaredConnectionsInfo } from '@/dynamicViews/DeclaredConnections'
import { CanopyAIButton } from '@/widget/CanopyAIButton'
import { MORE, buildMenu, fitCount, groupOf, splitTabs, type AppMenu, type MenuDecl, type NavPage } from './appNav'

export interface HeaderPage extends NavPage {
  audience: string
}

interface Props {
  appName: string
  appsHref: string
  /** The pages on the menu, in manifest order (the viewer's, `nav` ones only). */
  pages: readonly HeaderPage[]
  menu?: MenuDecl | null
  active?: string
  hrefFor: (slug: string) => string
  /** The app's public pages, opened in a new tab. */
  publicPages?: { href: string; live: boolean } | null
  customize?: { href: string; label: string } | null
  /** Practice mode: open this app on made-up data of the viewer's own. */
  practice?: { onStart: () => void; busy?: boolean } | null
  connections?: readonly DeclaredConnection[]
  /** Set on a page whose chrome may collapse: the toggle's state and its action. */
  collapse?: { folded: boolean; onToggle: () => void } | null
  /** "Add to my menu": whether the app is in the viewer's own account menu, and the switch. */
  pin?: { pinned: boolean; onToggle: () => void; busy?: boolean } | null
  /** Sticky position (a collapsible page's header stays as the thin bar). */
  style?: CSSProperties
  className?: string
}

const TAB = 'shrink-0 whitespace-nowrap rounded-md px-2.5 py-1 text-sm'
const tabClass = (active: boolean) =>
  clsx(TAB, active ? 'bg-muted font-medium text-foreground' : 'text-muted-foreground hover:bg-muted hover:text-foreground')
const ICON = 'flex h-8 w-8 shrink-0 items-center justify-center rounded-md text-muted-foreground hover:bg-muted hover:text-foreground'
const GAP = 4 // px, `gap-1`

const label = (p: HeaderPage) => `${p.title}${p.audience === 'public' ? ' (public)' : ''}`

function PageItem({ page, href, active }: { page: HeaderPage; href: string; active: boolean }) {
  return (
    <DropdownMenuItem
      className={clsx('cursor-pointer', active && 'font-medium text-foreground')}
      render={<Link to={href} aria-current={active ? 'page' : undefined} />}
    >
      {label(page)}
    </DropdownMenuItem>
  )
}

/** A menu of pages (a group, or "More") among the tabs. */
function PagesMenu({ name, pages, active, hrefFor, current }: {
  name: string; pages: readonly HeaderPage[]; active?: string; hrefFor: (slug: string) => string; current: boolean
}) {
  return (
    <DropdownMenu>
      <DropdownMenuTrigger className={clsx(tabClass(current), 'flex items-center gap-1')}>
        {name}
        <ChevronDown className="h-3.5 w-3.5 opacity-60" aria-hidden="true" />
      </DropdownMenuTrigger>
      <DropdownMenuContent align="start" className="min-w-44">
        {pages.map((p) => <PageItem key={p.slug} page={p} href={hrefFor(p.slug)} active={p.slug === active} />)}
      </DropdownMenuContent>
    </DropdownMenu>
  )
}

/** The wide header's tabs: as many as fit, the rest under "More". */
export function PageTabs({ menu, active, hrefFor, className }: {
  menu: AppMenu<HeaderPage>; active?: string; hrefFor: (slug: string) => string; className?: string
}) {
  const box = useRef<HTMLDivElement>(null)
  const ruler = useRef<HTMLDivElement>(null)
  const [count, setCount] = useState(menu.primary.length)
  const shape = JSON.stringify([menu.primary.map((p) => p.slug), menu.groups.map((g) => g.label), menu.more.length])

  useLayoutEffect(() => {
    const el = box.current
    const r = ruler.current
    if (!el || !r) return
    const measure = () => {
      const available = el.clientWidth
      if (!available) return setCount(menu.primary.length) // not laid out (hidden, or a test's DOM)
      const kids = Array.from(r.children) as HTMLElement[]
      const tabs = kids.slice(0, menu.primary.length).map((k) => k.offsetWidth)
      const moreWidth = kids[menu.primary.length]?.offsetWidth ?? 72
      const groupsWidth = kids.slice(menu.primary.length + 1).reduce((s, k) => s + k.offsetWidth + GAP, 0)
      // "More" is there anyway when the menu leaves pages out; otherwise only once a tab folds.
      setCount(menu.more.length
        ? fitCount(tabs, available - groupsWidth - moreWidth - GAP, 0, GAP)
        : fitCount(tabs, available - groupsWidth, moreWidth + GAP, GAP))
    }
    measure()
    if (typeof ResizeObserver === 'undefined') return
    const observer = new ResizeObserver(measure)
    observer.observe(el)
    return () => observer.disconnect()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [shape])

  const { shown, folded } = splitTabs(menu.primary, count, active)
  const more = [...folded, ...menu.more]
  const inGroup = groupOf(menu, active)
  return (
    <div ref={box} className={clsx('relative min-w-0', className)}>
      {/* The ruler: every item at its natural width, never seen, so the row can be fitted. */}
      <div ref={ruler} aria-hidden="true" className="pointer-events-none invisible absolute left-0 top-0 flex gap-1" data-testid="app-tabs-ruler">
        {menu.primary.map((p) => <span key={p.slug} className={clsx(TAB, 'font-medium')}>{label(p)}</span>)}
        <span className={clsx(TAB, 'flex items-center gap-1')}>{MORE}<ChevronDown className="h-3.5 w-3.5" /></span>
        {menu.groups.map((g) => <span key={g.label} className={clsx(TAB, 'flex items-center gap-1')}>{g.label}<ChevronDown className="h-3.5 w-3.5" /></span>)}
      </div>
      <nav aria-label="App pages" className="flex items-center gap-1 overflow-hidden">
        {shown.map((p) => (
          <Link key={p.slug} to={hrefFor(p.slug)} className={tabClass(p.slug === active)} aria-current={p.slug === active ? 'page' : undefined}>
            {label(p)}
          </Link>
        ))}
        {menu.groups.map((g) => (
          <PagesMenu key={g.label} name={g.label} pages={g.pages} active={active} hrefFor={hrefFor} current={inGroup === g.label} />
        ))}
        {more.length > 0 && (
          <PagesMenu name={MORE} pages={more} active={active} hrefFor={hrefFor} current={more.some((p) => p.slug === active)} />
        )}
      </nav>
    </div>
  )
}

/** The phone's page menu: named after the page you are on, every page in it, under its group. */
export function PageMenu({ menu, active, hrefFor, className }: {
  menu: AppMenu<HeaderPage>; active?: string; hrefFor: (slug: string) => string; className?: string
}) {
  const all = [...menu.primary, ...menu.groups.flatMap((g) => g.pages), ...menu.more]
  const current = all.find((p) => p.slug === active)
  const sections: { label: string | null; pages: HeaderPage[] }[] = [
    { label: null, pages: menu.primary },
    ...menu.groups.map((g) => ({ label: g.label, pages: g.pages })),
    // Leftovers are "More" only beside something else; alone they are simply the pages.
    { label: menu.primary.length || menu.groups.length ? MORE : null, pages: menu.more },
  ].filter((s) => s.pages.length)
  return (
    <DropdownMenu>
      <DropdownMenuTrigger
        aria-label={`Page: ${current ? label(current) : 'choose'}`}
        data-testid="app-page-menu"
        className={clsx('flex min-h-9 max-w-full items-center gap-1 rounded-md px-2 text-sm font-medium text-foreground hover:bg-muted', className)}
      >
        <span className="truncate">{current ? label(current) : 'Pages'}</span>
        <ChevronDown className="h-4 w-4 shrink-0 opacity-60" aria-hidden="true" />
      </DropdownMenuTrigger>
      <DropdownMenuContent align="start" className="max-h-[70dvh] min-w-52 overflow-y-auto">
        {sections.map((s, i) => (
          <div key={s.label ?? `_${i}`}>
            {i > 0 && <DropdownMenuSeparator />}
            {s.label && <DropdownMenuLabel className="text-xs font-medium text-muted-foreground">{s.label}</DropdownMenuLabel>}
            {s.pages.map((p) => <PageItem key={p.slug} page={p} href={hrefFor(p.slug)} active={p.slug === active} />)}
          </div>
        ))}
      </DropdownMenuContent>
    </DropdownMenu>
  )
}

export function AppHeader({
  appName, appsHref, pages, menu: decl, active, hrefFor, publicPages, customize, practice, connections, collapse, pin, style, className,
}: Props) {
  const menu = useMemo(() => buildMenu(pages, decl), [pages, decl])
  const many = pages.length > 1
  const publicLabel = publicPages ? `Public pages${publicPages.live ? '' : ' (not live)'}` : ''
  return (
    <header
      data-testid="app-header"
      style={style}
      className={clsx('border-b border-border bg-background', className)}
    >
      <div className="flex h-11 items-center gap-2 px-3 sm:px-4">
        <div className="flex min-w-0 shrink items-baseline gap-1.5">
          <Link to={appsHref} className="hidden shrink-0 text-xs text-muted-foreground hover:underline sm:inline">Apps</Link>
          <span aria-hidden="true" className="hidden text-xs text-muted-foreground sm:inline">/</span>
          <h1 className="max-w-[8rem] truncate text-base font-semibold text-foreground sm:max-w-[16rem]">{appName}</h1>
        </div>
        {many && (
          <>
            <div className="min-w-0 flex-1 sm:hidden">
              <PageMenu menu={menu} active={active} hrefFor={hrefFor} />
            </div>
            <PageTabs menu={menu} active={active} hrefFor={hrefFor} className="hidden flex-1 sm:block" />
          </>
        )}
        {!many && <div className="flex-1" />}
        <div className="flex shrink-0 items-center gap-1">
          <DeclaredConnectionsInfo connections={connections} />
          {publicPages && (
            <a className="hidden whitespace-nowrap rounded-md px-2 py-1 text-sm text-muted-foreground hover:bg-muted sm:inline" target="_blank" rel="noreferrer" href={publicPages.href}>
              {publicLabel} ↗
            </a>
          )}
          {practice && (
            <Button size="sm" variant="ghost" className="hidden text-muted-foreground sm:inline-flex" onClick={practice.onStart}
                    disabled={practice.busy} title="Try this app on made-up data: nothing you do reaches the real one" data-testid="app-practice">
              Practice
            </Button>
          )}
          {customize && (
            <Link to={customize.href} className={buttonVariants({ variant: 'outline' })}>
              {customize.label}
            </Link>
          )}
          {(publicPages || customize || practice) && (
            <DropdownMenu>
              <DropdownMenuTrigger aria-label="More for this app" className={clsx(ICON, 'sm:hidden')} data-testid="app-actions">
                <Ellipsis className="h-4 w-4" aria-hidden="true" />
              </DropdownMenuTrigger>
              <DropdownMenuContent align="end" className="min-w-44">
                {customize && (
                  <DropdownMenuItem className="cursor-pointer" render={<Link to={customize.href} />}>{customize.label}</DropdownMenuItem>
                )}
                {practice && (
                  <DropdownMenuItem className="cursor-pointer" onClick={practice.onStart} disabled={practice.busy}>Practice on made-up data</DropdownMenuItem>
                )}
                {publicPages && (
                  <DropdownMenuItem className="cursor-pointer" render={<a href={publicPages.href} target="_blank" rel="noreferrer" />}>
                    {publicLabel} ↗
                  </DropdownMenuItem>
                )}
              </DropdownMenuContent>
            </DropdownMenu>
          )}
          {pin && (
            <Button
              
              onClick={pin.onToggle}
              disabled={pin.busy}
              aria-pressed={pin.pinned}
              aria-label={pin.pinned ? 'Remove from my menu' : 'Add to my menu'}
              title={pin.pinned ? 'In your account menu: tap to remove' : 'Add to my menu: one tap from your account menu'}
              data-testid="app-menu-pin"
              variant="ghost" size="icon" className="text-muted-foreground"
            >
              <Star className={clsx('h-4 w-4', pin.pinned && 'fill-current text-primary')} aria-hidden="true" />
            </Button>
          )}
          <span className="sm:hidden" data-testid="app-canopy-ai">
            <CanopyAIButton compact />
          </span>
          {collapse && (
            <Button
              
              onClick={collapse.onToggle}
              aria-pressed={collapse.folded}
              aria-label={collapse.folded ? "Show canopy's top bar" : "Hide canopy's top bar"}
              title={collapse.folded ? "Show canopy's top bar" : "Hide canopy's top bar"}
              data-testid="app-chrome-toggle"
              variant="ghost" size="icon" className="text-muted-foreground"
            >
              {collapse.folded ? <ChevronsDown className="h-4 w-4" aria-hidden="true" /> : <ChevronsUp className="h-4 w-4" aria-hidden="true" />}
            </Button>
          )}
        </div>
      </div>
    </header>
  )
}

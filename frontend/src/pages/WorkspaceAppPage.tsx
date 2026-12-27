import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, type CSSProperties } from 'react'
import { Loading } from 'canopy-ui/ui'
import { Link, useLocation, useNavigate, useParams, useSearchParams } from 'react-router-dom'
import { endPractice, getInstalledApp, startPractice, type InstalledApp, type TestCopy } from '@/api/workspaceApps'
import { inMenu, putInMenu, takeOutOfMenu, workspaceAppEntryId } from '@/api/accountMenu'
import { refreshAccountMenu, setAccountMenu, useAccountMenu } from '@/components/AppLayout/accountMenuStore'
import { useAuth } from '@/auth/AuthProvider'
import type { DeclaredConnection } from '@/dynamicViews/connectionCalls'
import { useScopedPath } from '@/lib/scopedLinks'
import { withHashParams, withParams } from '@/dynamicViews/frameOut'
import { AppFrame } from '@/workspaceApps/AppFrame'
import { AppHeader } from '@/workspaceApps/AppHeader'
import { readFolded, setAppChrome, useScrollAway, writeFolded } from '@/workspaceApps/appChrome'
import { useOpenPage } from '@/workspaceApps/openPage'
import { forgetPageVault, usePageVault } from '@/workspaceApps/pageVault'
import { TestCopyBanner } from '@/workspaceApps/TestCopyBanner'
import { SetupList } from '@/workspaceApps/SetupList'
import { useAppEncryption } from '@/workspaceApps/useAppEncryption'
import { useWorkspaceList } from '@/workspace/WorkspaceProvider'
import { useInlineLauncher } from '@/widget/assistant'

/**
 * One installed app, for a member: its member pages (the ones the viewer's app roles reach) in a
 * compact header (`AppHeader`), the current page drawn in the sandbox below it across the whole
 * width `AppLayout` gives an app page. A page's parameters are the query string, so every screen is
 * a copyable link.
 *
 * `?draft=<id>` opens a draft's TEST COPY instead (maintainers): the draft's
 * version of the app over sample records, where nothing is sent and nothing
 * touches live data — and its public pages are drawn here too, as a visitor
 * would see them, so the whole change is tried before it is published.
 *
 * `?practice=<id>` opens the viewer's own PRACTICE: the live version on made-up records, for anyone who may open the
 * app. In both, an encrypted collection's records stay in this page (`pageVault.ts`), under test keys, so its locking
 * screens can be tried with no role in the live app.
 *
 * `canopy.page.setParams` rewrites the query string in place (`history.replaceState`, keeping the
 * router's own state), so the router, and so the frame, never see it change: no reload, no new frame,
 * and the address bar and a copied link carry the page's state.
 *
 * A live member page with `layout: "full"` is drawn full-bleed: the frame alone, fixed to the whole
 * viewport above canopy's shell (its dialogs and the Canopy AI bubble stay above it), scrolling itself,
 * so `position: fixed` inside it is the viewport's. A draft's test copy keeps the header and banner.
 *
 * A live member page with `chrome: "collapsible"` lets canopy's top bar fold away as the person
 * scrolls down (back on scroll up), and its header carries a toggle that folds it away for good,
 * remembered per app (`appChrome.ts`); the app header then sticks to the top as a thin bar.
 *
 * A live member page of an app with encrypted collections (`needs_key`) opens once the viewer unlocks the
 * app's key here (`useAppEncryption`), whose bar stays above the page, so it is never drawn full-bleed. Its pages'
 * parameters go after the `#` instead: a browser does not send that part, nor does the agent panel.
 *
 * On a phone the floating Canopy AI bubble would sit on the app's own rows, so the
 * header offers the panel from a small button instead
 * (`useInlineLauncher` hides the bubble below `sm` while it is mounted).
 */
export default function WorkspaceAppPage() {
  const { workspace = '', appKey = '', page: pageSlug = '' } = useParams()
  const [search] = useSearchParams()
  const { hash } = useLocation()
  const navigate = useNavigate()
  const scoped = useScopedPath()
  const { user } = useAuth()
  const workspaceName = useWorkspaceList().find((w) => w.slug === workspace)?.display_name ?? workspace
  const draft = Number(search.get('draft')) || null
  const practice = (!draft && Number(search.get('practice'))) || null
  const copy = useMemo<TestCopy | null>(() => (draft ? { draft } : practice ? { practice } : null), [draft, practice])
  const copyParams = copy ? new URLSearchParams(Object.entries(copy).map(([k, v]) => [k, String(v)])).toString() : ''
  // Kept with the copy it was loaded for: one copy's records must never be taken for the next one's.
  const [loaded, setLoaded] = useState<{ copy: TestCopy | null; app: InstalledApp } | null>(null)
  const app = loaded && loaded.copy === copy ? loaded.app : null
  const setApp = (next: InstalledApp) => setLoaded({ copy, app: next })
  const [error, setError] = useState<string | null>(null)
  const [loads, setLoads] = useState(0)
  useInlineLauncher()

  // The page the address names, for the first load; a page opened later is fetched by `useOpenPage`.
  const openedAt = useRef(pageSlug)
  openedAt.current = pageSlug

  useEffect(() => {
    let cancelled = false
    setLoaded(null)
    setError(null)
    getInstalledApp(workspace, appKey, copy, openedAt.current).then(
      (a) => !cancelled && setLoaded({ copy, app: a }),
      (e: unknown) => !cancelled && setError(e instanceof Error ? e.message : String(e)),
    )
    return () => {
      cancelled = true
    }
  }, [workspace, appKey, copy, loads])

  const memberPages = app?.pages.filter((p) => p.audience === 'member') ?? []
  const publicPages = app?.pages.filter((p) => p.audience === 'public') ?? []
  // In a test copy, public pages are tabs too (previewed as a visitor).
  const tabs = draft ? [...memberPages, ...publicPages] : memberPages
  const page = tabs.find((p) => p.slug === pageSlug) ?? tabs.find((p) => p.nav) ?? tabs[0]
  const opening = useOpenPage(workspace, app, page, copy, setApp)
  const fullBleed = !!app && !!page && page.layout === 'full' && page.audience === 'member' && !copy && app.enabled
    && !app.needs_key

  // Canopy's chrome around the page: collapsible only where the live page asks for it.
  const collapsible = !!app && !!page && page.chrome === 'collapsible' && page.audience === 'member'
    && !copy && app.enabled && !fullBleed
  const [folded, setFolded] = useState(false)
  useEffect(() => { setFolded(collapsible && readFolded(workspace, appKey)) }, [collapsible, workspace, appKey])
  const away = useScrollAway(collapsible && !folded)
  useEffect(() => { setAppChrome(collapsible ? { collapsible: true, folded, away } : null) }, [collapsible, folded, away])
  useEffect(() => () => setAppChrome(null), [])
  const toggleFolded = useCallback(() => {
    writeFolded(workspace, appKey, !folded)
    setFolded(!folded)
  }, [workspace, appKey, folded])

  // "Add to my menu": the star on the header puts this app in the viewer's account menu, the same menu
  // every app adds to (Voice assistant and the rest).
  const menu = useAccountMenu()
  useEffect(() => { if (menu === null) void refreshAccountMenu() }, [menu])
  const pinned = inMenu(menu, workspaceAppEntryId(workspace, appKey))
  const [pinBusy, setPinBusy] = useState(false)
  const togglePin = useCallback(() => {
    setPinBusy(true)
    ;(pinned ? takeOutOfMenu : putInMenu)(workspaceAppEntryId(workspace, appKey))
      .then(setAccountMenu, () => undefined)
      .finally(() => setPinBusy(false))
  }, [pinned, workspace, appKey])

  // How far down the frame starts, so a bundle page (laid out to its window) is at least the rest of
  // the screen tall (`DynamicViewFrame`'s `--canopy-app-chrome`), not a guess at the chrome above it.
  const frameBox = useRef<HTMLDivElement>(null)
  const [chromeHeight, setChromeHeight] = useState<number | null>(null)
  useLayoutEffect(() => {
    const el = frameBox.current
    if (!el) return
    const measure = () => setChromeHeight(Math.max(0, Math.round(el.getBoundingClientRect().top + window.scrollY)))
    measure()
    window.addEventListener('resize', measure)
    return () => window.removeEventListener('resize', measure)
  }, [app, page?.slug, folded])

  // A test copy's encrypted records and keys are this page's own.
  const copyId = copy ? `${workspace}/${appKey}?${copyParams}` : null
  const pageVault = usePageVault(copyId, app)
  const vault = page?.audience === 'member' ? pageVault.vault : null
  const encryption = useAppEncryption(workspace, app, !draft || !!vault ? page?.audience === 'member' : false, () => setLoads((n) => n + 1), vault)

  const [practising, setPractising] = useState(false)
  const practise = (what: () => Promise<string>) => {
    setPractising(true)
    what().then((to) => navigate(to), (e: unknown) => setError(e instanceof Error ? e.message : String(e))).finally(() => setPractising(false))
  }
  const live = scoped(`/apps/${appKey}`)
  const start = (empty: boolean) => practise(async () => {
    if (copyId) forgetPageVault(copyId)
    return scoped(`/apps/${appKey}${page?.audience === 'member' ? `/${page.slug}` : ''}?practice=${await startPractice(workspace, appKey, empty)}`)
  })
  const leave = () => practise(async () => {
    if (copyId) forgetPageVault(copyId)
    await endPractice(workspace, appKey, practice!)
    return live
  })

  if (error) {
    return (
      <div className="space-y-2 p-6 text-sm">
        <p className="m-0 text-destructive">Couldn’t load the app: {error}</p>
        {practice && <Link className="underline" to={live} onClick={() => setError(null)}>Open the live app</Link>}
      </div>
    )
  }
  if (!app) return <Loading rows={5} className="p-6" />

  const unsent = app.needs_key || (!!practice && Object.keys(app.page_records ?? {}).length > 0)
  const params = Object.fromEntries([...search.entries(), ...(unsent ? new URLSearchParams(hash.slice(1)).entries() : [])]
    .filter(([k]) => k !== 'draft' && k !== 'practice'))
  const pathTo = (slug: string, p: Record<string, string>) => {
    const own = new URLSearchParams(p).toString()
    const query = [copyParams, unsent ? '' : own].filter(Boolean).join('&')
    return scoped(`/apps/${app.key}/${slug}${query ? `?${query}` : ''}${unsent && own ? `#${own}` : ''}`)
  }
  const go = (slug: string, p: Record<string, string>) => navigate(pathTo(slug, p))
  // A full URL for a page of this app (a bundle page opening one in a new tab).
  const pageHref = (slug: string, p: Record<string, string>) => `${import.meta.env.BASE_URL.replace(/\/$/, '')}${pathTo(slug, p)}`
  // The page's own state in the address bar: in place, with history.state kept so the router stays as it was.
  const setParams = (p: Record<string, string>) =>
    window.history.replaceState(window.history.state, '', (unsent ? withHashParams : withParams)(window.location.href, p))
  const tabHref = (slug: string) => pathTo(slug, {})

  const frameFor = (p: NonNullable<typeof page>, fill = false) => opening.error ? (
    <div className="p-3 text-sm text-destructive">Couldn’t open this page: {opening.error}</div>
  ) : !opening.ready ? <Loading rows={5} className="p-3" /> : (
    <AppFrame
      key={`${copyParams}:${vault?.scenario ?? ''}:${p.slug}?${search.toString()}${unsent ? hash : ''}`}
      workspace={{ slug: workspace, name: workspaceName }}
      app={{ key: app.key, name: app.name, email_on: app.email_on, samples: app.samples, practice: app.practice, vault: p.audience === 'member' ? vault : null }}
      version={app.live_version}
      page={p}
      shared={app.shared}
      roles={p.audience === 'public' ? ['public'] : [...app.my_roles]}
      params={params}
      surface={p.audience === 'public' ? 'preview' : 'member'}
      draft={draft}
      dataModel={app.data_model as Record<string, unknown>}
      settings={app.settings as Record<string, unknown>}
      connections={app.connections as unknown as DeclaredConnection[] | undefined}
      viewer={{ email: user?.email ?? '', name: (user as { display_name?: string } | null)?.display_name ?? '' }}
      appKey={encryption.appKey}
      onGo={go}
      onParams={setParams}
      fill={fill}
      pageHref={pageHref}
      pages={app.pages}
    />
  )
  // shared-dialog-exception: not a dialog — the app's page itself, fixed to the viewport (layout "full").
  if (page && fullBleed) {
    return <div className="fixed inset-0 z-40 bg-background" data-testid="app-full-bleed">{frameFor(page, true)}</div>
  }

  // A collapsible page's header sticks: under canopy's top bar while it shows, at the very top once it
  // has slid or been folded away (AppLayout publishes the bar's height as `--canopy-header-h`).
  const headerStyle: CSSProperties | undefined = collapsible
    ? { top: folded || away ? 0 : 'var(--canopy-header-h, 0px)' }
    : undefined
  const notices = copy || app.may_maintain || !app.enabled
  return (
    <div style={chromeHeight === null ? undefined : ({ '--canopy-app-chrome': `${chromeHeight}px` } as CSSProperties)}>
      <AppHeader
        appName={app.name}
        appsHref={scoped('/apps')}
        pages={tabs.filter((p) => p.nav)}
        menu={copy ? null : app.menu}
        active={page?.slug}
        hrefFor={tabHref}
        publicPages={!copy && publicPages.length > 0
          ? { href: `${import.meta.env.BASE_URL.replace(/\/$/, '')}${scoped(`/app/${app.key}`)}`, live: app.public }
          : null}
        customize={app.may_maintain && !copy
          ? { href: scoped(`/apps/${app.key}/customize`), label: `Customize${app.has_draft ? ' (draft open)' : app.upgrade_available ? ' (update available)' : ''}` }
          : null}
        practice={app.may_practice && !copy ? { onStart: () => start(false), busy: practising } : null}
        connections={page?.audience === 'member' && !copy ? (app.connections as unknown as DeclaredConnection[] | undefined) : undefined}
        collapse={collapsible ? { folded, onToggle: toggleFolded } : null}
        pin={!copy && app.enabled && menu !== null ? { pinned, onToggle: togglePin, busy: pinBusy } : null}
        style={headerStyle}
        className={collapsible ? 'sticky z-20 transition-[top] duration-200' : undefined}
      />
      {notices && (
        <div className="px-3 pt-3 sm:px-4">
          {copy && (
            <TestCopyBanner app={app} hrefs={{ live, customize: scoped(`/apps/${app.key}/customize`) }}
              practice={practice ? { onRestart: start, onLeave: leave, busy: practising } : null}
              locking={vault ? { scenario: vault.scenario, onStart: pageVault.start } : null} />
          )}
          {app.may_maintain && !copy && <SetupList workspace={workspace} appKey={app.key} />}
          {!app.enabled && (
            <div className="mb-3 rounded-md border border-warning/40 bg-warning/10 p-3 text-sm">This app is switched off: only those who manage apps can open it.</div>
          )}
        </div>
      )}
      {/* A bundle page is its own UI and lays itself out edge to edge; a JSX page, drawn by canopy's
          kit with no margin of its own, gets a narrow gutter. Neither is boxed into a max width. */}
      <div ref={frameBox} className={page?.kind === 'bundle' ? '' : 'px-3 py-3 sm:px-4'}>
        {pageVault.making && <Loading rows={3} />}
        {encryption.gate ?? encryption.bar}
        {encryption.gate || pageVault.making ? null : page ? frameFor(page) : (
          <div className="rounded-lg border border-border bg-card p-4 text-sm text-muted-foreground">
            This app has no page for your role here. Ask a workspace admin for one of its roles.
          </div>
        )}
      </div>
    </div>
  )
}

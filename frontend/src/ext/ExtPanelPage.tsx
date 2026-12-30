/**
 * `/ext/panel/` — the Dimagi Canopy browser extension's side panel (the extension frames
 * this page; the server lets only the allowed extension origins do so,
 * apps/embedding/extension.py). It asks which of the person's apps have a page for the
 * tab in front of them (`GET /api/browser/apps`), offers a choice when several do, and
 * draws the chosen one in the same sandboxed frame an app page gets on canopy, with
 * `canopy.browser` relayed through the gate in `extensionBridge.ts`.
 * Design: docs/architecture/browser-extension.md.
 *
 * When nothing matches the tab it shows the list of apps (`AppPicker`, `GET /api/browser/home`),
 * and the bar above an app page gets back to it. Below the apps, "Sign-ins": the person's explicit choice of how
 * apps reach Google and Salesforce, and the extension's Sign in / Sign out (`SigninPathChoice`); Settings only shows it.
 * A page opened from that list (a manifest home
 * page) is drawn with NO browser host: it gets no `canopy.browser`, whatever the tab, so a page
 * opened without a URL match can never reach the tab's adapter. A change of tab that brings a
 * different set of matching pages puts the panel back on the tab's page.
 *
 * A page with `layout: "full"` fills the panel below the bar, with no padding, its frame scrolling
 * itself. The panel has no address bar: `canopy.page.setParams` only updates the page's own `app.params`.
 *
 * Signed out it cannot send the person to Google (a framed sign-in is refused), so it
 * asks the extension to open the sign-in in a tab and checks again when the panel gets
 * focus, the tab changes, or the person presses the button.
 */
import { Button, Loading } from 'canopy-ui/ui'
import { bootstrapCsrf } from '@/api/csrf'
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { getMe, type MeOut } from '@/api/me'
import { getInstalledApp, listBrowserApps, listBrowserHome, type BrowserApp, type BrowserHomeApp, type InstalledApp } from '@/api/workspaceApps'
import { loginHref } from '@/auth/loginHref'
import { CanopyWordmark } from '@/brand/CanopyWordmark'
import type { BrowserHost } from '@/dynamicViews/DynamicViewFrame'
import type { DeclaredConnection } from '@/dynamicViews/connectionCalls'
import { AppFrame } from '@/workspaceApps/AppFrame'
import { useOpenPage } from '@/workspaceApps/openPage'
import { scopedPath } from '@/lib/scopedLinks'
import { ModeStore } from './modeStore'
import { myChoices } from '@/connections/choices'
import { setPanelLink, type SigninStatus } from './extensionClient'
import { titlesOf } from '@/components/settings/ExtensionSignins'
import { SigninPathChoice } from '@/components/settings/SigninPathChoice'
import { myExtension } from '@/connections/credentialSource'
import type { Mode } from '@/dynamicViews/protocol'
import { BrowserGate, ExtensionLink, allowedOrigins, visibleContext, type Context } from './extensionBridge'
import { AppPicker, canopyUrl } from './AppPicker'
import { LayoutGrid } from 'lucide-react'

/** Where the sign-in tab lands: a page that says to come back here. */
export const SIGNED_IN_PATH = '/ext/signed-in/'
const RECHECK_MS = 2_000

type Session = { kind: 'checking' } | { kind: 'out' } | { kind: 'in'; me: MeOut }

function appId(a: Pick<BrowserApp, 'workspace' | 'app_key' | 'page_slug'>): string {
  return `${a.workspace}/${a.app_key}/${a.page_slug}`
}

/** The page the panel draws: which app, which page, in which workspace. */
type Target = Pick<BrowserApp, 'workspace' | 'workspace_name' | 'app_key' | 'page_slug'> & { app_name: string; page_title: string }

/**
 * What the panel shows. `tab`: the page the tab matched (or the list, when nothing did). `picker`: the
 * list, asked for. `home`: a page opened from the list, which never gets the tab.
 */
type View = { kind: 'tab' } | { kind: 'picker'; from: View } | { kind: 'home'; target: Target }

/** The tab's host, for a site (https), else null (a new tab, chrome://, a file). */
export function siteHost(url: string | null): string | null {
  if (!url) return null
  try {
    const u = new URL(url)
    return u.protocol === 'https:' || u.protocol === 'http:' ? u.hostname : null
  } catch {
    return null
  }
}

/** Open a canopy address in a new browser tab: through the extension, else as a plain new window. */
function openInTab(link: ExtensionLink, url: string) {
  try {
    link.open(url)
  } catch {
    window.open(url, '_blank', 'noopener')
  }
}

export function signInUrl(origin: string = window.location.origin): string {
  return new URL(loginHref(SIGNED_IN_PATH), origin).toString()
}

function useExtensionLink() {
  const [context, setContext] = useState<Context | null>(null)
  const listeners = useRef(new Set<(event: string, data: unknown, tabId: number, adapter: string) => void>())
  const origins = useMemo(() => allowedOrigins(), [])
  const framed = typeof window !== 'undefined' && window.parent !== window
  const link = useMemo(() => {
    if (!framed || !origins.length) return null
    const ancestor = (window.location as Location & { ancestorOrigins?: DOMStringList }).ancestorOrigins?.[0] ?? null
    return new ExtensionLink(origins, {
      parent: window.parent,
      ancestor,
      post: (msg, origin) => window.parent.postMessage(msg, origin),
    }, {
      context: (c) => setContext(c),
      event: (e) => listeners.current.forEach((l) => l(e.event, e.data, e.tabId, e.adapter)),
    })
  }, [framed, origins])

  useEffect(() => {
    if (!link) return
    const onMessage = (ev: MessageEvent) => {
      link.receive({ source: ev.source, origin: ev.origin, data: ev.data })
    }
    window.addEventListener('message', onMessage)
    link.ready()
    setPanelLink(link) // the extension's sign-ins go over this link here (`extensionClient.ts`)
    return () => {
      setPanelLink(null)
      window.removeEventListener('message', onMessage)
      link.close()
    }
  }, [link])

  return { link, context, listeners }
}

export function ExtPanelPage() {
  const { link, context, listeners } = useExtensionLink()
  const [session, setSession] = useState<Session>({ kind: 'checking' })
  const lastCheck = useRef(0)

  const check = useCallback(async () => {
    lastCheck.current = Date.now()
    // A sign-in in another tab changed the CSRF token, and this frame can't read the cookie.
    await bootstrapCsrf().catch(() => {})
    const me = await getMe().catch(() => null)
    setSession(me ? { kind: 'in', me } : { kind: 'out' })
  }, [])

  useEffect(() => {
    void check()
  }, [check])

  // Signed out: look again whenever the person comes back to the panel or the tab changes.
  useEffect(() => {
    if (session.kind !== 'out') return
    const again = () => {
      if (Date.now() - lastCheck.current > RECHECK_MS) void check()
    }
    window.addEventListener('focus', again)
    document.addEventListener('visibilitychange', again)
    return () => {
      window.removeEventListener('focus', again)
      document.removeEventListener('visibilitychange', again)
    }
  }, [session.kind, check])
  useEffect(() => {
    if (session.kind === 'out' && Date.now() - lastCheck.current > RECHECK_MS) void check()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [context])

  if (!link) {
    return (
      <Shell>
        <p className="text-sm text-muted-foreground">
          This page runs inside the Dimagi Canopy browser extension&apos;s side panel.
        </p>
      </Shell>
    )
  }
  if (session.kind === 'checking') return <Shell><Loading /></Shell>
  if (session.kind === 'out') {
    return (
      <Shell>
        <p className="mb-4 text-sm text-muted-foreground">Sign in to see your apps for this tab.</p>
        <Button className="w-full"
          onClick={() => link.open(signInUrl())}>
          Sign in to Canopy
        </Button>
        <Button variant="outline" className="mt-2 w-full"
          onClick={() => void check()}>
          I&apos;ve signed in — check again
        </Button>
      </Shell>
    )
  }
  return <SignedInPanel link={link} context={context} listeners={listeners} me={session.me} />
}

function Shell({ children }: { children: React.ReactNode }) {
  return (
    <div className="min-h-screen bg-background p-4 text-foreground">
      <div className="mb-4 text-lg font-semibold"><CanopyWordmark /></div>
      {children}
    </div>
  )
}

export interface SignedInProps {
  link: ExtensionLink
  context: Context | null
  listeners: React.MutableRefObject<Set<(event: string, data: unknown, tabId: number, adapter: string) => void>>
  me: MeOut
}

export function SignedInPanel({ link, context, listeners, me }: SignedInProps) {
  const url = context?.tab?.url ?? null
  const [apps, setApps] = useState<BrowserApp[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [chosen, setChosen] = useState<string | null>(null)
  const [view, setView] = useState<View>({ kind: 'tab' })
  const [home, setHome] = useState<BrowserHomeApp[] | null>(null)
  const [homeError, setHomeError] = useState<string | null>(null)
  // The set of pages the last tab matched: a different set takes the panel back to the tab.
  const matched = useRef<string>('')

  useEffect(() => {
    if (!url) {
      setApps([])
      matched.current = ''
      return
    }
    let cancelled = false
    listBrowserApps(url).then(
      (rows) => {
        if (cancelled) return
        setApps(rows)
        setError(null)
        const key = rows.map(appId).join(',')
        if (key !== matched.current) {
          matched.current = key
          if (rows.length) setView({ kind: 'tab' })
        }
      },
      (e) => {
        if (!cancelled) setError(e instanceof Error ? e.message : String(e))
      },
    )
    return () => {
      cancelled = true
    }
  }, [url])

  const current = apps?.find((a) => appId(a) === chosen) ?? apps?.[0] ?? null
  const showingList = view.kind === 'picker' || (view.kind === 'tab' && apps !== null && !current)

  // The list is read each time it is shown, so a newly installed app appears without a reload.
  useEffect(() => {
    if (!showingList) return
    let cancelled = false
    listBrowserHome().then(
      (rows) => {
        if (!cancelled) {
          setHome(rows)
          setHomeError(null)
        }
      },
      (e) => {
        if (!cancelled) setHomeError(e instanceof Error ? e.message : String(e))
      },
    )
    return () => {
      cancelled = true
    }
  }, [showingList])

  if (error) return <Shell><p className="text-sm text-destructive">{error}</p></Shell>
  if (!context) return <Shell><p className="text-sm text-muted-foreground">Waiting for the extension…</p></Shell>
  if (apps === null && view.kind === 'tab') return <Shell><Loading /></Shell>

  const openHome = (a: BrowserHomeApp, pageSlug: string) => {
    const page = a.pages.find((p) => p.slug === pageSlug)
    setView({ kind: 'home', target: { workspace: a.workspace, workspace_name: a.workspace_name, app_key: a.app_key,
      app_name: a.app_name, page_slug: pageSlug, page_title: page?.title ?? pageSlug } })
  }
  const picker = (from: View | null) => (
    <AppPicker
      apps={home}
      error={homeError}
      noMatch={!from}
      tabHost={siteHost(url)}
      back={from ? { label: backLabel(from, current), onBack: () => setView(from) } : null}
      onOpen={openHome}
      onOpenCanopy={(u) => openInTab(link, u)}
      signins={<SigninPathChoice editable apps={home ?? []} />}
    />
  )

  if (view.kind === 'picker') return picker(view.from)
  if (view.kind === 'home') {
    const t = view.target
    return (
      <div className="flex h-screen flex-col bg-background text-foreground">
        <PanelBar onApps={() => setView({ kind: 'picker', from: view })}>
          <span className="truncate">{t.app_name} · {t.page_title}</span>
        </PanelBar>
        {/* Opened from the list, not by the tab: no declarations, so no canopy.browser at all. */}
        <PanelApp key={`home:${appId(t)}`} target={t} decls={[]} link={link} context={context} listeners={listeners} me={me}
          onSignIns={() => setView({ kind: 'picker', from: view })} />
      </div>
    )
  }
  if (!current) return picker(null)
  return (
    <div className="flex h-screen flex-col bg-background text-foreground">
      <PanelBar onApps={() => setView({ kind: 'picker', from: { kind: 'tab' } })}>
        {apps && apps.length > 1 ? (
          <>
            <label className="sr-only" htmlFor="ext-app-picker">App</label>
            <select id="ext-app-picker" className="w-full min-w-0"
              value={appId(current)} onChange={(e) => setChosen(e.target.value)}>
              {apps.map((a) => (
                <option key={appId(a)} value={appId(a)}>{a.app_name} · {a.page_title} ({a.workspace_name})</option>
              ))}
            </select>
          </>
        ) : (
          <span className="truncate">{current.app_name} · {current.page_title}</span>
        )}
      </PanelBar>
      <PanelApp key={appId(current)} target={{ ...current }} decls={apps ?? []} link={link} context={context} listeners={listeners} me={me}
        onSignIns={() => setView({ kind: 'picker', from: { kind: 'tab' } })} />
    </div>
  )
}

function backLabel(from: View, current: BrowserApp | null): string {
  if (from.kind === 'home') return from.target.app_name
  return current?.app_name ?? 'the app'
}

/** The thin bar above an app page: the way to the list of apps, and which app this is. */
export function PanelBar({ onApps, children }: { onApps: () => void; children: React.ReactNode }) {
  return (
    <div className="flex shrink-0 items-center gap-2 border-b border-border px-2 py-1 text-xs text-muted-foreground">
      <Button onClick={onApps} title="Your apps" aria-label="Your apps"
        variant="ghost" size="icon-xs" className="shrink-0">
        <LayoutGrid className="h-3.5 w-3.5" aria-hidden="true" />
      </Button>
      <div className="flex min-w-0 flex-1 items-center">{children}</div>
    </div>
  )
}

interface PanelAppProps extends SignedInProps {
  target: Target
  /** To the list's Sign-ins, from the line saying a sign-in this app uses is missing. */
  onSignIns?: () => void
  /** The declarations the server listed for the tab in front; empty for a page opened from the list. */
  decls: BrowserApp[]
}

function PanelApp({ target: entry, decls: apps, link, context, listeners, me, onSignIns }: PanelAppProps) {
  const [app, setApp] = useState<InstalledApp | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [pageSlug, setPageSlug] = useState(entry.page_slug)
  const [params, setParams] = useState<Record<string, string>>({})

  useEffect(() => {
    getInstalledApp(entry.workspace, entry.app_key, null, entry.page_slug).then(setApp, (e) => setError(e instanceof Error ? e.message : String(e)))
    // eslint-disable-next-line react-hooks/exhaustive-deps -- the page it opened on; `useOpenPage` fetches the others
  }, [entry.workspace, entry.app_key])
  const page = app?.pages.find((p) => p.slug === pageSlug && p.audience === 'member')
  const opening = useOpenPage(entry.workspace, app, page, null, setApp)

  // The declaration of the page on screen, as the server listed it for this tab; none → no canopy.browser.
  const decl = apps.find((a) => a.workspace === entry.workspace && a.app_key === entry.app_key && a.page_slug === pageSlug) ?? null
  const contextListeners = useRef(new Set<(visible: unknown) => void>())
  // The person's mode for this app (docs/architecture/local-and-server-modes.md), shared by its pages and
  // chosen in Settings (or by a page's `canopy.mode.set`): read again when the panel comes back into view.
  const modes = useMemo(() => new ModeStore(entry.workspace, entry.app_key), [entry.workspace, entry.app_key])
  const [mode, setMode] = useState<Mode>(() => modes.get())
  useEffect(() => modes.subscribe(setMode), [modes])
  useEffect(() => {
    const again = () => void myChoices.refresh()
    window.addEventListener('focus', again)
    return () => window.removeEventListener('focus', again)
  }, [])
  const host: BrowserHost | undefined = useMemo(() => {
    if (!decl) return undefined
    // The gate reads the tab as the extension last described it (`link.context`), on every call.
    const gate = new BrowserGate(decl, link)
    return {
      info: { adapter: decl.adapter, capabilities: [...decl.capabilities], acts: [...decl.acts], events: [...decl.events] },
      context: () => gate.context(),
      request: (capability, args, clicked) => gate.request(capability, args, clicked),
      open: (url) => gate.open(url),
      mode: modes,
      subscribe(listener) {
        const onEvent = (event: string, data: unknown, tabId: number, adapter: string) => {
          if (gate.admits({ event, data, tabId, adapter })) listener(event, data)
        }
        const onContext = (visible: unknown) => listener('context', visible)
        listeners.current.add(onEvent)
        contextListeners.current.add(onContext)
        return () => {
          listeners.current.delete(onEvent)
          contextListeners.current.delete(onContext)
        }
      },
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [decl?.workspace, decl?.app_key, decl?.page_slug, link, modes])

  // A change of tab reaches the page as the `context` event (what it may see of the new one).
  const seen = useRef<string>('')
  useEffect(() => {
    if (!decl) return
    const visible = visibleContext(decl, context)
    const key = JSON.stringify(visible)
    if (key === seen.current) return
    seen.current = key
    contextListeners.current.forEach((l) => l(visible))
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [context, decl?.page_slug])

  if (error) return <p className="p-4 text-sm text-destructive">{error}</p>
  if (!app) return <Loading className="p-4" />
  if (!page) return <p className="p-4 text-sm text-muted-foreground">This page is not available to you.</p>
  if (opening.error) return <p className="p-4 text-sm text-destructive">{opening.error}</p>
  if (!opening.ready) return <Loading className="p-4" />
  const full = page.layout === 'full'
  return (
    <>
    {decl && <ModeLabel mode={mode} onChange={() => openInTab(link, canopyUrl(SETTINGS_PATH))} />}
    <PanelSignins workspace={entry.workspace} appKey={entry.app_key} appName={app.name} onSignIns={onSignIns} />
    <div className={full ? 'relative min-h-0 flex-1 overflow-hidden' : 'min-h-0 flex-1 overflow-auto p-2'}>
      <AppFrame
        fill={full}
        onParams={() => undefined}
        key={`${page.slug}?${JSON.stringify(params)}`}
        workspace={{ slug: entry.workspace, name: entry.workspace_name }}
        app={{ key: app.key, name: app.name, email_on: app.email_on }}
        version={app.live_version}
        page={page}
        shared={app.shared}
        roles={[...app.my_roles]}
        params={params}
        surface="member"
        dataModel={app.data_model as Record<string, unknown>}
        settings={app.settings as Record<string, unknown>}
        connections={app.connections as unknown as DeclaredConnection[] | undefined}
        viewer={{ email: me.email, name: me.name }}
        onGo={(slug, p) => {
          if (app.pages.some((x) => x.slug === slug && x.audience === 'member')) {
            setPageSlug(slug)
            setParams(p)
          }
        }}
        // A bundle page opening another in a new tab gets the full canopy page, in a browser tab.
        pageHref={(slug, p) => {
          const qs = new URLSearchParams(p).toString()
          return `${window.location.origin}${import.meta.env.BASE_URL.replace(/\/$/, '')}${scopedPath(entry.workspace, `/apps/${app.key}/${slug}${qs ? `?${qs}` : ''}`)}`
        }}
        pages={app.pages}
        browser={host}
      />
    </div>
    </>
  )
}

/**
 * With the extension chosen and a sign-in this app uses missing on this computer: says which, with the way to the
 * panel's Sign-ins (`onSignIns`). Which sign-ins an app uses is its listing's `providers` (canopy-web's
 * `declarations.providers_for`). Nothing when all are signed in, or when canopy-web's path is chosen.
 */
export function PanelSignins({ workspace, appKey, appName, onSignIns }: {
  workspace: string; appKey: string; appName: string; onSignIns?: () => void
}) {
  const [choices, setChoices] = useState(() => myChoices.snapshot())
  const [providers, setProviders] = useState<readonly string[]>([])
  const [status, setStatus] = useState<SigninStatus | null>(null)
  useEffect(() => {
    const off = myChoices.subscribe(setChoices)
    void myChoices.ready().then(setChoices)
    return off
  }, [])
  const chosen = choices.signin_path === 'extension'
  useEffect(() => {
    if (!chosen) return
    let live = true
    listBrowserHome().then(
      (rows) => live && setProviders(rows.find((r) => r.workspace === workspace && r.app_key === appKey)?.providers ?? []),
      () => undefined)
    myExtension.signinStatus().then((s) => live && setStatus(s), () => live && setStatus(null))
    return () => { live = false }
  }, [chosen, workspace, appKey])
  const signins = choices.browser_signins ?? []
  const missing = providers.filter((p) => signins.some((s) => s.provider === p) && status && !status[p]?.signedIn)
  if (!chosen || !status || !missing.length) return null
  return (
    <div className="flex items-center justify-between gap-2 border-b px-2 py-1 text-[12px] text-muted-foreground" data-testid="panel-signins">
      <span className="min-w-0">
        <span className="text-foreground">{appName}</span> needs you signed in to {titlesOf(missing, signins)} here.
      </span>
      {onSignIns && (
        <Button onClick={onSignIns}
          variant="outline" size="xs" className="shrink-0">
          Sign in
        </Button>
      )}
    </div>
  )
}

/** Where the person changes how their apps reach outside systems, Gmail's mode among them. */
export const SETTINGS_PATH = '/settings/connections#apps-on-this-computer'

/**
 * Where this app's Google work runs: in this browser (the tab, through the extension) or through
 * canopy-web. Said, never switched here: the person chooses in Settings (or a page asks, from a click).
 */
export function ModeLabel({ mode, onChange }: { mode: Mode; onChange: () => void }) {
  return (
    <div className="flex items-center justify-end gap-2 border-b px-2 py-1 text-xs text-muted-foreground" data-testid="mode-label">
      <span title={mode === 'local'
        ? 'In this browser: the Gmail tab beside the panel. Nothing goes through canopy-web.'
        : 'Through canopy-web, with your Google account. Works without the tab open.'}>
        Gmail: <span className="text-foreground">{mode === 'local' ? 'Local' : 'Server'}</span>
      </span>
      <button type="button" onClick={onChange} className="underline hover:text-foreground">Change</button>
    </div>
  )
}

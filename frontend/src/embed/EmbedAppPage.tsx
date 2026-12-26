/**
 * One page of a workspace app, drawn inside a host site (`/embed/app`, framed by `canopy.mountApp`).
 *
 * The same page as on canopy (`AppFrame`: the dynamic-view sandbox, kit and protocol, or a bundle page),
 * drawn as the visitor with the app's own rules — but it reaches its own app and nothing else of canopy:
 * its token is exchanged for one scoped to the app (`appToken.ts`), and canopy reads, connections and
 * canopy's panel are off. What it adds is `canopy.host`: a declared host event, sent from a click, is
 * forwarded to the site (`hostLink.emitAppEvent`, to the origin the server listed and the host spoke
 * from). The page's params come from the host (`init`, then `params`). Design:
 * docs/architecture/embedding-app-pages.md.
 *
 * The frame is drawn with the params the HOST gave (or a `canopy.open` to another page). A params write from
 * the page itself (`canopy.page.setParams`) is the page's own state: it is answered and remembered, never fed
 * back into the frame's address, because a new address reloads the frame and canopy stops answering a frame
 * that loads twice ("navigated its frame away"). Each host-given page and params draw a fresh frame (`key`),
 * as `WorkspaceAppPage` does.
 */
import { useEffect, useMemo, useRef, useState, type JSX } from 'react'
import { MemoryRouter } from 'react-router-dom'

import { API_BASE } from '@/api/base'
import { getInstalledApp, type InstalledApp } from '@/api/workspaceApps'
import type { AppHost } from '@/dynamicViews/hostEvents'
import { AppFrame } from '@/workspaceApps/AppFrame'
import { useOpenPage } from '@/workspaceApps/openPage'
import { AppTokenRefused, exchangeAppToken, installAppTokenFetch, type AppToken } from './appToken'
import type { HostLink } from './hostLink'

interface Props {
  link: HostLink
  /** The host site's registered name (the shell's `?app=`). */
  site: string
  workspace: string
  appKey: string
  page: string
}

type Loaded = { app: InstalledApp; viewer: AppToken['viewer']; fill: boolean }

export function EmbedAppPage({ link, site, workspace, appKey, page: firstPage }: Props): JSX.Element {
  const [loaded, setLoaded] = useState<Loaded | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [params, setParams] = useState<Record<string, string>>({})
  const [page, setPage] = useState(firstPage)
  const box = useRef<HTMLDivElement | null>(null)
  const pageNow = useRef(page)
  pageNow.current = page
  /** The params the page last wrote for itself (`canopy.page.setParams`): kept, never redrawn. */
  const pageWritten = useRef<Record<string, string> | null>(null)

  useEffect(() => {
    let cancelled = false
    let undo: (() => void) | null = null
    const ask = { workspace, key: appKey, page: firstPage }
    link.waitForInit()
      .then(async (init) => {
        if (cancelled) return
        setParams(init.params ?? {})
        let current = await exchangeAppToken(API_BASE, init.token, ask)
        let refreshing: Promise<string> | null = null
        const refresh = () => {
          // One mint at a time, however many calls ran out together.
          refreshing ??= link.requestToken()
            .then((site) => exchangeAppToken(API_BASE, site.token, ask))
            .then((next) => { current = next; return next.token })
            .finally(() => { refreshing = null })
          return refreshing
        }
        undo = installAppTokenFetch(globalThis, {
          origin: window.location.origin, base: API_BASE,
          current: async () => current.token, refresh,
        })
        const app = await getInstalledApp(workspace, appKey, null, firstPage)
        if (!cancelled) setLoaded({ app, viewer: current.viewer, fill: init.fill === true })
      })
      .catch((e: unknown) => {
        if (cancelled) return
        setError(e instanceof AppTokenRefused ? e.message
          : `The page could not connect you to canopy (${e instanceof Error ? e.message : 'no token'}).`)
      })
    return () => {
      cancelled = true
      undo?.()
    }
  }, [link, workspace, appKey, firstPage])

  useEffect(() => link.onParams((next) => setParams(next)), [link])

  // Auto height: the host sizes the frame to what is drawn (unless it gave a fixed height).
  useEffect(() => {
    const el = box.current
    if (!el || loaded?.fill) return
    const report = () => link.requestHeight(Math.ceil(el.getBoundingClientRect().height))
    report()
    const observer = new ResizeObserver(report)
    observer.observe(el)
    return () => observer.disconnect()
  }, [link, loaded, error])

  const current = loaded?.app.pages.find((p) => p.slug === page && p.audience === 'member')
  const opening = useOpenPage(workspace, loaded?.app ?? null, current, null,
    (app) => setLoaded((l) => (l ? { ...l, app } : l)))

  const host: AppHost = useMemo(() => ({
    events: (loaded?.app.host_events ?? []).map((e) => String((e as { name?: unknown }).name ?? '')),
    emit(name, payload) {
      if (!link.emitAppEvent({ name, payload, page: pageNow.current, appKey, workspace })) {
        throw new Error('The site framing this page has not connected yet; try again in a moment.')
      }
    },
  }), [loaded, link, appKey, workspace])

  const embed = useMemo(() => ({ site, workspace, host }), [site, workspace, host])

  if (error) return <div ref={box} className="p-4 text-sm text-muted-foreground">{error}</div>
  if (!loaded) return <div ref={box} className="p-4 text-sm text-muted-foreground">Loading&hellip;</div>
  const { app, viewer, fill } = loaded
  if (!current) {
    return <div ref={box} className="p-4 text-sm text-muted-foreground">You can&rsquo;t open this page of {app.name}.</div>
  }
  if (opening.error) return <div ref={box} className="p-4 text-sm text-muted-foreground">{opening.error}</div>
  if (!opening.ready) return <div ref={box} className="p-4 text-sm text-muted-foreground">Loading&hellip;</div>
  return (
    <MemoryRouter>
      <div ref={box} className={fill || current.layout === 'full' ? 'h-screen' : undefined}>
        <AppFrame
          key={`${page}?${new URLSearchParams(params).toString()}`}
          workspace={{ slug: workspace, name: workspace }}
          app={{ key: app.key, name: app.name, email_on: app.email_on }}
          version={app.live_version}
          page={current}
          shared={app.shared}
          roles={[...app.my_roles]}
          params={params}
          surface="member"
          dataModel={app.data_model}
          settings={app.settings}
          viewer={viewer}
          onGo={(next, nextParams) => { setPage(next); setParams(nextParams) }}
          onParams={(next) => { pageWritten.current = next }}
          fill={fill || current.layout === 'full'}
          pages={app.pages}
          embed={embed}
        />
      </div>
    </MemoryRouter>
  )
}

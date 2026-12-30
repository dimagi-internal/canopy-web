/**
 * Draws one page of a workspace app (apps/workspace_apps) — the dynamic-view
 * sandbox, with the app's calls wired in. The SAME frame, runtime, kit and
 * protocol as a dynamic view (`DynamicViewFrame`); what an app adds is the
 * `app` prop (query/act/history/upload/go, the app's fields and settings, the
 * workspace's slot fills), each call answered here through the app's routes —
 * as the viewer, as an anonymous visitor, or as a visitor previewed on a draft's
 * test copy — where the server applies the app's rules. A bundle page
 * (`kind: "bundle"`) is the same frame loading one of the app's own HTML files
 * instead of compiling code; its page params ride in the file's query string too,
 * for code that reads `location.search`. Design: docs/architecture/workspace-apps.md.
 */
import { useEffect, useMemo, useRef, useState } from 'react'
import { callApp, type AppPage, type CollectionSource, type TestCopy } from '@/api/workspaceApps'
import { getDynamicViewGuide, type DynamicViewSource } from '@/api/dynamicViews'
import { DynamicViewFrame, readSources, type BrowserHost } from '@/dynamicViews/DynamicViewFrame'
import type { DeclaredConnection } from '@/dynamicViews/connectionCalls'
import type { AppHost } from '@/dynamicViews/hostEvents'
import type { AppContext, AppOp, ViewScope } from '@/dynamicViews/protocol'
import { trackAppView } from '@/lib/uiAnalytics'
import type { EmailOutcome } from '@/api/appEmail'
import { EmailNotice, outcomesOf, useEmailAsk } from './appEmail'
import { sampleConnections, sampleTasks, type AppSamples, type SampleTasks } from './sampleAnswers'
import type { PageVault } from './pageVault'
import { openingOf } from './pageReport'
import { sealedCalls, type AppKey } from './sealedCalls'

export type Surface = 'member' | 'preview' | 'public' | 'link'

interface Props {
  workspace: { slug: string; name: string }
  /** On a test copy also: `practice`, the practice this page runs on instead of the live app; `samples`, the made-up
   *  answers its manifest declares, for what the live app would ask of the world; `vault`, the copy's encrypted
   *  collections, kept in this page (`pageVault.ts`). */
  app: { key: string; name: string; email_on?: boolean; samples?: unknown; practice?: { id: number } | null; vault?: PageVault | null }
  /** The live version being drawn, for the app's page totals. */
  version?: number
  page: AppPage
  /** The app's shared code, which every JSX page of it may use by name. */
  shared?: string
  roles: string[]
  params: Record<string, string>
  surface: Surface
  /** The draft whose test copy this page runs on, if any. */
  draft?: number | null
  /** On the link surface: the private link's token, and the record it opens (the page's `data.record`). */
  link?: { token: string; record: Record<string, unknown> }
  dataModel: Record<string, unknown>
  settings: Record<string, unknown>
  /** The app's declared connections (member surface); the server stays the authority. */
  connections?: readonly DeclaredConnection[]
  viewer: { email: string; name: string }
  /** The opened key of the app's encrypted collections (`useAppEncryption`). Without it a live page's calls on
   *  them are refused here; the frame itself never receives it. */
  appKey?: AppKey | null
  onGo: (page: string, params: Record<string, string>) => void
  /** `canopy.page.setParams`: write the page's params into the host's own URL, with no reload and no new frame. */
  onParams?: (params: Record<string, string>) => void
  /** A full-bleed page (`layout: "full"`): the frame fills the box its host gives it. */
  fill?: boolean
  /** The canopy URL of a page of the app, so a bundle page can open one in a new tab. */
  pageHref?: (page: string, params: Record<string, string>) => string
  /** The app's pages, so a bundle page can open another by its entry file. */
  pages?: readonly AppPage[]
  /** Drawn in the browser extension's panel (member surface only): what `canopy.browser` reaches. */
  browser?: BrowserHost
  /** Drawn on a host site (`/embed/app`, member surface only): the site's registered name and the app's
   *  workspace, and what `canopy.host` reaches. The page reaches its own app and nothing else of canopy
   *  there (no canopy reads, connections or panel): its token reaches only the app's routes. */
  embed?: { site: string; workspace: string; host: AppHost }
}

function isCollection(s: Record<string, unknown>): s is CollectionSource {
  return typeof s.collection === 'string'
}

export function AppFrame({ workspace, app, version, page, shared, roles, params, surface, draft, link, dataModel, settings, connections, viewer, appKey, onGo, onParams, fill, pageHref, pages, browser, embed }: Props) {
  const [error, setError] = useState<string | null>(null)
  // canopy's own words about the emails this app writes: the frame can neither draw nor hide them.
  const [written, setWritten] = useState<EmailOutcome[]>([])
  const { ask, confirmed } = useEmailAsk(app.name)
  const samples = app.samples as AppSamples | null | undefined
  // Read through a ref, so a new function from the host each render keeps the frame's `app` the same.
  const paramsTo = useRef(onParams)
  paramsTo.current = onParams
  const opened = useRef<AppKey | null>(null)
  opened.current = appKey ?? null
  const practice = app.practice?.id ?? null
  const vault = app.vault ?? null
  const copy: TestCopy | null = draft ? { draft } : practice ? { practice } : null
  const encrypted = Object.values(dataModel).some((c) => (c as { encrypted?: boolean } | null)?.encrypted === true)
  const paramsKey = JSON.stringify(params)
  const rolesKey = roles.join(',')
  const modelKey = JSON.stringify([dataModel, settings, page.fills])

  const context: AppContext = useMemo(
    () => ({
      key: app.key, name: app.name, page: page.slug, params, roles, public: surface !== 'member',
      dataModel, settings, fills: (page.fills ?? {}) as AppContext['fills'], draft: !!draft, practice: !!practice,
      emailOn: surface === 'member' && !draft && !practice ? app.email_on : undefined,
    }),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [app.key, app.name, page.slug, paramsKey, rolesKey, surface, modelKey, draft, practice, app.email_on],
  )

  // UI analytics (lib/uiAnalytics.ts): the frame is sandboxed with an opaque origin, so nothing
  // inside it is tracked — the page it shows is reported from here. Names and keys only, never
  // the page's params or data.
  const shownApp = useRef<string | null>(null)
  const shownSurface = embed ? 'embed' : browser ? 'extension' : surface
  useEffect(() => {
    shownApp.current = trackAppView(shownApp.current, {
      workspace: workspace.slug, app: app.key, page: page.slug, surface: shownSurface,
    })
  }, [workspace.slug, app.key, page.slug, shownSurface])

  // The app's own totals: openings and errors, with nobody's name (`pageReport.ts`). Live use only.
  const fault = useRef<((error: unknown, line: unknown) => void) | null>(null)
  const counted = !copy && (surface === 'member' || surface === 'public')
  useEffect(() => {
    fault.current = counted
      ? openingOf({ workspace: workspace.slug, app: app.key, page: page.slug, version, isPublic: surface === 'public', encrypted })
      : null
  }, [workspace.slug, app.key, page.slug, version, surface, encrypted, counted])

  const hosted = useMemo(() => {
    const raw = async (op: AppOp) => {
      // On a host site the page's token reaches the app's own routes only (delegation.reaches_app).
      if (embed && op.op === 'ai') throw new Error('canopy\'s AI is not available on a page shown inside another site')
      if (embed && op.op === 'link') throw new Error('a private link is made on canopy, not on a page shown inside another site')
      if (vault?.takes(op)) return vault.run(op)
      if (copy && surface === 'member' && (op.op === 'tasks_query' || op.op === 'tasks_act')) {
        return sampleTasks(`${workspace.slug}/${app.key}/${JSON.stringify(copy)}`, samples)
          .run(op, dataModel._tasks as Parameters<SampleTasks['run']>[1], roles, viewer.name || viewer.email)
      }
      if (surface !== 'member' || copy || (op.op !== 'act' && op.op !== 'bulk')) {
        return callApp(workspace.slug, app.key, op, surface, copy, link?.token)
      }
      const out = await confirmed((yes) => callApp(workspace.slug, app.key, op, surface, copy, undefined, yes))
      const emails = outcomesOf(out)
      if (emails.length) setWritten(emails)
      return out
    }
    // A draft's public page, or a role that reads no encrypted collection, has none of it to open.
    const call = draft && !vault ? raw : sealedCalls(raw, dataModel, () => opened.current)
    return {
      context,
      call,
      go: onGo,
      setParams: onParams ? (p: Record<string, string>) => paramsTo.current?.(p) : undefined,
      href: pageHref,
      // A draft may be a version nobody approved yet: it reads made-up records, never canopy as the viewer.
      canopyReads: surface === 'member' && !embed && !copy,
      canConnect: surface === 'member' && !embed,
      connections: surface === 'member' && !embed ? connections : undefined,
      samples: copy ? sampleConnections(samples) : undefined,
      async load() {
        if (surface === 'link') return { record: link?.record ?? {} }
        const sources = page.sources as Record<string, unknown>[]
        const own = sources.filter(isCollection)
        const canopy = sources.filter((s) => !isCollection(s)) as unknown as DynamicViewSource[]
        const entries = await Promise.all(own.map(async (s) => {
          try {
            return [s.alias, await call({ op: 'query', collection: s.collection, where: s.where, order: s.order, limit: s.limit })] as const
          } catch (e) {
            return [s.alias, { error: e instanceof Error ? e.message : String(e) }] as const
          }
        }))
        const data: Record<string, unknown> = Object.fromEntries(entries)
        if (canopy.length && embed) {
          for (const s of canopy) data[s.alias] = { error: 'canopy reads are not available on a page shown inside another site' }
        } else if (canopy.length && copy) {
          for (const s of canopy) data[s.alias] = { error: 'a test copy reads no live canopy data' }
        } else if (canopy.length && surface === 'member') {
          const guide = await getDynamicViewGuide()
          Object.assign(data, await readSources(guide.catalog, { workspace: workspace.slug, project: null }, canopy))
        }
        return data
      },
    }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [context, page, workspace.slug, surface, draft, practice, vault, samples, link?.token, connections, !!onParams, !!embed])

  const scope: ViewScope = useMemo(
    () => ({ workspace, project: null, view: { id: 0, slug: page.slug, title: page.title, version: 0 }, viewer }),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [workspace.slug, page.slug, viewer.email],
  )
  const bundlePages = (pages ?? [page]).filter((p) => p.kind === 'bundle').map((p) => ({ slug: p.slug, entry: p.entry }))
  const bundleKey = JSON.stringify(bundlePages)
  // Inside `/embed/app` the sandbox names the site that frames the shell, so its `frame-ancestors` admits it.
  const frameQuery = useMemo(
    () => (embed ? { canopy_embed: embed.site, canopy_embed_ws: embed.workspace } : undefined),
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [embed?.site, embed?.workspace],
  )
  const view = useMemo(() => {
    if (page.kind !== 'bundle' || !page.bundle_url) return { code: page.code, shared, sources: [] }
    // An encrypted app's params are not sent: its code reads them from `canopy.app`.
    const qs = new URLSearchParams({ ...(encrypted && !draft ? {} : params), ...frameQuery }).toString()
    return { code: '', sources: [], bundle: { src: `${page.bundle_url}${qs ? `?${qs}` : ''}`, pages: bundlePages } }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [page.code, shared, page.kind, page.bundle_url, paramsKey, bundleKey, frameQuery, encrypted, draft])

  return (
    <>
      {error && <div data-app-error className={`${fill ? 'absolute inset-x-0 top-0 z-10 m-2' : 'mb-3'} rounded-md border border-destructive/40 bg-destructive/10 p-3 text-sm text-destructive`}>{error}</div>}
      {/* A live member page is the page canopy's panel is on: it may describe itself to the agent bound
          to this app and offer it actions (its `page_*` tools), as a view does on its own page. Never
          with encrypted data: what the page tells the agent would leave this browser unencrypted. */}
      {ask}
      {written.length > 0 && (
        <div className={fill ? 'absolute inset-x-0 top-0 z-10 m-2' : ''}>
          <EmailNotice workspace={workspace.slug} app={app.key} rows={written} onClose={() => setWritten([])} />
        </div>
      )}
      <DynamicViewFrame view={view} scope={scope} onError={setError} onFault={(e, line) => fault.current?.(e, line)} app={hosted} pagePanel={surface === 'member' && !copy && !embed && !encrypted}
        browser={surface === 'member' && !copy ? browser : undefined} fill={fill}
        host={surface === 'member' && !copy ? embed?.host : undefined} frameQuery={frameQuery} />
    </>
  )
}

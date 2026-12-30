/**
 * Draws one dynamic view: frames the sandbox (`/dynamic-views/frame/`) and answers it.
 *
 * The frame's sandbox grants scripts and nothing else — never the same-origin
 * flag: beside scripts on a same-origin URL it is no sandbox at all (the guard in
 * lib/uploadedContentSandbox.test.ts holds every app iframe to that). So the
 * frame has an opaque origin, and its messages arrive with `origin === "null"`;
 * we accept one only when `event.source` is this frame's own window. Every read
 * it asks for goes through `resolveRead` (bridge.ts) and is made here, as the
 * viewer, under the view's workspace. What it may make happen is what the view declares:
 * an agent task (`agentTasks.ts`), started here as the viewer and cancelled if this frame
 * goes away while it runs; a Salesforce call (`connectionCalls.ts`); and, on a project view,
 * a task of that project marked done or reopened from a click (`taskActions.ts`).
 * Design: docs/architecture/dynamic-views.md.
 */
import { useCallback, useEffect, useRef, useState } from 'react'
import { useNavigate } from 'react-router-dom'
import { confirmAction } from 'canopy-ui/ui'
import { cancelAgentTask, createAgentTask, getAgentTask, type AgentTask } from '@/api/agentTasks'
import { apiUrl } from '@/api/base'
import { actOnDynamicViewTask, getDynamicViewGuide, type DynamicViewSource } from '@/api/dynamicViews'
import { ViewAgentTasks, type DeclaredTask } from './agentTasks'
import { connectionClient } from '@/api/connectionCalls'
import { myCredentials } from '@/connections/credentialSource'
import { ConnectionCalls, NEEDS_CLICK, pageClickedFrame, refusalMembers, type ConnectionClient, type DeclaredConnection } from './connectionCalls'
import { checkConnect, connectOutcome, disconnectLent, lendStartPath, type LendRequest } from './connections'
import { checkAsk, endGoogleAccess, GoogleAccessDialog, type GoogleAccessAsk, type GoogleAccessRequest } from './googleAccess'
import { connectReturnTo, resolveNavigation, resolveRead, type CatalogModel, type ReadContext } from './bridge'
import { ViewPagePanel } from './pagePanel'
import { runTaskAction, type TaskAction } from './taskActions'
import { Gestures } from './gestures'
import { OpError, opsCatalogue, runGoogleOp } from './googleOps'
import { checkDownload, cleanParams, externalUrl, MAX_CLIPBOARD_CHARS, type Download } from './frameOut'
import { checkHostEmit, type AppHost } from './hostEvents'
import { currentAssistant } from '@/widget/assistant'
import {
  CHANNEL,
  isMessage,
  type AgentTaskStatus,
  type AppContext,
  type AppOp,
  type BrowserInfo,
  type BundleInfo,
  type FrameMessage,
  type HostMessage,
  type Mode,
  type ModeInfo,
  type ReadRequest,
  type ViewScope,
} from './protocol'
import { leavePage } from '@/lib/leavePage'

export interface FrameView {
  code: string
  /** The app's shared code (its manifest's `shared`), whose names `code` may use. */
  shared?: string
  sources: DynamicViewSource[]
  /** The agent tasks the code may start (the view's `agent_tasks`); none when absent. */
  agent_tasks?: readonly DeclaredTask[]
  /** The calls the code may make on a connected account (the view's `connections`). */
  connections?: readonly DeclaredConnection[]
  /** The status moves the code may make on its project's tasks (the view's `task_actions`). */
  task_actions?: readonly string[]
  /** Drawn from unsaved edits: there is no revision to call as. */
  preview?: boolean
  /** A workspace app's bundle page: the frame loads `src` (one of the app's own HTML files, served
   *  sandboxed by apps/workspace_apps/bundles.py) instead of compiling `code`. */
  bundle?: BundleInfo & { src: string }
}

/** A bundle page keeps its own `<form>` submit handlers: the submit event needs `allow-forms`, and the
 *  bundle's CSP (`form-action 'none'`) keeps anything from being submitted. Never `allow-same-origin`. */
const BUNDLE_SANDBOX = 'allow-scripts allow-forms'


/** What the frame is told about a task: its progress, not the request it was sent. */
function statusOf(t: AgentTask): AgentTaskStatus {
  return {
    id: t.id, agent: t.agent, name: t.name, status: t.status, error: t.error ?? '',
    ...(t.status === 'done' ? { result: t.result ?? null } : {}),
    notes: t.notes, turn_id: t.turn_id ?? null, deadline_at: t.deadline_at, created_at: t.created_at, finished_at: t.finished_at ?? null,
  }
}

function message(e: unknown): string {
  return e instanceof Error ? e.message : String(e)
}

/**
 * The browser extension's panel (src/ext/ExtPanelPage.tsx): the tab beside it, as one app
 * page may reach it. Every call is judged by the panel's gate (src/ext/extensionBridge.ts),
 * never by what the frame says; without it `canopy.browser` is null in the frame.
 */
export interface BrowserHost {
  info: BrowserInfo
  context(): { tab: { url: string; title: string } } | null
  /** `clicked`: a click on this frame, read by the page when the call arrived (an act needs one). */
  request(capability: unknown, args: unknown, clicked: boolean): Promise<unknown>
  open(url: unknown): void
  /** Admitted adapter events, and `context` when the tab changes; returns an unsubscribe. */
  subscribe(listener: (event: string, data: unknown) => void): () => void
  /** The person's mode for this app (`ext/modeStore.ts`): what `canopy.google` runs in. */
  mode: { get(): Mode; set(mode: Mode): void; subscribe(listener: (mode: Mode) => void): () => void }
}

/** The page's mode as the frame is told it: only `server` anywhere but the extension's panel. */
function modeInfo(browser: BrowserHost | undefined): ModeInfo {
  return browser ? { current: browser.mode.get(), available: ['local', 'server'] } : { current: 'server', available: ['server'] }
}

interface Props {
  view: FrameView
  scope: ViewScope
  /** Called with the frame's compile or runtime error, or null once it draws again. */
  onError?: (message: string | null) => void
  /** An error's type and line, as the frame says them: neither is to be believed (`pageReport.ts` checks). */
  onFault?: (error: unknown, line: unknown) => void
  /** The view is the page (its own `/views/<slug>`, or a workspace app's page): it may describe
   *  itself to canopy's panel and offer the agent actions (`pagePanel.ts`). Not on a page drawing several. */
  pagePanel?: boolean
  /**
   * A workspace app's page (apps/workspace_apps). `load` replaces the catalog
   * reads of `view.sources` (an app reads its own collections, through its own
   * routes); `call` answers the page's query/act/history, `go` its moves between
   * pages. Without it the frame is a plain dynamic view and every app call is refused.
   */
  app?: {
    context: AppContext
    load: () => Promise<Record<string, unknown>>
    call: (op: AppOp) => Promise<unknown>
    go: (page: string, params: Record<string, string>) => void
    /** `canopy.page.setParams`: put these params in the canopy page's own URL, without a reload or a new frame. */
    setParams?: (params: Record<string, string>) => void
    /** The canopy URL of another page of the app, for `go` with `newTab` (a bundle page's `canopy.open`). */
    href?: (page: string, params: Record<string, string>) => string
    /** May the page use canopy.read (the dynamic-view catalog)? Never on the public page. */
    canopyReads: boolean
    /** May the page use connections? Only a signed-in member's page. */
    canConnect?: boolean
    /** A test copy's made-up answers, which stand in for every connected account (`sampleAnswers.ts`). */
    samples?: ConnectionClient
    /** The app's declared connections, if known here; the server decides when not. */
    connections?: readonly DeclaredConnection[]
  }
  /** Drawn in the browser extension's panel: what `canopy.browser` reaches. */
  browser?: BrowserHost
  /** A full-bleed page (`layout: "full"`): the frame fills its box (the host sizes it to the viewport) and
   *  scrolls itself, so `position: fixed` inside it is the viewport's; the frame's own height is ignored. */
  fill?: boolean
  /** An app page framed on a host site (`/embed/app`): the host events `canopy.host.emit` may send it.
   *  Without it `canopy.host.available` is false. */
  host?: AppHost
  /** Extra query for the sandbox frame's own address (`/embed/app` names its site, so the frame's
   *  `frame-ancestors` lets that site be an ancestor: `apps/embedding/views_embed.py::embed_ancestors`). */
  frameQuery?: Record<string, string>
}

/** Save a file from this page: a blob URL of canopy's origin, typed so it never renders (frameOut.ts), clicked
 *  with `download` and revoked. */
function saveFile(d: Download): void {
  const url = URL.createObjectURL(d.data instanceof Blob ? d.data : new Blob([d.data as BlobPart], { type: d.type }))
  const a = document.createElement('a')
  a.href = url
  a.download = d.name
  a.rel = 'noopener'
  a.style.display = 'none'
  document.body.appendChild(a)
  a.click()
  a.remove()
  setTimeout(() => URL.revokeObjectURL(url), 30_000)
}

async function readAs(url: string): Promise<unknown> {
  const res = await fetch(apiUrl(url), { credentials: 'same-origin', headers: { Accept: 'application/json' } })
  const text = await res.text()
  let body: unknown = null
  try {
    body = text ? JSON.parse(text) : null
  } catch {
    body = null
  }
  if (!res.ok) {
    const detail = body && typeof body === 'object' ? (body as { detail?: unknown; title?: unknown }).detail ?? (body as { title?: unknown }).title : null
    throw new Error(typeof detail === 'string' ? detail : `HTTP ${res.status}`)
  }
  return body
}

export async function readSources(catalog: CatalogModel[], ctx: ReadContext, sources: DynamicViewSource[]) {
  const entries = await Promise.all(
    (sources ?? []).map(async (s) => {
      const r = resolveRead(catalog, ctx, { model: s.model, params: s.params, path: s.path })
      if (!r.ok) return [s.alias, { error: r.error }] as const
      try {
        return [s.alias, await readAs(r.url)] as const
      } catch (e) {
        return [s.alias, { error: e instanceof Error ? e.message : String(e) }] as const
      }
    }),
  )
  return Object.fromEntries(entries) as Record<string, unknown>
}

function theme(): 'light' | 'dark' {
  return document.documentElement.classList.contains('dark') ? 'dark' : 'light'
}

export function DynamicViewFrame({ view, scope, onError, onFault, app, pagePanel = false, browser, fill = false, host, frameQuery }: Props) {
  const frame = useRef<HTMLIFrameElement>(null)
  // A pointerdown/keydown the page saw a live click for, so a drop or a post-dialog write can still open a lease.
  const gestures = useRef<Gestures | null>(null)
  if (gestures.current === null) gestures.current = new Gestures(() => pageClickedFrame(frame.current))
  const faulted = useRef(onFault)
  faulted.current = onFault
  const loads = useRef(0)
  const [height, setHeight] = useState(240)
  // Whether the page has drawn something of its data: the frame was sent it, and is not empty.
  // `canopy app preview` waits for it (`data-app-drawn`).
  const [drawn, setDrawn] = useState(false)
  const paint = useRef({ sent: false, height: 0 })
  const painted = useCallback((now: Partial<{ sent: boolean; height: number }>) => {
    Object.assign(paint.current, now)
    setDrawn(paint.current.sent && paint.current.height > 0)
  }, [])
  const [gone, setGone] = useState(false)
  // Bumped by a bundle page's `reload` message: a new key mounts a fresh frame, whose first load is a first load.
  const [epoch, setEpoch] = useState(0)
  // A view asking to lend an agent the viewer's Google account: canopy's own dialog.
  const [accessAsk, setAccessAsk] = useState<{ id: number; ask: GoogleAccessAsk } | null>(null)
  const navigate = useNavigate()
  const ctx: ReadContext = { workspace: scope.workspace.slug, project: scope.project?.handle ?? null }
  const ctxKey = `${ctx.workspace}/${ctx.project ?? ''}`
  // Read through a ref so a draft's declaration (the editor's preview) applies to
  // the next call; the workspace is the view's and does not change under a frame.
  const declared = useRef<readonly DeclaredTask[]>(view.agent_tasks ?? [])
  declared.current = view.agent_tasks ?? []
  const tasks = useRef<ViewAgentTasks | null>(null)
  if (tasks.current === null) {
    const ws = ctx.workspace
    tasks.current = new ViewAgentTasks(
      {
        create: (body) => createAgentTask(ws, body),
        get: (id, waitS, signal) => getAgentTask(ws, id, waitS, signal),
        cancel: (id) => cancelAgentTask(ws, id),
      },
      () => declared.current,
    )
  }
  // Calls to a connected account: what the screen is, read fresh on each call.
  const screen = useRef({ view, scope, app })
  screen.current = { view, scope, app }
  const hostRef = useRef(host)
  hostRef.current = host
  const connectionCalls = useRef<ConnectionCalls | null>(null)
  if (connectionCalls.current === null) {
    connectionCalls.current = new ConnectionCalls(connectionClient, () => {
      const { view: v, scope: sc, app: a } = screen.current
      if (a) {
        return {
          surface: { kind: 'app', workspace: sc.workspace.slug, key: a.context.key },
          declared: a.connections,
          canConnect: a.canConnect === true,
          draft: a.context.draft || !!a.context.practice,
          samples: a.samples,
        }
      }
      const saved = !v.preview && sc.view.id > 0 && sc.view.version > 0
      return {
        surface: saved ? { kind: 'view', id: sc.view.id, version: sc.view.version } : null,
        declared: v.connections ?? [],
        canConnect: true,
      }
    }, { isActive: () => pageClickedFrame(frame.current), recentGesture: () => gestures.current!.recent(true),
      credentials: myCredentials })
  }
  // canopy's panel, on a view's own page: what it shows and what it offers the agent.
  const panel = useRef<ViewPagePanel | null>(null)
  if (panel.current === null && pagePanel) {
    panel.current = new ViewPagePanel(
      (id, name, args) => frame.current?.contentWindow?.postMessage({ channel: CHANNEL, type: 'page-action', id, name, args } satisfies HostMessage, '*'),
      () => ({ slug: screen.current.scope.view.slug, title: screen.current.scope.view.title, workspace: screen.current.scope.workspace.slug }),
    )
  }
  // Leaving the page (or the frame) cancels whatever the view is still waiting on.
  useEffect(() => () => {
    tasks.current?.cancelAll()
    connectionCalls.current?.closeAll()
    panel.current?.dispose()
  }, [])

  const post = useCallback((msg: HostMessage) => {
    // An opaque-origin frame can only be addressed as "*"; the window we post to
    // is our own frame's, and the `gone` check stops us talking to a document it
    // navigated to.
    frame.current?.contentWindow?.postMessage(msg, '*')
  }, [])

  const load = useCallback(async () => {
    if (app) return app.load()
    const guide = await getDynamicViewGuide()
    return readSources(guide.catalog, ctx, view.sources)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [app, view.sources, ctxKey])

  const draw = useCallback(async () => {
    const data = await load()
    const bundle = view.bundle ? { pages: view.bundle.pages } : undefined
    post({ channel: CHANNEL, type: 'render', code: view.code, ...(view.shared ? { shared: view.shared } : {}), data, scope, theme: theme(), app: app?.context, browser: browser?.info, bundle,
      mode: modeInfo(browser), google: opsCatalogue(), ...(host ? { host: { events: [...host.events] } } : {}) })
    painted({ sent: true })
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [post, load, view.code, view.shared, view.bundle, ctxKey, scope.view.version, app?.context, browser, host])

  // The tab's declared events (and changes of tab) reach the frame while it is drawn.
  useEffect(() => {
    if (!browser) return
    return browser.subscribe((event, data) => {
      if (!gone) post({ channel: CHANNEL, type: 'browser-event', event, data })
    })
  }, [browser, post, gone])

  // A switch of mode reaches the frame as it happens; the next `canopy.google` call runs in it.
  useEffect(() => {
    if (!browser) return
    return browser.mode.subscribe(() => {
      if (!gone) post({ channel: CHANNEL, type: 'mode', mode: modeInfo(browser) })
    })
  }, [browser, post, gone])

  useEffect(() => {
    async function onMessage(ev: MessageEvent) {
      if (!frame.current || ev.source !== frame.current.contentWindow || gone) return
      const msg = ev.data as FrameMessage
      if (!isMessage(msg)) return
      switch (msg.type) {
        case 'ready':
          onError?.(null)
          draw().catch((e) => onError?.(e instanceof Error ? e.message : String(e)))
          return
        case 'reload': {
          if (!view.bundle) return
          tasks.current?.cancelAll()
          connectionCalls.current?.closeAll()
          panel.current?.dispose()
          gestures.current?.forget()
          loads.current = 0
          painted({ sent: false, height: 0 })
          setEpoch((e) => e + 1)
          return
        }
        case 'refresh': {
          post({ channel: CHANNEL, type: 'data', data: await load() })
          return
        }
        case 'app': {
          if (!app) {
            post({ channel: CHANNEL, type: 'read-result', id: msg.id, ok: false, error: 'this is a view, not an app: it cannot query or act' })
            return
          }
          try {
            post({ channel: CHANNEL, type: 'read-result', id: msg.id, ok: true, data: await app.call(msg.request) })
          } catch (e) {
            post({ channel: CHANNEL, type: 'read-result', id: msg.id, ok: false, error: e instanceof Error ? e.message : String(e) })
          }
          return
        }
        case 'go': {
          if (!app || typeof msg.page !== 'string') return
          const params = msg.params ?? {}
          // A new tab only from a click on this page (read now, before anything else); else this tab.
          if (msg.newTab && app.href && pageClickedFrame(frame.current)) {
            window.open(app.href(msg.page, params), '_blank', 'noopener,noreferrer')
          } else app.go(msg.page, params)
          return
        }
        case 'fault':
          faulted.current?.(msg.error, msg.line)
          return
        case 'gesture':
          gestures.current!.note()
          return
        case 'open-url': {
          // A new tab only from a live click on this page, read now; https only, never with an opener.
          const clicked = pageClickedFrame(frame.current)
          const url = externalUrl(msg.url)
          const fail = (error: string) => post({ channel: CHANNEL, type: 'read-result', id: msg.id, ok: false, error })
          if (!url) return fail('canopy.open opens only an https address')
          if (!clicked) return fail(NEEDS_CLICK)
          try {
            if (browser) browser.open(url)
            else window.open(url, '_blank', 'noopener,noreferrer')
            post({ channel: CHANNEL, type: 'read-result', id: msg.id, ok: true, data: null })
          } catch (e) {
            fail(message(e))
          }
          return
        }
        case 'page-params': {
          const params = cleanParams(msg.params)
          if (typeof params === 'string') return post({ channel: CHANNEL, type: 'read-result', id: msg.id, ok: false, error: params })
          if (!app?.setParams) {
            return post({ channel: CHANNEL, type: 'read-result', id: msg.id, ok: false, error: 'only a workspace app\'s page has URL parameters' })
          }
          app.setParams(params)
          post({ channel: CHANNEL, type: 'read-result', id: msg.id, ok: true, data: params })
          return
        }
        case 'host-emit': {
          // The click is read NOW, in the message event, as for a write (hostEvents.ts).
          const checked = checkHostEmit(hostRef.current, msg.name, msg.payload, pageClickedFrame(frame.current))
          if (typeof checked === 'string') return post({ channel: CHANNEL, type: 'read-result', id: msg.id, ok: false, error: checked })
          try {
            hostRef.current!.emit(checked.name, checked.payload)
            post({ channel: CHANNEL, type: 'read-result', id: msg.id, ok: true, data: null })
          } catch (e) {
            post({ channel: CHANNEL, type: 'read-result', id: msg.id, ok: false, error: message(e) })
          }
          return
        }
        case 'clipboard': {
          const clicked = pageClickedFrame(frame.current) || gestures.current!.recent()
          const fail = (error: string) => post({ channel: CHANNEL, type: 'read-result', id: msg.id, ok: false, error })
          if (typeof msg.text !== 'string' || msg.text.length > MAX_CLIPBOARD_CHARS) return fail('canopy.clipboard.write takes text, at most a million characters')
          if (!clicked) return fail(NEEDS_CLICK)
          if (!navigator.clipboard?.writeText) return fail('This browser has no clipboard here.')
          navigator.clipboard.writeText(msg.text)
            .then(() => post({ channel: CHANNEL, type: 'read-result', id: msg.id, ok: true, data: null }))
            .catch((e) => fail(`Couldn't copy: ${message(e)}`))
          return
        }
        case 'download': {
          const clicked = gestures.current!.active()
          const d = checkDownload(msg.name, msg.mime, msg.data)
          const fail = (error: string) => post({ channel: CHANNEL, type: 'read-result', id: msg.id, ok: false, error })
          if (typeof d === 'string') return fail(d)
          if (!clicked) return fail(NEEDS_CLICK)
          try {
            saveFile(d)
            post({ channel: CHANNEL, type: 'read-result', id: msg.id, ok: true, data: { name: d.name } })
          } catch (e) {
            fail(message(e))
          }
          return
        }
        case 'browser': {
          const id = msg.id
          const req = (msg.request ?? {}) as { op?: unknown; capability?: unknown; args?: unknown; url?: unknown }
          const fail = (error: string, code = 'bad_request') =>
            post({ channel: CHANNEL, type: 'read-result', id, ok: false, error, code })
          if (!browser) return fail('canopy.browser exists only in the browser extension\'s panel')
          if (req.op === 'context') {
            post({ channel: CHANNEL, type: 'read-result', id, ok: true, data: browser.context() })
            return
          }
          if (req.op === 'open') {
            // Read the click NOW, before any await: a page may open a tab only from a click on it.
            if (!pageClickedFrame(frame.current)) return fail(NEEDS_CLICK, 'needs_click')
            try {
              browser.open(req.url)
              post({ channel: CHANNEL, type: 'read-result', id, ok: true, data: null })
            } catch (e) {
              fail(message(e), (e as { code?: string }).code)
            }
            return
          }
          if (req.op === 'request') {
            // The click too is read NOW, by this page: the gate relays an act only with one.
            browser.request(req.capability, req.args, pageClickedFrame(frame.current))
              .then((data) => post({ channel: CHANNEL, type: 'read-result', id, ok: true, data }))
              .catch((e) => fail(message(e), (e as { code?: string }).code ?? 'adapter_error'))
            return
          }
          return fail('unknown canopy.browser call')
        }
        case 'google': {
          const id = msg.id
          // The click is read NOW, in the message event: a local act and a server write both need it.
          const clicked = pageClickedFrame(frame.current)
          const calls = connectionCalls.current!
          runGoogleOp(msg.op, msg.args, {
            mode: browser ? browser.mode.get() : 'server',
            local: browser ? { request: (capability, args, c) => browser.request(capability, args, c) } : undefined,
            server: { call: (r) => calls.handle(r), begin: () => calls.begin() },
            clicked,
            viewerEmail: scope.viewer.email,
          })
            .then((data) => post({ channel: CHANNEL, type: 'read-result', id, ok: true, data }))
            .catch((e) => post({
              channel: CHANNEL, type: 'read-result', id, ok: false, error: message(e),
              ...refusalMembers(e), ...(e instanceof OpError ? { code: e.code } : (e as { code?: string })?.code ? { code: (e as { code: string }).code } : {}),
            }))
          return
        }
        case 'mode-set': {
          const id = msg.id
          const fail = (error: string, code = 'bad_request') => post({ channel: CHANNEL, type: 'read-result', id, ok: false, error, code })
          if (!browser) return fail('Only server mode is available outside the Dimagi Canopy extension\'s panel.', 'not_in_mode')
          if (!pageClickedFrame(frame.current)) return fail(NEEDS_CLICK, 'needs_click')
          if (msg.mode !== 'local' && msg.mode !== 'server') return fail('A mode is "local" or "server".')
          browser.mode.set(msg.mode)
          post({ channel: CHANNEL, type: 'read-result', id, ok: true, data: modeInfo(browser) })
          return
        }
        case 'read': {
          if (app && !app.canopyReads) {
            post({ channel: CHANNEL, type: 'read-result', id: msg.id, ok: false, error: app.context.draft || app.context.practice ? 'a test copy reads no live canopy data' : 'a public page reads only its own app' })
            return
          }
          const guide = await getDynamicViewGuide()
          const r = resolveRead(guide.catalog, ctx, msg.request as ReadRequest)
          if (!r.ok) {
            post({ channel: CHANNEL, type: 'read-result', id: msg.id, ok: false, error: r.error })
            return
          }
          try {
            post({ channel: CHANNEL, type: 'read-result', id: msg.id, ok: true, data: await readAs(r.url) })
          } catch (e) {
            post({ channel: CHANNEL, type: 'read-result', id: msg.id, ok: false, error: e instanceof Error ? e.message : String(e) })
          }
          return
        }
        case 'agent-task': {
          const id = msg.id
          tasks.current!.run(msg.request, (t) => post({ channel: CHANNEL, type: 'agent-task-status', id, task: statusOf(t) }))
            .then((data) => post({ channel: CHANNEL, type: 'read-result', id, ok: true, data }))
            .catch((e) => post({ channel: CHANNEL, type: 'read-result', id, ok: false, error: message(e) }))
          return
        }
        case 'agent-task-read': {
          const id = msg.id
          tasks.current!.read(msg.taskId)
            .then((t) => post({ channel: CHANNEL, type: 'read-result', id, ok: true, data: statusOf(t) }))
            .catch((e) => post({ channel: CHANNEL, type: 'read-result', id, ok: false, error: message(e) }))
          return
        }
        case 'google-access': {
          const id = msg.id
          const req = (msg.request ?? {}) as GoogleAccessRequest
          const agents = [...new Set(declared.current.map((t) => t.agent))]
          const reply = (ok: boolean, data: unknown, error = '') =>
            post(ok ? { channel: CHANNEL, type: 'read-result', id, ok: true, data } : { channel: CHANNEL, type: 'read-result', id, ok: false, error })
          if (req.action === 'end') {
            if (!agents.includes(String(req.agent))) return reply(false, null, `this view declares no task for ${req.agent}`)
            endGoogleAccess(String(req.agent), String(req.account || ''))
              .then(async (r) => {
                post({ channel: CHANNEL, type: 'data', data: await load() })
                reply(true, r)
              })
              .catch((e) => reply(false, null, message(e)))
            return
          }
          const ask = checkAsk(req, agents)
          if (typeof ask === 'string') return reply(false, null, ask)
          setAccessAsk({ id, ask })
          return
        }
        case 'connections': {
          const id = msg.id
          const req = (msg.request ?? {}) as LendRequest & { action?: string; id?: string }
          const agents = [...new Set(declared.current.map((t) => t.agent))]
          const reply = (ok: boolean, data: unknown, error = '') =>
            post(ok ? { channel: CHANNEL, type: 'read-result', id, ok: true, data } : { channel: CHANNEL, type: 'read-result', id, ok: false, error })
          if (req.action === 'outcome') return reply(true, connectOutcome(window.location.search))
          if (req.action === 'disconnect') {
            disconnectLent(String(req.id || ''), String(req.agent || ''), agents)
              .then(async (outcome) => {
                post({ channel: CHANNEL, type: 'data', data: await load() })
                reply(true, { outcome })
              })
              .catch((e) => reply(false, null, message(e)))
            return
          }
          const ask = checkConnect(req, agents)
          if (typeof ask === 'string') return reply(false, null, ask)
          // Google's screen and canopy's connection page, passkey and all, are what stand behind this.
          leavePage(lendStartPath(ask, ctx.workspace, window.location.pathname))
          return
        }
        case 'connection-call': {
          const id = msg.id
          // Read the page's own activation NOW, in the message event: handle() does it before any await.
          connectionCalls.current!.handle(msg.request)
            .then((data) => post({ channel: CHANNEL, type: 'read-result', id, ok: true, data }))
            .catch((e) => post({ channel: CHANNEL, type: 'read-result', id, ok: false, error: message(e), ...refusalMembers(e) }))
          return
        }
        case 'task-action': {
          const id = msg.id
          // The click is read NOW, in the message event, before any await (taskActions.ts).
          const clicked = pageClickedFrame(frame.current)
          const { view: v, scope: sc, app: a } = screen.current
          const saved = !v.preview && sc.view.id > 0 && sc.view.version > 0
          runTaskAction(
            (viewId: number, key: string, action: TaskAction) => actOnDynamicViewTask(viewId, key, action),
            { viewId: saved ? sc.view.id : null, declared: v.task_actions ?? [], app: !!a },
            msg.request,
            clicked,
          )
            .then((data) => post({ channel: CHANNEL, type: 'read-result', id, ok: true, data }))
            .catch((e) => post({ channel: CHANNEL, type: 'read-result', id, ok: false, error: message(e) }))
          return
        }
        case 'connection-begin': {
          const id = msg.id
          // As above: begin() reads the activation before any await.
          connectionCalls.current!.begin()
            .then((data) => post({ channel: CHANNEL, type: 'read-result', id, ok: true, data }))
            .catch((e) => post({ channel: CHANNEL, type: 'read-result', id, ok: false, error: message(e), ...refusalMembers(e) }))
          return
        }
        case 'navigate': {
          const base = import.meta.env.BASE_URL.replace(/\/$/, '')
          const to = resolveNavigation(ctx.workspace, msg.path, { origin: window.location.origin, base })
          if (to.kind === 'app') navigate(to.to)
          else if (to.kind === 'connect') {
            if (app?.context.draft || app?.context.practice) return // a test copy uses no account, so it connects none
            // Only on a click in this view; Google's own consent screen is the ask, and it comes back here.
            if (!pageClickedFrame(frame.current)) return
            to.url.searchParams.set('return_to', connectReturnTo(window.location.pathname, window.location.search, base))
            leavePage(to.url.toString())
          }
          else if (to.kind === 'external' && (await confirmAction(to.url.toLowerCase().startsWith('mailto:')
            ? { title: `Open your email app to write to ${to.url.slice(7).split('?')[0]}?`, action: 'Open' }
            : { title: `Open ${new URL(to.url).host} in a new tab?`, body: to.url, action: 'Open' }))) {
            window.open(to.url, '_blank', 'noopener,noreferrer')
          }
          return
        }
        case 'page-state': {
          const refused = panel.current ? panel.current.setState(msg.state) : 'only a view on its own page talks to canopy\'s panel'
          if (refused) onError?.(`canopy.page.setState: ${refused}`)
          return
        }
        case 'page-action-register': {
          const refused = panel.current ? panel.current.register(msg.spec) : 'only a view on its own page talks to canopy\'s panel'
          if (refused) onError?.(`canopy.page.registerAction: ${refused}`)
          return
        }
        case 'page-action-unregister':
          panel.current?.unregister(msg.name)
          return
        case 'page-action-result':
          panel.current?.answer(Number(msg.id), msg.ok === true, msg.data, String(msg.error ?? ''))
          return
        case 'page-ask': {
          // Opens the panel with a question as the viewer: only for a click on this view.
          const text = typeof msg.text === 'string' ? msg.text.trim() : ''
          if (panel.current && text && pageClickedFrame(frame.current)) currentAssistant()?.ask?.(text.slice(0, 2000))
          return
        }
        case 'resize':
          if (Number.isFinite(msg.height)) {
            setHeight(Math.min(Math.max(Math.round(msg.height), 80), 20000))
            painted({ height: msg.height })
          }
          return
        case 'error':
          if (msg.source || msg.stack) console.warn('[canopy] page error', msg.source ?? '', msg.stack ?? '')
          onError?.(String(msg.message ?? 'the view failed'))
          return
      }
    }
    window.addEventListener('message', onMessage)
    return () => window.removeEventListener('message', onMessage)
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [draw, load, post, navigate, gone, ctxKey, view.sources, app, browser])

  // A changed view (an edit, a restored version) redraws in the same frame.
  useEffect(() => {
    if (loads.current > 0 && !gone) draw().catch((e) => onError?.(e instanceof Error ? e.message : String(e)))
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [view.code, view.shared, view.sources, app?.context])

  if (gone) {
    return (
      <div className="rounded-lg border border-border bg-card p-4 text-sm text-muted-foreground">
        This view navigated its frame away, so canopy stopped talking to it. Reload the page to draw it again.
      </div>
    )
  }
  return (
    <>
    {accessAsk && (
      <GoogleAccessDialog
        ask={accessAsk.ask}
        onDone={(r) => {
          const id = accessAsk.id
          setAccessAsk(null)
          if (!r.ok) {
            post({ channel: CHANNEL, type: 'read-result', id, ok: false, error: r.error || 'not connected' })
            return
          }
          void load().then((data) => {
            post({ channel: CHANNEL, type: 'data', data })
            post({ channel: CHANNEL, type: 'read-result', id, ok: true, data: { ok: true, account: r.account, until: r.until } })
          })
        }}
      />
    )}
    <iframe
      key={epoch}
      ref={frame}
      data-app-drawn={app && drawn ? '' : undefined}
      title={view.bundle ? scope.view.title : 'Dynamic view'}
      src={view.bundle ? apiUrl(view.bundle.src) : apiUrl(`/dynamic-views/frame/?${new URLSearchParams({ theme: theme(), ...frameQuery })}`)}
      sandbox={view.bundle ? BUNDLE_SANDBOX : 'allow-scripts'}
      referrerPolicy="no-referrer"
      className="block w-full border-0"
      // Full-bleed: the host's box is the viewport and the frame scrolls itself. Otherwise a bundle page, an
      // existing UI that often lays itself out to the window, gets one — the rest of the screen below the
      // chrome its host measured (`--canopy-app-chrome`, WorkspaceAppPage); a JSX page is as tall as it draws.
      style={fill ? { height: '100%', width: '100%' } : view.bundle ? { height, minHeight: 'calc(100dvh - var(--canopy-app-chrome, 12rem))' } : { height }}
      onLoad={() => {
        loads.current += 1
        // The first load is the frame; any later one means the view's code
        // replaced the document. Stop answering it.
        if (loads.current > 1) {
          tasks.current?.cancelAll()
          connectionCalls.current?.closeAll()
          panel.current?.dispose()
          gestures.current?.forget()
          setGone(true)
        }
      }}
    />
    </>
  )
}

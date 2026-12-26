import { Component, useEffect, useState, type ReactNode } from 'react'
import { createRoot } from 'react-dom/client'

import './frame.css'
import {
  CHANNEL,
  CONNECTION_CAPABILITIES,
  frameRejection,
  isMessage,
  NO_HOST,
  type AgentTaskStatus,
  type AppContext,
  type AppOp,
  type AiAnswer,
  type AiRequest,
  type AppTaskFilters,
  type BrowserInfo,
  type FrameMessage,
  type GoogleCatalogue,
  type HostInfo,
  type HostMessage,
  type ModeInfo,
  type ReadRequest,
  type Rows,
  type ViewScope,
  quietRows,
} from '../protocol'
import { compile, compileFill, type ViewComponent } from './compile'
import { pdfText } from './pdf'
import { faultOf, isPages, isPagesRejection } from './faults'
import { AppKitContext, NavigateContext, setFillCompiler, type AppApi, type FieldSpec } from './kit'

/** The drawn app's shared code, which a slot fill uses as its page does. */
let sharedCode = ''
setFillCompiler(((code: string) => compileFill(code, sharedCode)) as Parameters<typeof setFillCompiler>[0])

/**
 * Entry point of the frame a dynamic view runs in (`/dynamic-views/frame/`,
 * apps/dynamic_views/frame.py). Not the app's entry: no router, no auth, no
 * service worker, no API client — the frame has no network, and asks the canopy
 * page for everything (`../protocol.ts`).
 *
 * `window.CANOPY_DV.origins` is injected by the server: the only origins whose
 * messages this frame accepts. The page that framed it is one of them; the view's
 * own code runs in this same window and so could post messages too, but only to
 * the parent, and only the ones the page already answers for it.
 */

declare global {
  interface Window {
    CANOPY_DV?: { origins: string[] }
  }
}

const ORIGINS = window.CANOPY_DV?.origins ?? []
// Where the browser says who framed us (Chrome, Safari), start talking only to
// that origin — if it is one the server named — instead of offering each in turn.
const ancestor = (location as Location & { ancestorOrigins?: DOMStringList }).ancestorOrigins?.[0]
let parentOrigin: string | null = ancestor && ORIGINS.includes(ancestor) ? ancestor : null

function toHost(msg: FrameMessage) {
  // Until the page has spoken we do not know which canopy origin framed us; a
  // message to a non-matching targetOrigin is dropped, so this delivers once.
  for (const origin of parentOrigin ? [parentOrigin] : ORIGINS) window.parent.postMessage(msg, origin)
}

let nextId = 1
const pending = new Map<number, { resolve: (v: unknown) => void; reject: (e: Error) => void }>()
const statusListeners = new Map<number, (task: AgentTaskStatus) => void>()
/** The actions this view offers canopy's panel, by name (`canopy.page.registerAction`). */
const pageActions = new Map<string, (args: Record<string, unknown>) => unknown>()

async function runPageAction(id: number, name: string, args: Record<string, unknown>) {
  const run = pageActions.get(name)
  try {
    if (!run) throw new Error(`this view offers no action "${name}"`)
    const data = await run(args ?? {})
    // JSON only: what goes back to the agent is data, never a function or a node.
    toHost({ channel: CHANNEL, type: 'page-action-result', id, ok: true, data: JSON.parse(JSON.stringify(data ?? null)) })
  } catch (e) {
    toHost({ channel: CHANNEL, type: 'page-action-result', id, ok: false, error: e instanceof Error ? e.message : String(e) })
  }
}

function ask(msg: (id: number) => FrameMessage): Promise<unknown> {
  const id = nextId++
  return new Promise((resolve, reject) => {
    pending.set(id, { resolve, reject })
    toHost(msg(id))
  })
}

/** Values to strings, nulls dropped: page params as the URL holds them. */
function strings(params: Record<string, unknown> = {}): Record<string, string> {
  return Object.fromEntries(Object.entries(params ?? {}).filter(([, v]) => v != null).map(([k, v]) => [k, String(v)]))
}

// ---- canopy.mode and canopy.google (docs/architecture/local-and-server-modes.md) --------------------

let modeNow: ModeInfo = { current: 'server', available: ['server'] }
let catalogue: GoogleCatalogue = {}
const modeHandlers = new Set<(mode: ModeInfo) => void>()

function withCode<T>(p: Promise<T>): Promise<T> {
  return p.catch((e: Error & { error?: string; code?: string }) => {
    if (e.error) e.code = e.error
    throw e
  })
}

/** The page's mode, chosen by the person: what `canopy.google` runs in. Never switched by a failure. */
const modeApi = {
  /** 'local' (the tab beside the extension's panel) or 'server' (through canopy-web). */
  get current() { return modeNow.current },
  /** The modes this page may be in: ['server'] anywhere but the extension's panel. */
  get available() { return [...modeNow.available] },
  /** Switch this app's mode, from a click (the panel's own switch does the same). */
  set: (mode: 'local' | 'server') =>
    withCode(ask((id) => ({ channel: CHANNEL, type: 'mode-set', id, mode }))) as Promise<ModeInfo>,
  /** Hear a switch of mode. Returns an unsubscribe. */
  on(handler: (mode: ModeInfo) => void) {
    if (typeof handler !== 'function') throw new Error('canopy.mode.on(handler): handler must be a function')
    modeHandlers.add(handler)
    return () => { modeHandlers.delete(handler) }
  },
}

/** Google operations by name, run in the page's mode. Each answer carries the `mode` it ran in; an
 *  operation the mode lacks rejects `not_in_mode`, a local one with nothing on screen `not_on_screen`. */
const run = (op: string, args: Record<string, unknown> = {}) =>
  withCode(ask((id) => ({ channel: CHANNEL, type: 'google', id, op, args })))
const googleApi = {
  /** {op: {modes, act, summary}}: what each operation does and where it runs. */
  get ops() { return JSON.parse(JSON.stringify(catalogue)) as GoogleCatalogue },
  /** Whether `op` runs in the page's mode now. */
  can: (op: string) => !!catalogue[op]?.modes.includes(modeNow.current),
  run,
  gmail: {
    /** {mode, threadId, subject, gmailUrl, messages: [...]}, oldest first. Local: the thread on screen. */
    thread: (args: { threadId?: string } = {}) => run('gmail.thread', args),
    /** A new email or a reply, never sent, from a click. Local: open on screen; server: saved in Drafts. */
    draft: (args: Record<string, unknown>) => run('gmail.draft', args),
    /** Local only: the email open on screen. */
    openEmail: () => run('gmail.open_email'),
    /** Local only: write into the compose window on screen, from a click. */
    fillCompose: (args: { bodyText: string; mode?: 'insert' | 'replace'; subject?: string }) => run('gmail.fill_compose', args),
    /** Local only: the compose window's recipients. */
    composeRecipients: () => run('gmail.compose_recipients'),
  },
}

/** The app page drawn now, for `canopy.open(page)` and `canopy.page.setParams` (null on a plain view). */
let currentApp: AppApi | null = null
/** The site framing this app page (`/embed/app`), as the canopy page said; null everywhere else. */
let hostNow: HostInfo | null = null

/** `canopy.host`: tell the site that frames this app page one of the events its app declares. */
const hostApi = {
  /** True only when a host site frames the page; on canopy itself, false (show your own fallback). */
  get available() { return hostNow !== null },
  /** The event names the app declares, when framed; [] otherwise. */
  get events() { return hostNow ? [...hostNow.events] : [] },
  /** Send a declared event with a JSON payload (≤ 1 MiB), from a click. Resolves null once it is
   *  sent; rejects with a sentence (no host, an undeclared name, no click, a payload too big). */
  emit(name: string, payload?: unknown): Promise<unknown> {
    if (!hostNow) return Promise.reject(new Error(NO_HOST))
    return ask((id) => ({ channel: CHANNEL, type: 'host-emit', id, name: String(name ?? ''), payload: payload ?? null }))
  },
}

const canopy = {
  /** The tab beside the extension's panel (`browserApi`); null outside the panel. */
  browser: null as ReturnType<typeof browserApi> | null,
  /** The site that frames this app page, if one does (`canopy.host.available`). */
  host: hostApi,
  read(model: string, opts: Omit<ReadRequest, 'model'> = {}): Promise<unknown> {
    return ask((id) => ({ channel: CHANNEL, type: 'read', id, request: { model, params: opts.params, path: opts.path } }))
  },
  refresh() {
    toHost({ channel: CHANNEL, type: 'refresh' })
  },
  navigate(path: string) {
    if (typeof path === 'string' && path) toHost({ channel: CHANNEL, type: 'navigate', path })
  },
  /** An https address in a new tab (from a click), or, on an app page, another page of the app by slug
   * (`{newTab: true}` for a tab). Resolves once canopy opened it; rejects with the reason. */
  open(target: string, params: Record<string, unknown> = {}, options: { newTab?: boolean } = {}): Promise<unknown> {
    if (/^[a-z][a-z0-9+.-]*:/i.test(String(target ?? ''))) {
      return ask((id) => ({ channel: CHANNEL, type: 'open-url', id, url: String(target) }))
    }
    if (!currentApp) return Promise.reject(new Error('canopy.open(page) works on a workspace app\'s page; give an https address otherwise'))
    currentApp.go(target, params, options)
    return Promise.resolve(null)
  },
  /** `canopy.open(url)` for an https address, by a name that says so. */
  openExternal(url: string): Promise<unknown> {
    return ask((id) => ({ channel: CHANNEL, type: 'open-url', id, url: String(url ?? '') }))
  },
  /** Copy text to the viewer's clipboard, from a click. */
  clipboard: {
    write(text: string): Promise<unknown> {
      return ask((id) => ({ channel: CHANNEL, type: 'clipboard', id, text: String(text ?? '') }))
    },
  },
  /** A PDF's text and where it sits, read in this frame: nothing is sent anywhere (./pdf.ts). */
  pdf: {
    text: (data: ArrayBuffer | Uint8Array, options: { password?: string } = {}) => pdfText(data, options),
  },
  /** canopy's AI model, for a member page of an app that declares `ai` (docs/architecture/app-ai.md). */
  ai: {
    complete(request: AiRequest): Promise<AiAnswer> {
      return ask((id) => ({ channel: CHANNEL, type: 'app', id, request: { op: 'ai', request } })) as Promise<AiAnswer>
    },
  },
  /** Save a file (text, an ArrayBuffer, a Uint8Array or a Blob), from a click. Resolves {name}. */
  download(name: string, mime: string, data: unknown): Promise<unknown> {
    return ask((id) => ({ channel: CHANNEL, type: 'download', id, name, mime, data }))
  },
  /** Give an agent a task the view declares; resolves with its result (see the guide). */
  runAgentTask(request: Record<string, unknown> & { onStatus?: (task: AgentTaskStatus) => void }): Promise<unknown> {
    const { onStatus, ...rest } = request ?? {}
    let asked = 0
    return ask((id) => {
      asked = id
      if (typeof onStatus === 'function') statusListeners.set(id, onStatus)
      return { channel: CHANNEL, type: 'agent-task', id, request: rest }
    }).finally(() => statusListeners.delete(asked))
  },
  /** The viewer lends an agent their own Google account for up to an hour, from this page:
   * canopy asks them in its own dialog. Resolves {ok, account, until} or rejects. */
  googleAccess: {
    start(request: { agent: string; account?: string; services?: string[]; minutes?: number; purpose?: string }) {
      return ask((id) => ({ channel: CHANNEL, type: 'google-access', id, request: { ...request, action: 'start' } }))
    },
    /** End it now (and any standing connection of that account to that agent). */
    end(request: { agent: string; account?: string }) {
      return ask((id) => ({ channel: CHANNEL, type: 'google-access', id, request: { ...request, action: 'end' } }))
    },
  },
  /** The viewer connects an account of their own and lends it to an agent: the page leaves for
   * the provider and canopy's connection page, and comes back. Ends it, and reads how it went. */
  connections: {
    connect(request: { agent: string; provider: string; minutes?: number; ownerTurnsOnly?: boolean }) {
      return ask((id) => ({ channel: CHANNEL, type: 'connections', id, request: { ...request, action: 'connect' } }))
    },
    disconnect(request: { id: string; agent: string }) {
      return ask((id) => ({ channel: CHANNEL, type: 'connections', id, request: { ...request, action: 'disconnect' } }))
    },
    outcome() {
      return ask((id) => ({ channel: CHANNEL, type: 'connections', id, request: { action: 'outcome' } }))
    },
  },
  /** Call a connected account the view declares (`connections`), through canopy: resolves {status, body}
   * or rejects with a sentence (`e.message`; `e.error`, and `e.connect_url` when connecting would fix it).
   * A write needs a real click on the page; a read does not. */
  mode: modeApi,
  google: googleApi,
  connection: {
    request(req: { provider: string; method: string; path: string; query?: Record<string, unknown>; body?: unknown; as?: 'viewer' | 'shared'; agent?: string; allowDuplicates?: boolean; allow_duplicates?: boolean }) {
      return ask((id) => ({ channel: CHANNEL, type: 'connection-call', id, request: req }))
    },
    /** What this canopy can do for a call, to feature-check: `allow_duplicates`, `gesture_leases`. */
    capabilities: [...CONNECTION_CAPABILITIES] as string[],
    /** Open this click's window first, to read and dedup before writing: {expires_at, hard_limit_at, writes}. */
    begin() {
      return ask((id) => ({ channel: CHANNEL, type: 'connection-begin', id }))
    },
  },
  /** The view's project's tasks: a status move the view declares (`task_actions`), as the viewer, from a click.
   * Resolves with the task as it now is, or rejects with a sentence. */
  tasks: {
    act(key: string, action: string) {
      return ask((id) => ({ channel: CHANNEL, type: 'task-action', id, request: { key, action } }))
    },
  },
  /** canopy's panel, beside a view on its own page (see the guide): tell the agent what is
   * on screen, offer it actions, or ask it something from a button. */
  page: {
    /** What the view shows now, as plain JSON (replaces the last). The agent reads it. */
    setState(state: Record<string, unknown>) {
      toHost({ channel: CHANNEL, type: 'page-state', state })
    },
    /** Offer the agent an action. `run(args)` runs here, as the viewer; throw to refuse,
     * return JSON to answer. Give `parameters` (JSON-Schema) or the agent cannot call it. */
    registerAction(name: string, run: (args: Record<string, unknown>) => unknown,
                   options: { description?: string; parameters?: Record<string, unknown> } = {}) {
      if (typeof run !== 'function') throw new Error('registerAction(name, run, options): run must be a function')
      pageActions.set(name, run)
      toHost({ channel: CHANNEL, type: 'page-action-register', spec: { name, ...options } })
    },
    unregisterAction(name: string) {
      pageActions.delete(name)
      toHost({ channel: CHANNEL, type: 'page-action-unregister', name })
    },
    /** Replace this app page's URL parameters (the address bar, a reload, a copied link), with no reload and
     * no new frame. `app.params` follows. Resolves the params as written. */
    setParams(params: Record<string, unknown>): Promise<unknown> {
      const p = strings(params)
      return ask((id) => ({ channel: CHANNEL, type: 'page-params', id, params: p })).then((written) => {
        if (currentApp) currentApp.params = written as Record<string, string>
        return written
      })
    },
    /** Open the panel with this question, from a click on the view. */
    ask(text: string) {
      if (typeof text === 'string' && text.trim()) toHost({ channel: CHANNEL, type: 'page-ask', text })
    },
  },
  /** Re-read a task this view started: its status, error and, once done, result. */
  agentTask(id: string): Promise<AgentTaskStatus> {
    return ask((n) => ({ channel: CHANNEL, type: 'agent-task-read', id: n, taskId: id })) as Promise<AgentTaskStatus>
  },
}

/** Handlers a page registered with `canopy.browser.on(event, handler)`, by event. */
const browserHandlers = new Map<string, Set<(data: unknown) => void>>()



/**
 * `canopy.browser`: the tab beside the browser extension's panel, for an app page whose
 * manifest declares it. Null everywhere else. Every call is checked again by the canopy
 * page against the declaration and the tab's URL; what is here only shapes the asking.
 */
function browserApi(info: BrowserInfo) {
  // A refusal's protocol code (`no_adapter`, `timeout`, …) is `e.code` on what rejects.
  const call = (request: Record<string, unknown>) =>
    ask((id) => ({ channel: CHANNEL, type: 'browser', id, request } as FrameMessage)).catch((e: Error & { error?: string; code?: string }) => {
      if (e.error) e.code = e.error
      throw e
    })
  return {
    adapter: info.adapter,
    capabilities: [...info.capabilities],
    /** The capabilities that change the page: call one straight from a click, or it rejects `needs_click`. */
    acts: [...(info.acts ?? [])],
    events: [...info.events],
    /** `{tab: {url, title}}` while the tab in front matches this page, else null. */
    context: () => call({ op: 'context' }) as Promise<{ tab: { url: string; title: string } } | null>,
    /** Ask the tab's adapter for a declared capability: resolves its result, or rejects (`e.code`). An act needs a click. */
    request: (capability: string, args: Record<string, unknown> = {}) => call({ op: 'request', capability, args }),
    /** Hear a declared adapter event (or `context`, when the tab changes). Returns an unsubscribe. */
    on(event: string, handler: (data: unknown) => void) {
      if (typeof handler !== 'function') throw new Error('canopy.browser.on(event, handler): handler must be a function')
      if (event !== 'context' && !info.events.includes(event)) throw new Error(`this page does not declare the browser event "${event}"`)
      const set = browserHandlers.get(event) ?? new Set()
      set.add(handler)
      browserHandlers.set(event, set)
      return () => set.delete(handler)
    },
    /** Open an https URL in a new tab, from a click on the page. */
    open: (url: string) => call({ op: 'open', url }) as Promise<null>,
  }
}

/** The `app` prop of a workspace app's page: its context plus the only calls it
 * can make, each a message the page answers by the app's own rules. */
function appApi(ctx: AppContext): AppApi {
  const call = (request: AppOp) => ask((id) => ({ channel: CHANNEL, type: 'app', id, request }))
  const model = ctx.dataModel as Record<string, { label?: string; fields?: Record<string, FieldSpec> }>
  const field = (collection: string, name: string): FieldSpec | undefined => model[collection]?.fields?.[name]
  return {
    ...ctx,
    query: (collection, opts = {}) => call({ op: 'query', collection, ...opts }) as Promise<Rows>,
    act: (action, opts = {}) => call({ op: 'act', action, ...opts }) as Promise<Record<string, unknown>>,
    bulk: (action, opts) => call({ op: 'bulk', action, ...opts }) as Promise<{ done: number[]; failed: { id: number; error: string }[] }>,
    createMany: (action, inputs, params) => call({ op: 'create_many', action, inputs, params }) as Promise<Record<string, unknown>[]>,
    link: (link, record) => call({ op: 'link', link, record }) as Promise<{ url: string; days: number }>,
    history: (record) => call({ op: 'history', record }) as Promise<Record<string, unknown>[]>,
    async upload(collection, name, file) {
      const bytes = await file.arrayBuffer()
      return call({ op: 'upload', collection, field: name, name: file.name, type: file.type, bytes }) as Promise<{ id: number; name: string }>
    },
    openFile: (id) => void call({ op: 'open_file', id }),
    go(page, params = {}, options = {}) {
      toHost({ channel: CHANNEL, type: 'go', page, params: strings(params), ...(options?.newTab ? { newTab: true } : {}) })
    },
    refresh: canopy.refresh,
    field,
    fieldLabel: (collection, name) => field(collection, name)?.label ?? name,
    options(collection, name) {
      const f = field(collection, name)
      const hidden = new Set(f?.hidden_options ?? [])
      return (f?.options ?? []).filter((o) => !hidden.has(o)).map((o) => ({ value: o, label: f?.option_labels?.[o] ?? o }))
    },
    optionLabel: (collection, name, value) => field(collection, name)?.option_labels?.[String(value)] ?? String(value ?? ''),
    tasks: {
      declared: (ctx.dataModel as { _tasks?: AppApi['tasks']['declared'] })._tasks ?? null,
      query: (filters: AppTaskFilters = {}) => call({ op: 'tasks_query', filters }) as Promise<Rows>,
      act: (name, opts = {}) => call({ op: 'tasks_act', name, ...opts }) as Promise<Record<string, unknown>>,
    },
  }
}

const fault = (e: unknown) => toHost({ channel: CHANNEL, type: 'fault', ...faultOf(e) })
/** The page can't go on, or a handler of its own threw: say so on the page, and count it. */
function failed(e: unknown) {
  toHost({ channel: CHANNEL, type: 'error', message: e instanceof Error ? e.message : String(e) })
  fault(e)
}
// What nothing caught (a click handler, a read nobody waited for) is counted; the page goes on, so nothing is drawn.
window.addEventListener('error', (ev) => { if (isPages(ev.error)) fault(ev.error) })
window.addEventListener('unhandledrejection', (ev) => { if (isPagesRejection(ev.reason)) fault(ev.reason) })

class Boundary extends Component<{ children: ReactNode; resetKey: unknown }, { error: Error | null }> {
  state = { error: null as Error | null }
  static getDerivedStateFromError(error: Error) {
    return { error }
  }
  componentDidCatch(error: Error) {
    failed(error)
  }
  componentDidUpdate(prev: { resetKey: unknown }) {
    if (prev.resetKey !== this.props.resetKey && this.state.error) this.setState({ error: null })
  }
  render() {
    if (this.state.error) return <Failure title="This view crashed" message={this.state.error.message} />
    return this.props.children
  }
}

function Failure({ title, message }: { title: string; message: string }) {
  return (
    <div className="rounded-lg border border-destructive/40 bg-destructive/10 p-4 text-sm">
      <div className="font-semibold text-destructive">{title}</div>
      <pre className="mt-2 whitespace-pre-wrap font-mono text-xs text-foreground">{message}</pre>
    </div>
  )
}

const quietData = (data: Record<string, unknown> | undefined) => {
  Object.values(data ?? {}).forEach(quietRows)
  return data ?? {}
}

type State =
  | { kind: 'waiting' }
  | { kind: 'failed'; message: string }
  | { kind: 'ready'; View: ViewComponent; data: Record<string, unknown>; scope: ViewScope; code: string; api: AppApi | null }

function App() {
  const [state, setState] = useState<State>({ kind: 'waiting' })

  useEffect(() => {
    function onMessage(ev: MessageEvent) {
      if (ev.source !== window.parent || !ORIGINS.includes(ev.origin)) return
      if (parentOrigin && ev.origin !== parentOrigin) return
      parentOrigin = ev.origin
      const msg = ev.data as HostMessage
      if (!isMessage(msg)) return
      if (msg.type === 'render') {
        document.documentElement.classList.toggle('dark', msg.theme === 'dark')
        browserHandlers.clear()
        canopy.browser = msg.browser ? browserApi(msg.browser) : null
        hostNow = msg.host ? { events: [...(msg.host.events ?? [])] } : null
        modeNow = msg.mode ?? { current: 'server', available: ['server'] }
        catalogue = msg.google ?? {}
        try {
          sharedCode = msg.shared ?? ''
          const View = compile(msg.code, 'View', sharedCode)
          const api = msg.app ? appApi(msg.app) : null
          currentApp = api
          setState({ kind: 'ready', View, data: quietData(msg.data), scope: msg.scope, code: msg.code, api })
        } catch (e) {
          failed(e)
          setState({ kind: 'failed', message: e instanceof Error ? e.message : String(e) })
        }
      } else if (msg.type === 'data') {
        setState((s) => (s.kind === 'ready' ? { ...s, data: quietData(msg.data) } : s))
      } else if (msg.type === 'agent-task-status') {
        try {
          statusListeners.get(msg.id)?.(msg.task)
        } catch (e) {
          failed(e)
        }
      } else if (msg.type === 'mode') {
        modeNow = msg.mode
        for (const handler of modeHandlers) {
          try {
            handler({ ...modeNow, available: [...modeNow.available] })
          } catch (e) {
            failed(e)
          }
        }
      } else if (msg.type === 'browser-event') {
        for (const handler of browserHandlers.get(msg.event) ?? []) {
          try {
            handler(msg.data)
          } catch (e) {
            failed(e)
          }
        }
      } else if (msg.type === 'page-action') {
        void runPageAction(msg.id, msg.name, msg.args)
      } else if (msg.type === 'read-result') {
        const waiter = pending.get(msg.id)
        if (!waiter) return
        pending.delete(msg.id)
        if (msg.ok) waiter.resolve(quietRows(msg.data))
        else waiter.reject(frameRejection(msg))
      }
    }
    window.addEventListener('message', onMessage)
    toHost({ channel: CHANNEL, type: 'ready' })
    return () => window.removeEventListener('message', onMessage)
  }, [])

  if (state.kind === 'waiting') return null
  if (state.kind === 'failed') return <Failure title="This view could not be compiled" message={state.message} />
  const { View, data, scope, code, api } = state
  return (
    <NavigateContext.Provider value={canopy.navigate}>
      <Boundary resetKey={`${sharedCode}\n${code}`}>
        <AppKitContext.Provider value={api}>
          <View data={data} scope={scope} canopy={canopy} app={api ?? undefined} />
        </AppKitContext.Provider>
      </Boundary>
    </NavigateContext.Provider>
  )
}

// A plain <a href> in the view leaves through the page, like `Link` does: the
// frame cannot (and must not) navigate canopy itself.
document.addEventListener('click', (ev) => {
  const a = (ev.target as Element | null)?.closest?.('a[href]') as HTMLAnchorElement | null
  if (!a || ev.defaultPrevented) return
  const href = a.getAttribute('href') || ''
  if (href.startsWith('blob:') || href.startsWith('data:') || href.startsWith('#') || a.hasAttribute('download')) return
  ev.preventDefault()
  canopy.navigate(href)
})

// A pointerdown or keydown: the page believes it only if it sees a live click on this frame (gestures.ts),
// so a drag's drop can still write. At most one message every quarter second.
let lastGesture = 0
const gesture = () => {
  const t = Date.now()
  if (t - lastGesture < 250) return
  lastGesture = t
  toHost({ channel: CHANNEL, type: 'gesture' })
}
document.addEventListener('pointerdown', gesture, { capture: true, passive: true })
document.addEventListener('keydown', gesture, { capture: true, passive: true })

const root = document.getElementById('dv-root')
if (window.self === window.top || !root) {
  document.body.textContent = 'This page only runs inside canopy.'
} else {
  // Tell the page our height whenever it changes. Two triggers, because neither
  // alone is enough: Chrome does not run rendering — and so never delivers a
  // ResizeObserver callback — in a cross-origin frame that is off-screen (a view
  // below the fold on a project page stayed clipped at its first height), while
  // a MutationObserver is a microtask and always runs. The ResizeObserver still
  // catches growth with no DOM change (an image or a font arriving).
  let last = -1
  const report = () => {
    const height = Math.ceil(root.getBoundingClientRect().height)
    if (height === last) return
    last = height
    toHost({ channel: CHANNEL, type: 'resize', height })
  }
  new ResizeObserver(report).observe(root)
  new MutationObserver(report).observe(root, { childList: true, subtree: true, characterData: true, attributes: true })
  createRoot(root).render(<App />)
}

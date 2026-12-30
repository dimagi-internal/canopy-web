/**
 * A screen's calls to a connected account (Salesforce, the viewer's Google Drive), made through canopy-web.
 *
 * A view's code runs in a sandboxed frame with no network, and is not trusted. It
 * asks `canopy.connection.request(...)`; the frame posts it to the page around it,
 * which holds the session and makes the call (`POST /api/connections/{provider}/request`,
 * apps/connections). So:
 *
 * - A WRITE needs a click, and the page decides that from its OWN
 *   `navigator.userActivation.isActive`, read synchronously when the message
 *   arrives (it is transient, so before any await). A click inside the frame
 *   activates this page too; script cannot set it. The frame's message has no click
 *   field at all, and anything in it claiming one is ignored. No such API: fail closed.
 * - A drag's drop, or a write after an awaited dialog, comes after the click's activation has
 *   ended: a gesture the page believed on this frame in the last minute (`gestures.ts`) opens a
 *   lease in its place, once.
 * - One click opens one lease ("operation"): up to 10 minutes and 500 writes within what
 *   the screen declared. It ends 120 seconds after its last write, or when it is used up
 *   or the screen changes. The server says how far each one goes (a screen that only changes Drive
 *   labels gets the hour of Google access the viewer granted), and this keeps to what it said. A write with neither a live lease nor a click is refused here,
 *   with no request. `canopy.connection.begin()` opens it without writing yet.
 * - Calls wait their turn in one first-come queue for the page, at most 8 at once across
 *   its frames: a dashboard's load outnumbers what the server takes from one person.
 *   A write's lease is checked when its turn comes, not when it joined.
 * - The same GET asked again within `READ_REUSE_MS` gets the answer the last one got (and one in flight is
 *   shared), unless it comes with a click on the screen: a screen that re-reads on a timer reaches the
 *   provider at most that often. A write through this screen forgets every answer kept.
 * - A line the screen did not declare is refused here as well, as a courtesy. This is
 *   a declared-line match and nothing more: the server is the authority (allowlist,
 *   revision, whose connection), and refuses in a sentence the frame is shown as is.
 *   A query's next page (`GET query/<locator>`) is covered by `GET query`. `allowDuplicates: true` on a
 *   create or update asks Salesforce to save past its duplicate rules ("Create anyway"); the server sends
 *   its own header for it, and refuses it on any other call. A composite call
 *   (`composite/batch`, `composite/sobjects`) is never declared: the server checks each call in
 *   it, so here it only decides whether it needs a lease, and spends one write per write in it.
 *
 * Free of React and of the network (the client is passed in): connectionCalls.test.ts.
 */
import { ApiError } from '@/api/problem'
import { withCredential, type CredentialSource } from '@/connections/credentialSource'

export type Surface =
  | { kind: 'view'; id: number; version: number }
  | { kind: 'app'; workspace: string; key: string }

export interface DeclaredLine {
  method: string
  path: string
}
export interface DeclaredConnection {
  provider?: string
  as?: string
  agent?: string
  reads?: readonly DeclaredLine[]
  writes?: readonly DeclaredLine[]
}

export interface CallBody {
  method: string
  path: string
  query?: Record<string, string | string[]>
  body?: unknown
  surface: Surface
  as: 'viewer' | 'shared'
  agent?: string
  operation_id?: string
  /** "Create anyway": save one Salesforce record past the org's duplicate rules (the server allows it only there). */
  allow_duplicates?: boolean
  /** Added here, never by the frame (`connections/credentialSource.ts::withCredential`): the extension's access
   * token for this call, what it sent beside it (opaque, for the provider's own check), or why it had none. */
  browser_token?: string
  browser_extra?: Record<string, string>
  browser_signin?: 'signed_out' | 'not_configured'
}
export interface CallResult {
  status: number
  body?: unknown
  text?: string | null
  /** Salesforce's `Sforce-Limit-Info` (`api-usage=18/15000`), when it sent one. */
  limits?: string | null
}
export interface LeaseWindow {
  expires_at: string
  hard_limit_at: string
  writes: readonly { provider: string; method: string; path: string }[]
  /** How far this click goes (the server's): 500 writes, 120 s idle, 10 min; longer on a screen that only
   * changes Drive labels. Absent from an older server: the ordinary click. */
  max_writes?: number
  idle_seconds?: number
  hard_limit_seconds?: number
}
export interface Operation extends LeaseWindow {
  operation_id: string
}

export interface ConnectionClient {
  request(provider: string, body: CallBody, signal?: AbortSignal): Promise<CallResult>
  openOperation(surface: Surface, signal?: AbortSignal): Promise<Operation>
}

/** What the screen is, read fresh on each call. */
export interface CallContext {
  /** Null: a preview with no saved version, which has no revision to check against. */
  surface: Surface | null
  /** The screen's `connections`. Undefined: not known here (an app's), and the server decides. */
  declared: readonly DeclaredConnection[] | undefined
  /** False on every surface but a signed-in member's. */
  canConnect: boolean
  /** An app draft's test copy: it calls nothing real, only `samples`. */
  draft?: boolean
  /** What answers a test copy's calls instead of canopy-web (`workspaceApps/sampleAnswers.ts`). */
  samples?: ConnectionClient
}

/** How long the same GET is answered from the last one's answer (see the header). */
export const READ_REUSE_MS = 30_000
/** The most answers kept per screen. */
const READ_REUSE_MAX = 100

const METHODS = new Set(['GET', 'POST', 'PATCH', 'DELETE'])
/** A lease covers at most this many writes (the server's bound). */
const MAX_WRITES = 500
/** A lease ends this long after its last write... (the server's `OPERATION_SECONDS`) */
const LEASE_IDLE_MS = 120_000
/** ...and this long after its click, whatever is written (`OPERATION_HARD_LIMIT_SECONDS`). */
const LEASE_HARD_LIMIT_MS = 600_000
/** Calls going at once from one page, under the server's 10 per person. */
export const MAX_IN_FLIGHT = 8
/** How long a call may wait for its turn. */
export const QUEUE_WAIT_MS = 60_000
export const QUEUE_GAVE_UP = 'This page has too many calls waiting, and this one waited a minute. Try again in a moment.'

/**
 * Was there a click on THIS screen just now? The page is activated by a click in any frame
 * (or on canopy itself), so activation alone could be spent by a sibling view or a timer. Also
 * require that this page has focus and that the focused element is this screen's iframe.
 */
export function pageClickedFrame(
  frame: Element | null,
  env: {
    nav?: { userActivation?: { isActive?: boolean } }
    doc?: { hasFocus(): boolean; activeElement: Element | null | unknown }
  } = {
    nav: typeof navigator === 'undefined' ? undefined : navigator,
    doc: typeof document === 'undefined' ? undefined : document,
  },
): boolean {
  if (!frame || !env.doc) return false
  return env.nav?.userActivation?.isActive === true && env.doc.hasFocus() && env.doc.activeElement === frame
}

export const NEEDS_CLICK = 'This needs a click.'

export const matches = (line: DeclaredLine, method: string, path: string) => {
  if (line.method !== method) return false
  const want = String(line.path).split('/')
  // A query's next page is covered by the query (the server's `Rule.declared_as`).
  const got = method === 'GET' && /^query\/[^/]+$/.test(path) ? ['query'] : path.split('/')
  // `*:verb` stands for one segment ending in Google's custom method (`sheets/*/values/*:append`).
  return want.length === got.length && want.every((w, i) => w === '*' || w === got[i] ||
    (w.startsWith('*:') && got[i].length > w.length - 1 && got[i].endsWith(w.slice(1))))
}

const COMPOSITE = /^composite\/(batch|sobjects)(\/[^/]+)?$/

/**
 * For a composite call, how many writes it holds (0: it is a read); null for any other call.
 * A batch's call is a write unless it is a GET; a collection's every record is one. The server counts
 * the same way and has the last word.
 */
export function compositeWrites(method: string, path: string, body: unknown, query: unknown): number | null {
  if (!COMPOSITE.test(path)) return null
  if (method === 'GET') return 0
  const b = (body ?? {}) as { batchRequests?: unknown; records?: unknown }
  if (path === 'composite/batch') {
    const subs = Array.isArray(b.batchRequests) ? b.batchRequests : []
    return subs.filter((r) => String((r as { method?: unknown })?.method ?? '').toUpperCase() !== 'GET').length
  }
  if (method === 'DELETE') {
    const ids = (query as { ids?: unknown } | null)?.ids
    return typeof ids === 'string' ? ids.split(',').length : 1
  }
  return Array.isArray(b.records) ? Math.max(b.records.length, 1) : 1
}

/**
 * Time is measured from this browser's clock, from when the answer came, never against the server's
 * `expires_at`: the two clocks can differ by anything, and the server has the last word on each write.
 */
interface Lease {
  key: string
  id: string
  opened: number
  lastWrite: number
  used: number
  window: LeaseWindow
}

interface Waiting {
  owner: object
  go: () => void
  fail: (e: Error) => void
  timer: ReturnType<typeof setTimeout>
}

/** One first-come line for a page's calls. Each frame's `ConnectionCalls` joins the same one. */
export class CallQueue {
  private waiting: Waiting[] = []
  private flying = new Map<symbol, object>()

  /** Run `start` when a place is free, or reject with a sentence after `QUEUE_WAIT_MS`. */
  run<T>(owner: object, start: () => Promise<T>): Promise<T> {
    return new Promise<T>((resolve, reject) => {
      const go = () => {
        const place = Symbol('place')
        this.flying.set(place, owner)
        const leave = () => {
          if (this.flying.delete(place)) this.next()
        }
        let started: Promise<T>
        try {
          started = start()
        } catch (e) {
          started = Promise.reject(e)
        }
        started.then(resolve, reject).finally(leave)
      }
      if (this.flying.size < MAX_IN_FLIGHT && !this.waiting.length) return go()
      const item: Waiting = {
        owner, go, fail: reject,
        timer: setTimeout(() => {
          this.waiting = this.waiting.filter((w) => w !== item)
          reject(new Error(QUEUE_GAVE_UP))
        }, QUEUE_WAIT_MS),
      }
      this.waiting.push(item)
    })
  }

  private next(): void {
    while (this.flying.size < MAX_IN_FLIGHT && this.waiting.length) {
      const item = this.waiting.shift()!
      clearTimeout(item.timer)
      item.go()
    }
  }

  /** This screen is going away: what it has waiting is refused, and what it has going gives up its place. */
  drop(owner: object): void {
    const mine = this.waiting.filter((w) => w.owner === owner)
    this.waiting = this.waiting.filter((w) => w.owner !== owner)
    for (const item of mine) {
      clearTimeout(item.timer)
      item.fail(new Error('This screen closed.'))
    }
    for (const [place, who] of this.flying) if (who === owner) this.flying.delete(place)
    this.next()
  }
}

/** The page's own line: everything in this document shares it. */
const pageQueue = new CallQueue()

const surfaceKey = (s: Surface) => (s.kind === 'view' ? `view:${s.id}:${s.version}` : `app:${s.workspace}:${s.key}`)

export interface CallOptions {
  /** A click on this screen, judged by the PAGE (`pageClickedFrame`). Read at message receipt; absent means no click. */
  isActive?: () => boolean | undefined
  /** No live click: a gesture the page believed lately (`gestures.ts`), spent if it says yes. One lease per gesture. */
  recentGesture?: () => boolean
  now?: () => number
  /** The page's line unless a test brings its own. */
  queue?: CallQueue
  /** How the viewer's own account is reached (`connections/credentialSource.ts`); none: canopy-web's path. */
  credentials?: CredentialSource
}

export class ConnectionCalls {
  private lease: Lease | null = null
  private reads = new Map<string, { at: number; answer: Promise<CallResult> }>()
  private opening: { key: string; promise: Promise<Lease> } | null = null
  private inflight = new Set<AbortController>()
  private client: ConnectionClient
  private context: () => CallContext
  private isActive: () => boolean | undefined
  private recentGesture: () => boolean
  private now: () => number
  private credentials: CredentialSource | null
  readonly queue: CallQueue

  constructor(client: ConnectionClient, context: () => CallContext, opts: CallOptions = {}) {
    this.client = client
    this.context = context
    this.isActive = opts.isActive ?? (() => false)
    this.recentGesture = opts.recentGesture ?? (() => false)
    this.now = opts.now ?? Date.now
    this.queue = opts.queue ?? pageQueue
    this.credentials = opts.credentials ?? null
  }

  /**
   * Answer one call from the frame. Everything up to the first await runs inside
   * the message event, which is where a click is still live.
   */
  handle(request: unknown): Promise<CallResult> {
    try {
      return this.start(request)
    } catch (e) {
      return Promise.reject(e)
    }
  }

  /**
   * `canopy.connection.begin()`: this click's lease, opened before any write, so a screen can read and
   * dedup first and still write on it. The frame gets its limits, never its id. Like a write, it runs up
   * to its first await inside the message event, and a new click opens a new window.
   */
  begin(): Promise<LeaseWindow> {
    try {
      const clicked = this.isActive() === true // before anything else: it is transient
      const surface = this.usableSurface()
      if (!clicked && !this.recentGesture()) throw new Error(NEEDS_CLICK)
      const key = surfaceKey(surface)
      const opening = this.opening?.key === key ? this.opening.promise : this.open(surface, key)
      return opening.then((l) => l.window)
    } catch (e) {
      return Promise.reject(e)
    }
  }

  /** Whether this surface may call at all: the same answer for a call and for `begin`. */
  private usableSurface(): Surface {
    const ctx = this.context()
    if (ctx.draft && !ctx.samples) throw new Error("A draft can't use connections. Publish it first.")
    if (!ctx.canConnect) throw new Error("A public page can't use connections.")
    if (!ctx.surface) throw new Error('Save this view to use connections.')
    return ctx.surface
  }

  private start(request: unknown): Promise<CallResult> {
    const clicked = this.isActive() === true // before anything else: it is transient
    const surface = this.usableSurface()
    const ctx = this.context()
    if (!request || typeof request !== 'object' || Array.isArray(request)) throw new Error('connection.request takes an object.')
    // Only these fields; whatever else the frame's message carried (a claimed click, an
    // operation of its own making) is dropped here, never forwarded.
    const r = request as Record<string, unknown>
    const provider = typeof r.provider === 'string' ? r.provider : ''
    const method = typeof r.method === 'string' ? r.method.toUpperCase() : ''
    const path = typeof r.path === 'string' ? r.path : ''
    if (!provider) throw new Error('connection.request needs a provider.')
    if (!METHODS.has(method)) throw new Error('connection.request needs a method: GET, POST, PATCH or DELETE.')
    if (!path) throw new Error('connection.request needs a path.')
    if (r.query != null && (typeof r.query !== 'object' || Array.isArray(r.query))) throw new Error('query must be an object.')
    const as = r.as === 'shared' ? 'shared' : 'viewer'
    const agent = typeof r.agent === 'string' && r.agent ? r.agent : undefined

    const composite = compositeWrites(method, path, r.body, r.query)
    let isRead = true
    if (composite !== null) {
      isRead = composite === 0
    } else if (ctx.declared) {
      const entry = ctx.declared.find((e) => e.provider === provider && (e.as ?? 'viewer') === as && (as === 'viewer' || e.agent === agent))
      const read = !!entry?.reads?.some((l) => matches(l, method, path))
      const write = !read && !!entry?.writes?.some((l) => matches(l, method, path))
      if (!read && !write) throw new Error("This screen didn't declare that call.")
      isRead = read
    } else {
      isRead = false // unknown here: treat anything but GET as a write
    }
    if (method === 'GET') isRead = true
    const writes = isRead ? 0 : Math.max(composite ?? 1, 1)

    const base: CallBody = {
      method, path, surface, as,
      ...(r.query != null ? { query: r.query as CallBody['query'] } : {}),
      ...(r.body !== undefined ? { body: r.body } : {}),
      ...(agent ? { agent } : {}),
      ...(r.allowDuplicates === true || r.allow_duplicates === true ? { allow_duplicates: true } : {}),
    }
    // A file's contents are never kept for the next ask: they can be large, and private.
    const content = provider === 'google' && /^files\/[^/]+\/content$/.test(path)
    if (isRead) return method === 'GET' && !content ? this.read(provider, base, clicked) : this.send(provider, base)
    this.reads.clear()

    const key = surfaceKey(surface)
    if (this.liveLease(key, writes)) return this.send(provider, base, key, writes)
    let opening = this.opening?.key === key ? this.opening.promise : null
    if (!opening) {
      if (!clicked && !this.recentGesture()) throw new Error(NEEDS_CLICK)
      opening = this.open(surface, key)
    }
    return opening.then(() => this.send(provider, base, key, writes))
  }

  /** A GET: the answer the same GET got within `READ_REUSE_MS` (or the one in flight), unless clicked. */
  private read(provider: string, body: CallBody, clicked: boolean): Promise<CallResult> {
    const key = JSON.stringify([provider, body])
    const t = this.now()
    const kept = this.reads.get(key)
    if (!clicked && kept && t - kept.at < READ_REUSE_MS) return kept.answer
    const answer = this.send(provider, body)
    this.reads.delete(key)
    this.reads.set(key, { at: t, answer })
    // A refusal is not kept: the next ask tries again.
    answer.catch(() => {
      if (this.reads.get(key)?.answer === answer) this.reads.delete(key)
    })
    while (this.reads.size > READ_REUSE_MAX) this.reads.delete(this.reads.keys().next().value as string)
    return answer
  }

  /** The live lease on this surface with room for `writes` more. */
  private liveLease(key: string, writes = 1): Lease | null {
    const l = this.lease
    const w = l?.window
    if (!l || !w || l.key !== key || l.used + writes > (w.max_writes ?? MAX_WRITES)) return null
    const t = this.now()
    const idle = w.idle_seconds ? w.idle_seconds * 1000 : LEASE_IDLE_MS
    const hard = w.hard_limit_seconds ? w.hard_limit_seconds * 1000 : LEASE_HARD_LIMIT_MS
    return t < l.lastWrite + idle && t < l.opened + hard ? l : null
  }

  private open(surface: Surface, key: string): Promise<Lease> {
    const ctl = new AbortController()
    this.inflight.add(ctl)
    const promise = (this.context().samples ?? this.client)
      .openOperation(surface, ctl.signal)
      .then((op) => {
        const at = this.now()
        const { expires_at, hard_limit_at, writes, max_writes, idle_seconds, hard_limit_seconds } = op
        const window: LeaseWindow = { expires_at, hard_limit_at, writes }
        if (max_writes) Object.assign(window, { max_writes, idle_seconds, hard_limit_seconds })
        const lease = { key, id: op.operation_id, opened: at, lastWrite: at, used: 0, window }
        this.lease = lease
        return lease
      })
      .catch((e) => {
        throw refusal(e)
      })
      .finally(() => {
        this.inflight.delete(ctl)
        if (this.opening?.promise === promise) this.opening = null
      })
    this.opening = { key, promise }
    return promise
  }

  /** `leaseKey`: this is a write on that surface, so it takes its turn and then needs a live lease. */
  private send(provider: string, body: CallBody, leaseKey?: string, writes = 1): Promise<CallResult> {
    return this.queue.run(this, () => {
      let lease: Lease | null = null
      if (leaseKey !== undefined) {
        lease = this.liveLease(leaseKey, writes)
        if (!lease) throw new Error(NEEDS_CLICK)
        lease.used += writes
        lease.lastWrite = this.now()
      }
      const ctl = new AbortController()
      this.inflight.add(ctl)
      const sent = lease ? { ...body, operation_id: lease.id } : body
      return this.withCredential(provider, sent, ctl.signal)
        .catch((e) => {
          if (lease && e instanceof ApiError && e.code === 'needs_operation' && this.lease === lease) this.lease = null
          throw refusal(e)
        })
        .finally(() => this.inflight.delete(ctl))
    })
  }

  /** The call, on the viewer's credential (`credentialSource.ts`). A browser token the provider no longer takes
   * (`session_ended`) is asked for fresh, once, and the call made again: only the extension can renew it. A page
   * behind the person's choice (`browser_not_chosen`: they switched to canopy-web elsewhere) reads it again and
   * makes the call once more on the way now chosen. */
  private async withCredential(provider: string, body: CallBody, signal: AbortSignal): Promise<CallResult> {
    // A test copy: the app's own made-up answers, never the viewer's credential or a request.
    const { samples } = this.context()
    if (samples) return samples.request(provider, body, signal)
    if (!this.credentials) return this.client.request(provider, body, signal)
    const opts = { as: body.as }
    const cred = await this.credentials.credentialFor(provider, opts)
    try {
      return await this.client.request(provider, withCredential(body, cred), signal)
    } catch (e) {
      if (cred.kind === 'browser' && e instanceof ApiError && e.code === 'browser_not_chosen' && this.credentials.refresh) {
        await this.credentials.refresh()
        const now = await this.credentials.credentialFor(provider, opts)
        if (now.kind === 'browser') throw e
        return this.client.request(provider, withCredential(body, now), signal)
      }
      if (!(cred.kind === 'browser' && cred.token && e instanceof ApiError && e.code === 'session_ended')) throw e
      const fresh = await this.credentials.credentialFor(provider, { ...opts, fresh: true })
      if (fresh.kind !== 'browser' || !fresh.token) throw e
      return this.client.request(provider, withCredential(body, fresh), signal)
    }
  }

  /** The screen is going away: abandon what is in flight and forget the lease. */
  closeAll(): void {
    for (const ctl of this.inflight) ctl.abort()
    this.inflight.clear()
    this.queue.drop(this)
    this.lease = null
    this.opening = null
    this.reads.clear()
  }
}

/** What a view's promise rejects with, past its sentence: the server's code, and where to connect. */
export class ConnectionRefusal extends Error {
  error?: string
  connect_url?: string
}

/** The members of a refusal that travel to the frame with its sentence. */
export function refusalMembers(e: unknown): { code?: string; connect_url?: string } {
  if (!(e instanceof ConnectionRefusal)) return {}
  return { ...(e.error ? { code: e.error } : {}), ...(e.connect_url ? { connect_url: e.connect_url } : {}) }
}

/** The error the frame is shown: the server's sentence, or a plain one for a bare 404. */
function refusal(e: unknown): Error {
  if (e instanceof ApiError) {
    const body = (e.body ?? {}) as { error?: unknown; connect_url?: unknown }
    if (e.status === 404 && !body.error) return new Error("This screen can't reach that.")
    const out = new ConnectionRefusal(e.message)
    if (typeof body.error === 'string') out.error = body.error
    if (typeof body.connect_url === 'string') out.connect_url = body.connect_url
    return out
  }
  return e instanceof Error ? e : new Error(String(e))
}

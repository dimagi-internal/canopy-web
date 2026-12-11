/**
 * The frame's side of the host bridge.
 *
 * Inside the iframe there are no cookies for the host, no way to call the
 * host's endpoints, and no way to read its DOM. Everything the frame needs from
 * the page it is embedded in — a token, the page's state, an action — arrives
 * over `postMessage`. This module is the only place that speaks it.
 *
 * **Origin validation is not optional here even though framing is already
 * gated.** The shell is served with `frame-ancestors`, so only a registered
 * origin can frame it — but that constrains who may *embed* the frame, not who
 * may *post to* it. Any window with a handle to this one can post; so a message
 * is accepted only from an origin the SERVER listed in `window.CANOPY_EMBED`.
 * The frame never trusts a list the host sent it, because the host is the party
 * being authenticated.
 *
 * The one message posted before any of that is known is `ready`, which carries
 * nothing. It goes to `'*'` because the frame cannot know its parent's origin
 * until the parent speaks, and "I exist" is not a secret. Everything after is
 * replied to `event.origin` — an origin already checked against the list.
 */

// The protocol's names come from the ONE module both ends share, as its header
// promises ("so the two cannot disagree about a field name"). This file used to
// redeclare them, which made that promise false: nothing stopped the frame's
// copy of `ActionSpec` or `SOURCE` drifting from the loader's. Type-only for
// ActionSpec, and the loader module has no dependencies, so importing it pulls
// nothing extra into the frame's bundle.
import {
  APP_EVENT,
  MAX_ASK_CHARS,
  SOURCE,
  isSessionId,
  type ActionSpec,
  type PanelSession,
  type SignOffState,
} from '../../packages/canopy-widget/src/protocol'

export type { ActionSpec, PanelSession }

export interface EmbedBootstrap {
  app: string
  /** Origins permitted to frame (and therefore to talk to) this frame. */
  origins: string[]
  /** `sign-off`: the frame is one site sign-off (`/embed/sign-off`), not the chat. */
  view?: string
  /** That sign-off's id, from the server's shell. */
  sign_off?: string
  /** `app`: the frame is one workspace app page (`/embed/app`): its workspace, app key and page. */
  workspace?: string
  app_key?: string
  page?: string
}

export interface HostInit {
  token: string
  /** When `token` expires, as the host's mint said ("" when it did not). */
  expiresAt?: string
  agent?: string
  metadata?: Record<string, unknown>
  actions: ActionSpec[]
  /** The host's theme, UNVALIDATED — `applyFrameTheme` checks it itself. */
  theme?: unknown
  /** Whether the host lets this panel expand (draw the control only then). */
  expandable?: boolean
  /** Whether it is expanded now. */
  expanded?: boolean
  /** Whether the host lets this docked rail snap into its page. */
  snappable?: boolean
  /** Whether it is snapped now. */
  snapped?: boolean
  /** An app page frame: the page's params, as the host gave them. */
  params?: Record<string, string>
  /** An app page frame: the host gave it a fixed height (fill it, scroll inside). */
  fill?: boolean
}

type Pending = { resolve: (v: never) => void; reject: (e: Error) => void }

export interface HostLink {
  /** Resolves when the host answers `ready` with a token. Rejects if the host
   *  says minting failed, so the UI can show why instead of spinning. */
  waitForInit(): Promise<HostInit>
  /** Ask the host to mint a fresh token — the frame cannot, having no cookies
   *  for the host's origin. This is what `canopy-client`'s `fetchToken` becomes.
   *  `grant: true` asks for an act-as-you permission with it: only once the person
   *  has sent a message in the panel (and until they press Stop). */
  requestToken(options?: { grant?: boolean }): Promise<{ token: string; expiresAt: string }>
  /** The host page's current state, as the host chose to expose it. */
  requestContext(): Promise<Record<string, unknown>>
  /** Run one of the host's registered actions. Rejects on refusal. */
  runAction(name: string, args?: Record<string, unknown>): Promise<unknown>
  /** What the host currently offers, with schemas; updates as it registers. */
  actions(): ActionSpec[]
  onActionsChanged(listener: (specs: ActionSpec[]) => void): () => void
  /** What the host page is currently SHOWING, as last pushed.
   *
   *  `null` means the host has never pushed — which is NOT the same as an empty
   *  view, and the difference matters: a host that does not speak state at all
   *  should leave the agent's page state untouched rather than declaring the
   *  user's screen blank. */
  pageState(): Record<string, unknown> | null
  onPageStateChanged(listener: (state: Record<string, unknown>) => void): () => void
  /** The host re-themed while the panel is up (its own light/dark toggle).
   *  The value is unvalidated, exactly as it arrived. */
  onThemeChanged(listener: (theme: unknown) => void): () => void
  /** The page asked the agent a question for the visitor (`widget.ask`). One
   *  that arrives before anything listens is held and handed to the first
   *  listener, so a question sent at panel boot is not lost. */
  onAsk(listener: (text: string) => void): () => void
  /** The page asked to open a conversation by id (`widget.openSession`). Held for
   *  the first listener, like `onAsk`. Only a well-formed session id gets here;
   *  whether the visitor may read it is canopy's to say, when the panel reads it. */
  onOpenSession(listener: (id: string) => void): () => void
  /** Tell the host which conversation is open now (`null`: none). Its id, where
   *  it began and whether it is private — never anything it said. Repeating the
   *  same report sends nothing. */
  reportSession(session: PanelSession | null): void
  /** Tell the host that a resource its page is showing has changed. */
  invalidate(resource: string): void
  /** Ask the host to close the panel (our own close button). */
  requestClose(): void
  /** A sign-off frame: the person decided (or it was already over). */
  reportSignOff(id: string, state: SignOffState): void
  /** An app page frame: the host changed the page's params (`handle.setParams`). */
  onParams(listener: (params: Record<string, string>) => void): () => void
  /** An app page frame: forward one host event to the parent — to the origin the server listed and the
   *  host spoke from, never `'*'`. False when the host has not spoken yet (nothing is sent). */
  emitAppEvent(event: { name: string; payload: unknown; page: string; appKey: string; workspace: string }): boolean
  /** Tell the host there is nothing here for this visitor: it removes the launcher. */
  reportUnavailable(): void
  /** Ask for a panel height, in the modes where the host owns it. */
  requestHeight(px: number): void
  /** Ask the host to expand (or collapse) the panel. The host answers with
   *  `display`, which is what `onDisplayChanged` reports — the button follows
   *  the answer, never the request. */
  requestExpand(expanded: boolean): void
  /** Whether the panel is expanded, as the host last said. */
  isExpanded(): boolean
  onDisplayChanged(listener: (expanded: boolean) => void): () => void
  /** Ask the host to snap the rail into its page (or float it back). Answered
   *  with `display`, which is what `onSnapChanged` reports. */
  requestSnap(snapped: boolean): void
  /** Whether the rail is snapped, as the host last said. */
  isSnapped(): boolean
  onSnapChanged(listener: (snapped: boolean) => void): () => void
  /** Stop listening. The frame normally lives as long as its document, so
   *  nothing in the app calls this — but a link that cannot be torn down
   *  cannot be tested in isolation either, and an untestable listener is how
   *  the cross-link id collision above went unnoticed. */
  dispose(): void
}

/** Page params as the page reads them: an object of strings (anything else dropped), at most 50. */
export function stringParams(value: unknown): Record<string, string> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return {}
  const out: Record<string, string> = {}
  for (const [k, v] of Object.entries(value as Record<string, unknown>).slice(0, 50)) {
    if (v == null || typeof v === 'object') continue
    out[k.slice(0, 100)] = String(v).slice(0, 2000)
  }
  return out
}

export function createHostLink(bootstrap: EmbedBootstrap): HostLink {
  const allowed = new Set(bootstrap.origins)
  const pending = new Map<string, Pending>()
  let seq = 0
  // Request ids are namespaced per LINK, not just per request. They were
  // `f1`, `f2`… which collide across two links on one page — and since every
  // link hears every message on this window, one reply then settled the
  // pending entry in ALL of them. Production has exactly one frame, so it
  // could not bite there; it surfaced as a reply resolving two promises in
  // tests, which is the same defect with a witness.
  const linkId = Math.random().toString(36).slice(2, 8)

  let initResolve: ((v: HostInit) => void) | null = null
  let initReject: ((e: Error) => void) | null = null
  const initPromise = new Promise<HostInit>((resolve, reject) => {
    initResolve = resolve
    initReject = reject
  })

  let actionSpecs: ActionSpec[] = []
  const actionListeners = new Set<(specs: ActionSpec[]) => void>()
  const askListeners = new Set<(text: string) => void>()
  let heldAsk: string | null = null
  const openListeners = new Set<(id: string) => void>()
  let heldOpen: string | null = null
  // The last report, so a re-render that reports the same thing stays quiet.
  // `undefined` until the first report, so the first `null` is still sent.
  let reported: string | undefined
  // `null` until the host speaks, deliberately distinct from `{}`: a host that
  // never pushes must not be read as one declaring an empty screen.
  let latestState: Record<string, unknown> | null = null
  const stateListeners = new Set<(state: Record<string, unknown>) => void>()
  const themeListeners = new Set<(theme: unknown) => void>()
  const displayListeners = new Set<(expanded: boolean) => void>()
  let expanded = false
  const snapListeners = new Set<(snapped: boolean) => void>()
  let snapped = false
  const paramListeners = new Set<(params: Record<string, string>) => void>()

  /** The parent's origin, learned from the first accepted message. Until then
   *  there is nothing to reply to — every outbound message except `ready` is a
   *  RESPONSE, so this is always set by the time one is sent. */
  let hostOrigin: string | null = null

  function send(message: Record<string, unknown>): void {
    if (!hostOrigin) return
    window.parent.postMessage({ source: SOURCE, ...message }, hostOrigin)
  }

  function nextId(): string {
    seq += 1
    return `${linkId}-${seq}`
  }

  function ask<T>(message: Record<string, unknown>): Promise<T> {
    const id = nextId()
    return new Promise<T>((resolve, reject) => {
      pending.set(id, { resolve: resolve as never, reject })
      if (!hostOrigin) {
        pending.delete(id)
        reject(new Error('the host has not spoken yet'))
        return
      }
      window.parent.postMessage({ source: SOURCE, ...message, id }, hostOrigin)
    })
  }

  function settle(id: string, kind: 'resolve' | 'reject', value: unknown): void {
    const entry = pending.get(id)
    if (!entry) return
    pending.delete(id)
    if (kind === 'resolve') entry.resolve(value as never)
    else entry.reject(value instanceof Error ? value : new Error(String(value)))
  }

  const onMessage = (event: MessageEvent) => {
    // The list comes from the SERVER (window.CANOPY_EMBED), never from a
    // message — the sender is the party being authenticated.
    if (!allowed.has(event.origin)) return
    const data = event.data as Record<string, unknown> | null
    if (!data || typeof data !== 'object' || data.source !== SOURCE) return
    // Only kinds the HOST sends. `ready`/`context-request`/… are ours; one
    // arriving here means something is replaying our own traffic at us.
    const type = data.type
    if (typeof type !== 'string') return

    if (hostOrigin === null) hostOrigin = event.origin

    switch (type) {
      case 'init':
        initResolve?.({
          token: String(data.token ?? ''),
          expiresAt: typeof data.expires_at === 'string' ? data.expires_at : '',
          agent: data.agent ? String(data.agent) : undefined,
          metadata: (data.metadata as Record<string, unknown> | undefined) ?? {},
          actions: Array.isArray(data.actions) ? (data.actions as ActionSpec[]) : [],
          theme: data.theme,
          expandable: data.expandable === true,
          expanded: data.expanded === true,
          snappable: data.snappable === true,
          snapped: data.snapped === true,
          // Only an app page frame's loader sends these; the chat's init keeps its shape.
          ...(data.params !== undefined ? { params: stringParams(data.params) } : {}),
          ...(data.fill === true ? { fill: true } : {}),
        })
        expanded = data.expanded === true
        snapped = data.snapped === true
        actionSpecs = Array.isArray(data.actions) ? (data.actions as ActionSpec[]) : []
        return
      case 'token':
        settle(String(data.id), 'resolve', {
          token: String(data.token ?? ''),
          // The host's mint response carries an expiry, but the frame does not
          // need it to be accurate: canopy-client refetches on 401 regardless,
          // and an unparseable value is treated as already-expired there. A far
          // future default would be the unsafe direction, so this is empty.
          expiresAt: String(data.expires_at ?? ''),
        })
        return
      case 'token-error':
        // `init` is the id the host uses for a failure during the handshake
        // itself, where there is no request to settle — surface it as the init
        // failing, so the UI can say why rather than spin.
        if (data.id === 'init') initReject?.(new Error(String(data.message ?? 'token failed')))
        else settle(String(data.id), 'reject', new Error(String(data.message ?? 'token failed')))
        return
      case 'context':
        settle(String(data.id), 'resolve', data.context ?? {})
        return
      case 'action-result':
        settle(String(data.id), 'resolve', data.result)
        return
      case 'action-error':
        settle(String(data.id), 'reject', new Error(String(data.message ?? 'action refused')))
        return
      case 'actions':
        actionSpecs = Array.isArray(data.actions) ? (data.actions as ActionSpec[]) : []
        actionListeners.forEach((l) => l(actionSpecs))
        return
      case 'state': {
        // A non-object is dropped rather than forwarded: the server would
        // refuse it anyway, and blanking a good view on a malformed push is
        // strictly worse than ignoring the push.
        const next = data.state
        if (!next || typeof next !== 'object' || Array.isArray(next)) return
        latestState = next as Record<string, unknown>
        stateListeners.forEach((l) => l(latestState as Record<string, unknown>))
        return
      }
      case 'display':
        expanded = data.expanded === true
        displayListeners.forEach((l) => l(expanded))
        // Absent from an older loader's `display`: leave it as it was.
        if (typeof data.snapped === 'boolean') {
          snapped = data.snapped
          snapListeners.forEach((l) => l(snapped))
        }
        return
      case 'theme':
        themeListeners.forEach((l) => l(data.theme))
        return
      case 'params': {
        const next = stringParams(data.params)
        paramListeners.forEach((l) => l(next))
        return
      }
      case 'open-session': {
        if (!isSessionId(data.id)) return
        if (openListeners.size) openListeners.forEach((l) => l(data.id as string))
        else heldOpen = data.id
        return
      }
      case 'ask': {
        const text = typeof data.text === 'string' ? data.text.trim().slice(0, MAX_ASK_CHARS) : ''
        if (!text) return
        if (askListeners.size) askListeners.forEach((l) => l(text))
        else heldAsk = text
        return
      }
      default:
        return
    }
  }

  window.addEventListener('message', onMessage)

  // "I exist". The only message sent before an origin is known, and the only
  // one carrying nothing — see the module docstring.
  window.parent.postMessage({ source: SOURCE, type: 'ready' }, '*')

  return {
    waitForInit: () => initPromise,
    requestToken: (options) =>
      ask<{ token: string; expiresAt: string }>({ type: 'token-request', grant: options?.grant === true }),
    requestContext: () => ask<Record<string, unknown>>({ type: 'context-request' }),
    runAction: (name, args) => ask({ type: 'action-request', name, args: args ?? {} }),
    actions: () => actionSpecs,
    onActionsChanged(listener) {
      actionListeners.add(listener)
      return () => actionListeners.delete(listener)
    },
    onAsk(listener) {
      askListeners.add(listener)
      if (heldAsk !== null) {
        const text = heldAsk
        heldAsk = null
        listener(text)
      }
      return () => askListeners.delete(listener)
    },
    onOpenSession(listener) {
      openListeners.add(listener)
      if (heldOpen !== null) {
        const id = heldOpen
        heldOpen = null
        listener(id)
      }
      return () => openListeners.delete(listener)
    },
    reportSession(session) {
      // Exactly the three fields, whatever the caller's object carried.
      const out = session ? { id: session.id, resource: session.resource, private: session.private } : null
      const key = JSON.stringify(out)
      if (key === reported) return
      // Nothing to tell before the host has spoken; the next report says it.
      if (!hostOrigin) return
      reported = key
      send({ type: 'session', session: out })
    },
    pageState: () => latestState,
    onPageStateChanged(listener) {
      stateListeners.add(listener)
      return () => stateListeners.delete(listener)
    },
    onThemeChanged(listener) {
      themeListeners.add(listener)
      return () => themeListeners.delete(listener)
    },
    invalidate: (resource: string) => send({ type: 'invalidate', resource }),
    requestClose: () => send({ type: 'close' }),
    reportSignOff: (id, state) => send({ type: 'sign-off', id, state }),
    onParams(listener) {
      paramListeners.add(listener)
      return () => paramListeners.delete(listener)
    },
    emitAppEvent(event) {
      if (!hostOrigin) return false
      send({ type: APP_EVENT, name: event.name, payload: event.payload, page: event.page,
             appKey: event.appKey, workspace: event.workspace })
      return true
    },
    reportUnavailable: () => send({ type: 'unavailable' }),
    requestHeight: (px) => send({ type: 'resize', height: px }),
    requestExpand: (next) => send({ type: 'expand', expanded: next }),
    isExpanded: () => expanded,
    onDisplayChanged(listener) {
      displayListeners.add(listener)
      return () => displayListeners.delete(listener)
    },
    requestSnap: (next) => send({ type: 'snap', snapped: next }),
    isSnapped: () => snapped,
    onSnapChanged(listener) {
      snapListeners.add(listener)
      return () => snapListeners.delete(listener)
    },
    dispose() {
      window.removeEventListener('message', onMessage)
      // Anything still outstanding will never be answered now; rejecting is
      // honest, and leaving them pending forever would hang a caller.
      pending.forEach((entry) => entry.reject(new Error('the host link was disposed')))
      pending.clear()
    },
  }
}

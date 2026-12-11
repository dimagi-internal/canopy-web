/**
 * `canopy.mountApp` — one page of a canopy workspace app, drawn inside the host's own page.
 *
 * The host loads `https://<canopy>/embed/app.js` (the same file as `widget.js`) and calls
 * `canopy.mountApp({el, baseUrl, app, tokenUrl, workspace, appKey, page, params, height, onEvent})`.
 * An iframe of canopy's `/embed/app` shell goes into `el`; canopy serves it only to the origins the
 * host site registered (`frame-ancestors`), and the page inside is drawn as the visitor, with canopy's
 * own sandbox and checks (docs/architecture/embedding-app-pages.md).
 *
 * **The token, as for the chat panel.** The frame says `ready`; the loader mints at the host's
 * `tokenUrl` (POST, same-origin, CSRF header) and posts the token in with `targetOrigin` = canopy's
 * origin. The frame exchanges it for one that reaches only this app; the host's token never leaves
 * canopy's frame and never rides in a URL.
 *
 * **Host events.** A page sends one of the events its app declares (`canopy.host.emit`, from a click);
 * canopy's frame posts `{type: "canopy:app-event", name, payload, page, appKey, workspace}` to this
 * page's origin only, and the loader calls `onEvent`. An event carries no authority: whatever the host
 * does with it, its server checks again.
 *
 * Inbound, a message counts only when it comes from canopy's origin AND from this mount's own iframe.
 */

import { mintToken, type MintOptions } from './mint'
import { APP_EVENT, SOURCE, isFrameMessage, isHostEventName, originOf, type HostMessage } from './protocol'
import { normalizeTheme, type WidgetTheme } from './theme'

/** What `onEvent` receives: the event as the frame forwarded it. */
export interface AppEvent {
  name: string
  payload: unknown
  page: string
  appKey: string
  workspace: string
}

export interface MountAppOptions extends MintOptions {
  /** Where the page goes: the iframe is appended to it, at its full width. */
  el: HTMLElement
  /** Where canopy lives, browser-facing (as for `init`). */
  baseUrl: string
  /** The host site's registered name (its `AppCredential`): selects the framing policy canopy serves. */
  app: string
  /** The canopy workspace the app is installed in. The site must be registered in it. */
  workspace: string
  /** The app's key in that workspace. */
  appKey: string
  /** A member page of the app, by its slug. */
  page: string
  /** Read by the page as `props.params` (`app.params`). Values are strings. */
  params?: Record<string, unknown>
  /** `"auto"` (default): the frame is as tall as the page draws. Any CSS height: fixed, the page scrolls. */
  height?: string
  /** A host event the page sent. Throwing here is caught; it never reaches the page. */
  onEvent?: (event: AppEvent) => void
  /** As for `init`; `theme.mode` picks the frame's light or dark. */
  theme?: WidgetTheme
  /** The iframe's accessible name. */
  title?: string
}

export interface MountedApp {
  /** Replace the page's params; the page is drawn again with them, in the same frame. */
  setParams(params: Record<string, unknown>): void
  /** Remove the frame and stop listening. */
  destroy(): void
}

const MIN_HEIGHT = 80
const MAX_HEIGHT = 20000

/** Params as the page reads them: strings, nulls dropped. */
export function paramStrings(params: Record<string, unknown> | undefined): Record<string, string> {
  const out: Record<string, string> = {}
  for (const [k, v] of Object.entries(params ?? {})) if (v != null) out[k] = String(v)
  return out
}

export function mountAppUrl(options: Pick<MountAppOptions, 'baseUrl' | 'app' | 'workspace' | 'appKey' | 'page' | 'theme'>): string {
  const base = options.baseUrl.replace(/\/$/, '')
  const mode = normalizeTheme(options.theme).mode
  return (
    `${base}/embed/app?app=${encodeURIComponent(options.app)}` +
    `&ws=${encodeURIComponent(options.workspace)}` +
    `&key=${encodeURIComponent(options.appKey)}` +
    `&page=${encodeURIComponent(options.page)}` +
    (mode ? `&theme=${mode}` : '')
  )
}

export function mountApp(options: MountAppOptions): MountedApp {
  if (!options || !options.el) throw new Error('canopy.mountApp needs an element to draw the page in (el)')
  for (const name of ['baseUrl', 'app', 'workspace', 'appKey', 'page'] as const) {
    if (typeof options[name] !== 'string' || !options[name]) throw new Error(`canopy.mountApp needs ${name}`)
  }
  if (!options.tokenUrl) throw new Error('canopy.mountApp needs tokenUrl (the host endpoint that mints the visitor\'s token)')
  const pageOrigin = typeof window !== 'undefined' ? window.location.origin : 'http://localhost'
  const canopyOrigin = originOf(options.baseUrl, pageOrigin)
  const theme = normalizeTheme(options.theme)
  const auto = !options.height || options.height === 'auto'
  let params = paramStrings(options.params)

  const iframe = document.createElement('iframe')
  iframe.src = mountAppUrl(options)
  iframe.title = options.title ?? 'canopy app'
  // As the chat panel's frame (chrome.ts): canopy's own document at canopy's origin, which frames the
  // page's sandbox in turn. Downloads, for the page's `canopy.download`; popups escape the sandbox so a
  // tab the page opens (`canopy.open`) is a normal page.
  iframe.setAttribute(
    'sandbox',
    'allow-scripts allow-same-origin allow-forms allow-popups allow-popups-to-escape-sandbox allow-downloads',
  )
  iframe.setAttribute('allow', 'clipboard-write')
  iframe.style.display = 'block'
  iframe.style.width = '100%'
  iframe.style.border = '0'
  iframe.style.height = auto ? `${MIN_HEIGHT * 3}px` : String(options.height)
  options.el.appendChild(iframe)

  let destroyed = false
  let ready = false

  function post(message: HostMessage): void {
    // Explicit targetOrigin, never '*': the token goes to canopy and nowhere else.
    iframe.contentWindow?.postMessage(message, canopyOrigin)
  }

  async function onMessage(event: MessageEvent): Promise<void> {
    if (destroyed || event.origin !== canopyOrigin || event.source !== iframe.contentWindow) return
    if (!isFrameMessage(event.data)) return
    const message = event.data
    switch (message.type) {
      case 'ready': {
        try {
          const minted = await mintToken(options)
          ready = true
          post({ source: SOURCE, type: 'init', token: minted.token, expires_at: minted.expires_at,
                 actions: [], theme, params, fill: !auto })
        } catch (error) {
          post({ source: SOURCE, type: 'token-error', id: 'init',
                 message: error instanceof Error ? error.message : 'could not mint a token' })
        }
        return
      }
      case 'token-request': {
        try {
          const minted = await mintToken(options)
          post({ source: SOURCE, type: 'token', id: message.id, token: minted.token, expires_at: minted.expires_at })
        } catch (error) {
          post({ source: SOURCE, type: 'token-error', id: message.id,
                 message: error instanceof Error ? error.message : 'could not mint a token' })
        }
        return
      }
      case 'resize': {
        if (!auto) return
        const height = Math.max(MIN_HEIGHT, Math.min(MAX_HEIGHT, Math.round(Number(message.height) || 0)))
        iframe.style.height = `${height}px`
        return
      }
      case APP_EVENT: {
        if (!isHostEventName(message.name) || !options.onEvent) return
        try {
          options.onEvent({
            name: message.name,
            payload: message.payload,
            page: String(message.page ?? ''),
            appKey: String(message.appKey ?? ''),
            workspace: String(message.workspace ?? ''),
          })
        } catch (error) {
          // The host's handler is the host's; a throw there must not break the frame's protocol.
          console.error('canopy.mountApp: onEvent threw', error)
        }
        return
      }
    }
  }

  const listener = (event: MessageEvent) => void onMessage(event)
  window.addEventListener('message', listener)

  return {
    setParams(next) {
      params = paramStrings(next)
      // Before the handshake the next `init` carries them; after it, the frame redraws.
      if (ready) post({ source: SOURCE, type: 'params', params })
    },
    destroy() {
      if (destroyed) return
      destroyed = true
      window.removeEventListener('message', listener)
      iframe.remove()
    },
  }
}

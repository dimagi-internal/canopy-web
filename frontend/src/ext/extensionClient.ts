/**
 * The one client for the Dimagi Canopy extension's sign-ins (docs/architecture/vault-connections.md § Signed in
 * through the extension). The extension holds the person's sign-ins (one per provider it announces); canopy asks it for a
 * short-lived access token per call, and never sees a refresh token.
 *
 * Two transports, one wire (`{type: "canopy-ext:<op>", v: 1, ...}`, the extension's `src/shared/protocol.ts`):
 *
 * - **panel**: in the extension's side panel, over the panel's own `ExtensionLink` (postMessage to the parent that
 *   is an allowed extension origin; the answer is a `canopy-ext:response` with the same id).
 * - **tab**: in a canopy tab, `chrome.runtime.sendMessage(<extension id>, msg)` to each id this canopy talks to
 *   (`BROWSER_EXTENSION_IDS`, read from the person's choices). The extension answers only the canopy server's
 *   origin, from a top frame. Its reply is `{ok: true, result}` or `{ok: false, error: {code, message}}`. No
 *   extension answering is `not_installed`.
 *
 * `sign_in` opens the provider's consent window, so it waits up to `SIGN_IN_TIMEOUT_MS`, and it carries
 * `click: true`: the extension refuses it (`needs_click`) without one, and only a click on canopy's own page
 * calls `signIn`. Everything else is answered in `ASK_TIMEOUT_MS`.
 *
 * Free of React; transports are passed in (extensionClient.test.ts).
 */
import { BrowserError, PREFIX, REQUEST_TIMEOUT_MS, VERSION, type ErrorCode, type ExtensionLink } from './extensionBridge'

/** A provider, by its registry name on canopy-web (`apps/connections/providers`). Nothing here names one. */
export type SigninProvider = string

export interface ProviderStatus {
  signedIn: boolean
  account?: string
}
/** Each provider the extension has a sign-in for, as it announces them in `signin_status`. */
export type SigninStatus = Record<SigninProvider, ProviderStatus>

export interface BrowserToken {
  token: string
  account: string
  /** Whatever else the extension's sign-in for that provider sent beside the token (an org's address, say):
   * opaque here, sent on as `browser_extra` for the provider's own check on canopy-web. */
  extra: Record<string, string>
}

export const ASK_TIMEOUT_MS = REQUEST_TIMEOUT_MS
/** The consent window stays open while the person reads it. */
export const SIGN_IN_TIMEOUT_MS = 5 * 60_000

/** How a message reaches the extension. Rejects with a `BrowserError`. */
export interface Transport {
  ask(op: string, fields: Record<string, unknown>, timeoutMs: number): Promise<unknown>
}

/** The panel's: its `ExtensionLink`. */
export function panelTransport(link: Pick<ExtensionLink, 'ask'>): Transport {
  return { ask: (op, fields, timeoutMs) => link.ask(op, fields, timeoutMs) }
}

type SendMessage = (id: string, msg: unknown, reply: (answer: unknown) => void) => void
interface ChromeLike {
  runtime?: { sendMessage?: SendMessage; lastError?: unknown }
}

/** A canopy tab's: `chrome.runtime.sendMessage` to each allowed id, first answer wins and is remembered. */
export function tabTransport(
  ids: () => readonly string[],
  env: { chrome?: ChromeLike; setTimeout?: typeof setTimeout; clearTimeout?: typeof clearTimeout } = {},
): Transport {
  let found: string | null = null
  const chromeNow = () => env.chrome ?? (globalThis as { chrome?: ChromeLike }).chrome
  const later = env.setTimeout ?? setTimeout
  const stop = env.clearTimeout ?? clearTimeout

  const one = (id: string, msg: Record<string, unknown>, timeoutMs: number) => new Promise<unknown>((resolve, reject) => {
    const runtime = chromeNow()?.runtime
    const send = runtime?.sendMessage
    if (!send) return reject(new BrowserError('not_installed', 'The Dimagi Canopy extension is not installed.'))
    const timer = later(() => reject(new BrowserError('timeout', 'The extension did not answer in time.')), timeoutMs)
    try {
      send(id, msg, (answer: unknown) => {
        stop(timer)
        // No extension with that id (or it doesn't answer this origin): Chrome sets lastError and answers nothing.
        if (runtime?.lastError || answer === undefined) {
          return reject(new BrowserError('not_installed', 'The Dimagi Canopy extension is not installed.'))
        }
        const a = (answer ?? {}) as { ok?: unknown; result?: unknown; error?: { code?: unknown; message?: unknown } }
        if (a.ok === true) return resolve(a.result ?? null)
        reject(new BrowserError(String(a.error?.code ?? 'bad_request') as ErrorCode,
          String(a.error?.message ?? 'The extension refused that.')))
      })
    } catch {
      stop(timer)
      reject(new BrowserError('not_installed', 'The Dimagi Canopy extension is not installed.'))
    }
  })

  return {
    async ask(op, fields, timeoutMs) {
      const msg = { ...fields, type: `${PREFIX}${op}`, v: VERSION }
      if (found) return one(found, msg, timeoutMs)
      for (const id of ids()) {
        try {
          const answer = await one(id, msg, timeoutMs)
          found = id
          return answer
        } catch (e) {
          if (!(e instanceof BrowserError) || e.code !== 'not_installed') {
            found = id // it answered, with a refusal: this is the one
            throw e
          }
        }
      }
      throw new BrowserError('not_installed', 'The Dimagi Canopy extension is not installed.')
    },
  }
}

function isObj(v: unknown): v is Record<string, unknown> {
  return !!v && typeof v === 'object' && !Array.isArray(v)
}

function status(v: unknown): ProviderStatus {
  const o = isObj(v) ? v : {}
  return { signedIn: o.signedIn === true, ...(typeof o.account === 'string' ? { account: o.account } : {}) }
}

/** The four sign-in messages, over whichever transport this page has. */
export class ExtensionClient {
  private transport: () => Transport | null

  constructor(transport: () => Transport | null) {
    this.transport = transport
  }

  private ask(op: string, fields: Record<string, unknown>, timeoutMs = ASK_TIMEOUT_MS): Promise<unknown> {
    const t = this.transport()
    if (!t) return Promise.reject(new BrowserError('not_installed', 'The Dimagi Canopy extension is not installed.'))
    return t.ask(op, fields, timeoutMs)
  }

  /** Every provider the extension announces: `{providers: {<name>: {signedIn, account?, extra?}}}`. */
  async signinStatus(): Promise<SigninStatus> {
    const r = await this.ask('signin_status', {})
    const out: SigninStatus = {}
    const announced = isObj(r) && isObj(r.providers) ? r.providers : {}
    for (const [name, v] of Object.entries(announced)) if (isObj(v)) out[name] = status(v)
    return out
  }

  /** A fresh-enough access token; `fresh` asks the extension to drop the one it has and get another. */
  async token(provider: SigninProvider, { fresh = false }: { fresh?: boolean } = {}): Promise<BrowserToken> {
    const r = await this.ask('token', { provider, fresh })
    if (!isObj(r) || typeof r.token !== 'string' || !r.token) throw new BrowserError('signed_out', 'Not signed in.')
    // `extra` is a flat string dict, opaque here (Salesforce's sign-in puts `instanceUrl` in it).
    const extra: Record<string, string> = {}
    if (isObj(r.extra)) for (const [k, v] of Object.entries(r.extra)) if (typeof v === 'string') extra[k] = v
    return { token: r.token, account: typeof r.account === 'string' ? r.account : '', extra }
  }

  /** Only from a click on canopy's own page: the extension opens the provider's consent window. */
  async signIn(provider: SigninProvider): Promise<ProviderStatus> {
    return status(await this.ask('sign_in', { provider, click: true }, SIGN_IN_TIMEOUT_MS))
  }

  async signOut(provider: SigninProvider): Promise<ProviderStatus> {
    return status(await this.ask('sign_out', { provider }))
  }
}

let panelLink: Pick<ExtensionLink, 'ask'> | null = null

/** The panel page registers its link; a canopy tab has none and uses `chrome.runtime`. */
export function setPanelLink(link: Pick<ExtensionLink, 'ask'> | null): void {
  panelLink = link
}

/** This page's client: the panel's link when there is one, else the tab's transport over `ids`. */
export function pageExtensionClient(ids: () => readonly string[]): ExtensionClient {
  const tab = tabTransport(ids)
  return new ExtensionClient(() => (panelLink ? panelTransport(panelLink) : tab))
}

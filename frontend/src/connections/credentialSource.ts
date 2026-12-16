/**
 * The frontend's ONE branch on how a screen's call to the person's own account is authorised
 * (docs/architecture/vault-connections.md § How a call runs). Nothing else in the call code knows about pathways,
 * and nothing here names a provider: which ones sign in in the browser is canopy-web's registry
 * (`browser_signins` on the person's choices).
 *
 * - The person chose **Through canopy-web** (`signin_path: canopy_web`, the default), or the call is not theirs
 *   (`as: shared`), or the provider has no browser sign-in: `{kind: 'canopy_web'}`, and the server uses its own
 *   grants (Allow when asked).
 * - The person chose **Through the Dimagi Canopy extension**: the extension is asked for an access token.
 *   - It gave one: `{kind: 'browser', token, extra}`, sent with the call and used for it alone.
 *   - It answered, with no token (`signed_out`, or `not_configured` while the extension has no sign-in for that
 *     provider yet): `{kind: 'browser', signin}`; the server words the refusal as signing in there.
 *   - Nothing answered (not installed on this computer, or too slow): `{kind: 'canopy_web'}`. That computer runs
 *     on canopy-web's path, as Settings says.
 *
 * `fresh` asks the extension to drop its token and get another: `ConnectionCalls` does that once when a call on a
 * browser token came back `session_ended`.
 */
import type { CallBody } from '@/dynamicViews/connectionCalls'
import { BrowserError } from '@/ext/extensionBridge'
import { pageExtensionClient, type ExtensionClient } from '@/ext/extensionClient'
import { myChoices, type ChoicesStore } from './choices'

export type Credential =
  | { kind: 'canopy_web' }
  | { kind: 'browser'; token: string; extra: Record<string, string> }
  | { kind: 'browser'; token?: undefined; signin: 'signed_out' | 'not_configured' }

export interface CredentialSource {
  credentialFor(provider: string, opts?: { fresh?: boolean; as?: string }): Promise<Credential>
  /** Read the person's choice again: canopy-web said this page is behind it (`browser_not_chosen`). */
  refresh?(): Promise<unknown>
}

const CANOPY_WEB: Credential = { kind: 'canopy_web' }

export function credentialSource(choices: ChoicesStore, extension: ExtensionClient): CredentialSource {
  return {
    refresh: () => choices.refresh(),
    async credentialFor(provider, { fresh = false, as = 'viewer' } = {}) {
      if (as !== 'viewer') return CANOPY_WEB
      const chosen = await choices.ready()
      if (chosen.signin_path !== 'extension') return CANOPY_WEB
      if (!(chosen.browser_signins ?? []).some((b) => b.provider === provider)) return CANOPY_WEB
      try {
        const t = await extension.token(provider, { fresh })
        return { kind: 'browser', token: t.token, extra: t.extra }
      } catch (e) {
        const code = e instanceof BrowserError ? e.code : ''
        if (code === 'signed_out' || code === 'cancelled' || code === 'signin_failed') return { kind: 'browser', signin: 'signed_out' }
        if (code === 'not_configured') return { kind: 'browser', signin: 'not_configured' }
        return CANOPY_WEB
      }
    },
  }
}

/** The call's body with what the credential adds: nothing on canopy-web's path. */
export function withCredential(body: CallBody, cred: Credential): CallBody {
  if (cred.kind !== 'browser') return body
  if (cred.token === undefined) return { ...body, browser_signin: cred.signin }
  return { ...body, browser_token: cred.token, ...(Object.keys(cred.extra).length ? { browser_extra: cred.extra } : {}) }
}

/** This page's extension client: the panel's link in the side panel, else `chrome.runtime` to the ids canopy-web
 * names (`extension_ids` on the person's choices). */
export const myExtension = pageExtensionClient(() => myChoices.snapshot().extension_ids ?? [])

/** This page's credential source. */
export const myCredentials = credentialSource(myChoices, myExtension)

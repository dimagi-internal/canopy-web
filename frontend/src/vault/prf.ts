/**
 * Passkey + WebAuthn PRF: the key that seals a person's vault
 * key comes from their passkey's PRF output, which never leaves this browser.
 *
 * One assertion does two jobs: it is the passkey ceremony the server began (a
 * step-up that opens its five-minute window, or an approval made for one request:
 * `touchWithPrf`), and — through `extensions.prf.eval.first = prf_input` — it
 * yields the 32-byte PRF output.
 * The PRF RESULT is stripped from the credential before it is sent to the
 * server: the server needs the signature, never the secret.
 */
import { apiV2 } from '@/api/client.v2'
import { problemMessage } from '@/api/problem'
import { requirePasskeysHere } from '@/auth/passkeyHere'
import { credentialToJSON, toRequestOptions } from '@/auth/webauthn'
import { unb64u } from './zk'

/** The passkey used, or this browser, gave no PRF output. */
export class PrfUnsupportedError extends Error {
  constructor() {
    super(PRF_UNSUPPORTED)
  }
}

/** A passkey request that ended without a passkey: the person dismissed the
 *  browser's sheet, it timed out, or the browser refused to show it (no recent
 *  click). WebAuthn calls all three `NotAllowedError`, with a message that
 *  explains none of them. */
export function isPasskeyRefusal(e: unknown): boolean {
  return e instanceof Error && e.name === 'NotAllowedError'
}

export const PASSKEY_NOT_COMPLETED =
  'The passkey check did not finish — it was dismissed, timed out, or the browser blocked it — so nothing ' +
  'was changed. Click again to retry.'

export const PRF_UNSUPPORTED =
  'This passkey or browser does not support the WebAuthn PRF extension, which the vault key needs. ' +
  'Use a passkey that does — iCloud Keychain on Safari 18+ / macOS 15+, Google Password Manager or ' +
  'Windows Hello on a current Chrome or Edge, or a security key with hmac-secret on Chrome or Firefox — ' +
  'and try again.'

/** What a person is told when their passkey can't hold the vault key — the
 *  common case with a password-manager passkey, so plain words, not the
 *  browser-support list above. */
/** Replaces the browser's own wording, which ends in a link to a web standard. */
export const PASSKEY_UNSUCCESSFUL = 'The passkey step was unsuccessful. Nothing was changed. Try again.'

/** The passkey answered, but its PRF output is not the one that sealed the key. A synced passkey can
 *  do this: its app gives another output on a phone than on the computer the key was made on. */
export const PASSKEY_DID_NOT_OPEN =
  'Your passkey answered, but it did not open your vault key on this device, so nothing was changed. Some ' +
  'passkey apps answer differently on a phone than on a computer: try again on the computer you set your key up on.'

export const USE_A_PASSPHRASE =
  "Your passkey app can't unlock a vault key, so use a passphrase — save it and the Secret Key in your password manager."

/** Everywhere a passphrase or Secret Key is asked for or refused: there is a way out. */
export const LOST_PASSPHRASE = 'Lost your passphrase or Secret Key? Create a new vault key - it does not need them.'

export const WRONG_PASSPHRASE = `That passphrase and Secret Key do not open your vault key. ${LOST_PASSPHRASE}`

/** What to tell a person when a key-setup flow failed: the passphrase hint when the
 *  passkey cannot hold the key, a plain line when they dismissed the passkey sheet,
 *  else the error's own message. */
export function keyFlowError(e: unknown, fallback: string): string {
  if (e instanceof PrfUnsupportedError) return USE_A_PASSPHRASE
  if (isPasskeyRefusal(e)) return 'The passkey prompt was dismissed.'
  return e instanceof Error ? e.message : fallback
}

/** Best-effort early hint (`PublicKeyCredential.getClientCapabilities`, where
 *  the browser has it). `null` = cannot tell until a passkey is used. */
export async function browserSupportsPrf(): Promise<boolean | null> {
  const pkc = (globalThis as { PublicKeyCredential?: { getClientCapabilities?: () => Promise<Record<string, boolean>> } })
    .PublicKeyCredential
  if (!pkc) return false
  if (typeof pkc.getClientCapabilities !== 'function') return null
  try {
    const caps = await pkc.getClientCapabilities()
    return typeof caps['extension:prf'] === 'boolean' ? caps['extension:prf'] : null
  } catch {
    return null
  }
}

export interface PrfAssertion {
  /** The credential id (base64url) of the passkey the person used. */
  cred: string
  /** Its PRF output for `prf_input`, or null when it gave none. */
  prf: Uint8Array | null
}

function stripPrfResults(json: Record<string, unknown>): Record<string, unknown> {
  const ext = { ...((json.clientExtensionResults as Record<string, unknown>) ?? {}) }
  delete ext.prf
  return { ...json, clientExtensionResults: ext }
}

export interface PrfTouch extends PrfAssertion {
  /** The assertion as the server verifies it, the PRF result already stripped: safe to send. */
  credential: Record<string, unknown>
}

/**
 * ONE passkey touch on the server's `options` (any ceremony: a step-up, an approval made for one
 * request) that also yields the PRF output for `prfInputB64u`. Makes no request: the caller sends
 * `credential` to whichever `finish` began it, and keeps `prf` in this browser.
 */
export async function touchWithPrf(serverOptions: Record<string, unknown>, prfInputB64u: string,
                                   opts: { allow?: string[] } = {}): Promise<PrfTouch> {
  const options = toRequestOptions(serverOptions)
  if (opts.allow) {
    options.allowCredentials = (options.allowCredentials ?? []).filter((d) =>
      opts.allow!.includes(bufferId(d.id as ArrayBuffer)))
  }
  const publicKey: PublicKeyCredentialRequestOptions = {
    ...options,
    extensions: { ...(options.extensions ?? {}), prf: { eval: { first: unb64u(prfInputB64u) } } } as AuthenticationExtensionsClientInputs,
  }
  requirePasskeysHere()
  const asserted = (await navigator.credentials.get({ publicKey }).catch((e: unknown) => {
    // Still a NotAllowedError, which callers read as "the person did not finish it".
    throw e instanceof DOMException && e.name === 'NotAllowedError' ? new DOMException(PASSKEY_UNSUCCESSFUL, e.name) : e
  })) as PublicKeyCredential | null
  if (!asserted) throw new Error('No passkey was used')
  const ext = asserted.getClientExtensionResults() as { prf?: { results?: { first?: unknown } } }
  return { cred: asserted.id, prf: prfBytes(ext.prf?.results?.first),
           credential: stripPrfResults(credentialToJSON(asserted)) }
}

/** A PRF output is 32 bytes. */
export const PRF_LENGTH = 32

/**
 * The PRF result as bytes, or null when there is no usable one. Browsers give an ArrayBuffer (or a
 * view of one); the 1Password browser extension gives a plain array of 32 numbers. A plain array has
 * no `.buffer`, and reading it as a view gave ZERO bytes, which sealed vault keys with an empty
 * secret. Anything that is not exactly 32 bytes is refused, so that can never happen again.
 */
export function prfBytes(first: unknown): Uint8Array | null {
  let out: Uint8Array | null = null
  if (first instanceof ArrayBuffer) out = new Uint8Array(first).slice()
  else if (ArrayBuffer.isView(first)) out = new Uint8Array(first.buffer, first.byteOffset, first.byteLength).slice()
  else if (Array.isArray(first) && first.every((b) => Number.isInteger(b) && b >= 0 && b <= 255)) out = Uint8Array.from(first)
  return out && out.length === PRF_LENGTH ? out : null
}

/** Assert a passkey with PRF, and step up with the same touch. */
export async function assertWithPrf(prfInputB64u: string, opts: { allow?: string[] } = {}): Promise<PrfAssertion> {
  const begin = await apiV2.POST('/api/passkeys/step-up/begin')
  if (!begin.data) {
    throw new Error(problemMessage((begin as { error?: unknown }).error, 'Could not start the passkey check'))
  }
  const touch = await touchWithPrf(begin.data.options as Record<string, unknown>, prfInputB64u, opts)
  const finish = await apiV2.POST('/api/passkeys/step-up/finish', { body: { credential: touch.credential } })
  if (!finish.data) {
    throw new Error(problemMessage((finish as { error?: unknown }).error, 'The passkey could not be verified'))
  }
  return { cred: touch.cred, prf: touch.prf }
}

function bufferId(buf: ArrayBuffer): string {
  const bytes = new Uint8Array(buf)
  let bin = ''
  for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i])
  return btoa(bin).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '')
}

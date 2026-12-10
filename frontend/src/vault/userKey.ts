/** The person's own vault key: open it with a passkey or a passphrase, and remember it for a flow. */
import { registerThisDevice, type PasskeyOut } from '@/api/passkeys'
import { } from '@/auth/webauthn'
import {
  getKeyset,
  putKeyset,
  reportVaultClient,
  type VaultKeysetOut,
} from '@/api/vault'
import { } from '@/api/problem'
import { assertWithPrf, PASSKEY_DID_NOT_OPEN, PrfUnsupportedError, WRONG_PASSPHRASE, type PrfAssertion } from './prf'
import { rememberSelf } from './trust'
import {
  importPrivateScalar,
  openEmptyPrfSeal,
  openUserKey,
  openUserKey2skd,
  parseSecretKeyCode,
  sealUserKey,
  secretKeyCode,
  type AnySeal,
  type PassphraseSeal,
  type PublicJwk,
  type UserKeySeal,
} from './zk'

type Jwk = { x?: string; y?: string }


/** A person's opened keyset: their private key, for one flow. */
export interface Unlocked {
  userId: string
  privateKey: CryptoKey
  publicJwk: Jwk
  /** The private scalar, when this flow opened it — to add a seal (the
   *  person's recovery code) without asking again. Never sent anywhere. */
  scalar?: Uint8Array
  /** The person's ML-KEM-1024 seed (zk-v2 §0), once their keyset holds one: what opens a
   *  hybrid post-quantum wrap or `zks2` entry. Never sent anywhere. Keysets gain it in a
   *  later phase; until then it is absent and only v1 opens. */
  kemSeed?: Uint8Array
}

// ---- the person's vault key -----------------------------------------------------------
//
// A keyset holds one or more SEALS of the private key: a passkey's PRF output
// (`prf`), or a passphrase + Secret Key (`2skd`). The Secret
// Key is remembered in this browser (localStorage, per user) so unlocking here
// needs only the passphrase; on a new device the person types both.
//
// Deliberate, and why CodeQL's clear-text-storage alert (#39) is dismissed: the
// Secret Key alone opens nothing — it is one of TWO factors, mixed with the
// passphrase (which is never stored) in 2SKD. Its job is to make a stolen
// copy of canopy-web's database un-guessable, not to resist this browser's own
// storage.

const SK_STORE = (userId: string) => `canopy-vault-secret-key:${userId}`

export function rememberedSecretKey(userId: string): string | null {
  try {
    return window.localStorage.getItem(SK_STORE(userId))
  } catch {
    return null
  }
}

export function rememberSecretKey(userId: string, code: string) {
  try {
    window.localStorage.setItem(SK_STORE(userId), code)
  } catch {
    // private window / storage blocked: the person types it next time
  }
}

/** How the person chose to unlock. */
export type UnlockChoice =
  | { method: 'passkey' }
  | { method: 'passphrase'; passphrase: string; secretKey?: string }

/** What the person can unlock with, for a prompt to offer. */
export interface UnlockAsk {
  passkey: boolean
  passphrase: boolean
  /** No Secret Key is remembered in this browser — ask for it too. */
  needsSecretKey: boolean
}

export type UnlockPrompt = (ask: UnlockAsk) => Promise<UnlockChoice>
export type Unlock = () => Promise<Unlocked>

export const prfSeals = (ks: VaultKeysetOut) => ((ks.seals ?? []) as unknown as AnySeal[]).filter((s): s is UserKeySeal => s.alg === 'prf')
const passSeals = (ks: VaultKeysetOut) =>
  ((ks.seals ?? []) as unknown as AnySeal[]).filter((s): s is PassphraseSeal => s.alg === '2skd')

/** The keyset a seal came from, so a seal made with an empty PRF output can be re-sealed in place. */
export interface HealableKeyset { public_jwk?: unknown; seals?: unknown }

/** Open a passkey's seal, or say it did not open. Chrome's own error (`OperationError`) has an EMPTY
 *  message, which a page showing `e.message` draws as nothing at all.
 *
 *  A seal made while canopy misread the 1Password browser extension's PRF result was keyed with an
 *  EMPTY output, so the real output does not open it (and its key was never secret). When the real
 *  output fails and the empty one opens it, the key is re-sealed under the real output at once
 *  (`ks` given; best effort, retried on the next unlock if the write is refused) and the browser
 *  reports it, with no secret, to the server log. */
export async function openPasskeySeal(seal: UserKeySeal, userId: string, prf: Uint8Array,
                                      ks?: HealableKeyset): Promise<Uint8Array> {
  let cause: unknown
  try {
    return await openUserKey(seal, userId, prf)
  } catch (e) {
    cause = e
  }
  let scalar: Uint8Array
  try {
    scalar = await openEmptyPrfSeal(seal, userId)
  } catch {
    throw new Error(PASSKEY_DID_NOT_OPEN, { cause })
  }
  if (ks) await healEmptyPrfSeal(ks, seal, userId, scalar, prf)
  return scalar
}

async function healEmptyPrfSeal(ks: HealableKeyset, seal: UserKeySeal, userId: string, scalar: Uint8Array,
                                prf: Uint8Array): Promise<void> {
  const report = (outcome: 'ok' | 'failed', error: string) =>
    reportVaultClient({ stage: 'heal_empty_prf_seal', method: 'passkey', outcome, error, asked: ['passkey'] })
  try {
    const fresh = await sealUserKey(scalar, userId, seal.cred, prf)
    const seals = ((ks.seals ?? []) as AnySeal[]).map((s) => (s.alg === 'prf' && s.cred === seal.cred ? fresh : s))
    await putKeyset({ public_jwk: ks.public_jwk as Record<string, unknown>,
                      seals: seals as unknown as Record<string, unknown>[] })
    report('ok', `re-sealed an empty-PRF seal (cred=${seal.cred.slice(0, 8)})`)
  } catch (e) {
    report('failed', `empty-PRF seal opened but not re-sealed: ${e instanceof Error ? `${e.name}: ${e.message}` : String(e)}`)
  }
}

/** Why a seal did not open, for the server log: the browser's error, not the words shown. */
const sealError = (e: unknown): string => {
  const why = e instanceof Error && e.cause ? e.cause : e
  return `PRF seal did not open: ${why instanceof Error ? `${why.name}: ${why.message}` : String(why)}`
}

export async function openScalar(ks: VaultKeysetOut, prompt: UnlockPrompt): Promise<Uint8Array> {
  const byPasskey = prfSeals(ks), byPass = passSeals(ks)
  const ask: UnlockAsk = { passkey: byPasskey.length > 0, passphrase: byPass.length > 0,
                           needsSecretKey: !rememberedSecretKey(ks.user_id) }
  const asked = [ask.passkey && 'passkey', ask.passphrase && 'passphrase'].filter(Boolean) as string[]
  const secret_key_remembered = !ask.needsSecretKey
  const choice: UnlockChoice = ask.passkey && !ask.passphrase ? { method: 'passkey' } : await prompt(ask)
  // The server log gets what only the browser sees: which method was offered and tried, and how it failed.
  const fail = (method: 'passkey' | 'passphrase', error: string, outcome: 'failed' | 'unsupported' = 'failed') =>
    reportVaultClient({ stage: 'unlock', method, outcome, error, asked, secret_key_remembered })
  if (choice.method === 'passkey') {
    let touch
    try {
      touch = await assertWithPrf(ks.prf_input, { allow: byPasskey.map((s) => s.cred) })
    } catch (e) {
      fail('passkey', `${e instanceof Error ? e.name : 'Error'}: ${e instanceof Error ? e.message : String(e)}`,
           e instanceof PrfUnsupportedError ? 'unsupported' : 'failed')
      throw e
    }
    const seal = byPasskey.find((s) => s.cred === touch.cred)
    if (!seal) {
      fail('passkey', 'touched passkey has no seal on the keyset')
      throw new Error('That passkey does not hold your vault key — use one marked ✓ under Settings → Security.')
    }
    if (!touch.prf) {
      fail('passkey', 'passkey answered without a PRF output', 'unsupported')
      throw new PrfUnsupportedError()
    }
    try {
      return await openPasskeySeal(seal, ks.user_id, touch.prf, ks)
    } catch (e) {
      fail('passkey', sealError(e))
      throw e
    }
  }
  const code = choice.secretKey?.trim() || rememberedSecretKey(ks.user_id)
  if (!code) {
    fail('passphrase', 'no Secret Key typed or remembered')
    throw new Error('Enter your Secret Key (it starts with CV1-, on your Emergency Kit).')
  }
  let sk
  try {
    sk = parseSecretKeyCode(code)
  } catch (e) {
    fail('passphrase', `Secret Key did not parse: ${e instanceof Error ? e.message : String(e)}`)
    throw e
  }
  for (const seal of byPass) {
    try {
      const scalar = await openUserKey2skd(seal, ks.user_id, choice.passphrase, sk)
      if (choice.secretKey) rememberSecretKey(ks.user_id, secretKeyCode(sk))
      return scalar
    } catch {
      // the next passphrase seal, if any
    }
  }
  // A remembered Secret Key (browser storage) that is stale reads exactly like a wrong passphrase; say which was used.
  fail('passphrase', `no passphrase seal opened (${byPass.length} tried, Secret Key ${choice.secretKey ? 'typed' : 'remembered'})`)
  throw new Error(WRONG_PASSPHRASE)
}

/** The ONE passkey touch that both steps up (the server's five-minute window)
 *  and opens the keyset through PRF — or null when the keyset has no passkey
 *  seal (the caller then steps up as usual and asks for the passphrase). */
export async function stepUpAndUnlock(ks: VaultKeysetOut): Promise<Unlocked | null> {
  const byPasskey = prfSeals(ks)
  if (!ks.exists || !ks.public_jwk || !byPasskey.length) return null
  let touch
  try {
    touch = await assertWithPrf(ks.prf_input, { allow: byPasskey.map((s) => s.cred) })
  } catch (e) {
    reportTouchFailure(e)
    throw e
  }
  return unlockWithTouch(ks, touch)
}

/** The passkeys whose PRF output opens this keyset: a touch meant to unlock it asks only these. */
export const prfCreds = (ks: VaultKeysetOut): string[] => prfSeals(ks).map((s) => s.cred)

/** Reported like `openScalar`'s: only the browser sees why the touch did not open the key. */
function reportUnlockFailure(error: string, outcome: 'failed' | 'cancelled' | 'unsupported' = 'failed') {
  reportVaultClient({ stage: 'unlock_passkey', method: 'passkey', outcome, error, asked: ['passkey'] })
}

/** A touch that did not finish (dismissed, unsupported, failed), reported; the caller rethrows. */
export function reportTouchFailure(e: unknown): void {
  const name = e instanceof Error ? e.name : 'Error'
  reportUnlockFailure(`${name}: ${e instanceof Error ? e.message : String(e)}`,
                      e instanceof PrfUnsupportedError ? 'unsupported'
                        : name === 'NotAllowedError' || name === 'AbortError' ? 'cancelled' : 'failed')
}

/** Open the keyset with a touch already made — by `stepUpAndUnlock`, or by any ceremony that asked
 *  for the PRF output too (`prf.touchWithPrf`: an approval made for one request). Null when the touched
 *  passkey holds no seal of this keyset or gave no PRF output (the caller then asks for the passphrase). */
export async function unlockWithTouch(ks: VaultKeysetOut, touch: PrfAssertion): Promise<Unlocked | null> {
  const seal = prfSeals(ks).find((s) => s.cred === touch.cred)
  if (!seal) {
    reportUnlockFailure(`touched passkey has no seal on the keyset (cred=${String(touch.cred).slice(0, 8)})`)
    return null
  }
  if (!touch.prf) {
    reportUnlockFailure('passkey answered without a PRF output', 'unsupported')
    return null
  }
  try {
    return opened(ks, await openPasskeySeal(seal, ks.user_id, touch.prf, ks))
  } catch (e) {
    reportUnlockFailure(sealError(e))
    throw e
  }
}

/** Open the keyset — passkey or passphrase, as the person chooses. */
export async function unlockVaultKey(prompt: UnlockPrompt, ks?: VaultKeysetOut): Promise<Unlocked> {
  ks = ks ?? (await getKeyset())
  if (!ks.exists || !ks.public_jwk) throw new Error('Set up your vault key first (Settings → Security).')
  return opened(ks, await openScalar(ks, prompt))
}

/** The key just opened is the person's own, so every unlock pins it (`trust.rememberSelf`):
 *  whichever page opened it, this browser now knows the key they hold. */
async function opened(ks: VaultKeysetOut, scalar: Uint8Array): Promise<Unlocked> {
  const pub = ks.public_jwk as Jwk
  await rememberSelf(ks.user_id, pub, scalar).catch(() => undefined)
  return { userId: ks.user_id, privateKey: await importPrivateScalar(scalar, pub), publicJwk: pub, scalar }
}

/** Whether a passkey can plausibly hold the vault key here: the browser does
 *  not rule PRF out and some passkey did not report it missing at
 *  registration. Many passkey apps give no
 *  PRF, and for those a passphrase is the way — so a page offers the passkey
 *  route only when this is true, and still falls back if the touch says no. */
export function passkeyCanHoldVaultKey(passkeys: readonly { prf_enabled?: boolean | null }[], browser: boolean | null): boolean {
  return browser !== false && passkeys.some((p) => p.prf_enabled === true)
}

/** How a person without a vault key should get one:
 *  - `passkey`: a passkey of theirs reported PRF — one touch makes the key;
 *  - `upgrade`: none did, but a new passkey may (one registered before PRF was
 *    asked for reports `null`, and a password manager then
 *    made it without PRF) — register a replacement, then use it;
 *  - `passphrase`: this browser has no PRF, or every passkey said no. */
export type VaultKeyRoute = 'passkey' | 'upgrade' | 'passphrase'

export function vaultKeyRoute(passkeys: readonly { prf_enabled?: boolean | null }[], browser: boolean | null): VaultKeyRoute {
  if (passkeyCanHoldVaultKey(passkeys, browser)) return 'passkey'
  if (browser === false) return 'passphrase'
  return passkeys.length === 0 || passkeys.some((p) => p.prf_enabled !== false) ? 'upgrade' : 'passphrase'
}

/** Register a replacement passkey that can hold a vault key (same label as the
 *  one it replaces). Returns it; its `prf_enabled` says whether it can. The
 *  old passkey stays until the person deletes it. */
export async function upgradePasskey(label: string): Promise<PasskeyOut> {
  return registerThisDevice(label, { upgrade: true })
}

export async function unlockedFrom(scalar: Uint8Array, userId: string, publicJwk: PublicJwk): Promise<Unlocked> {
  const pub = publicJwk as Jwk
  return { userId, privateKey: await importPrivateScalar(scalar, pub), publicJwk: pub, scalar }
}


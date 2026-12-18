/** The person's own vault key: open it with a passkey or a passphrase, and remember it for a flow. */
import { registerThisDevice, type PasskeyOut } from '@/api/passkeys'
import { } from '@/auth/webauthn'
import {
  addRsaKey,
  getKeyset,
  putKeyset,
  reportVaultClient,
  type VaultKeysetOut,
} from '@/api/vault'
import { getStepUpStatus } from '@/api/passkeys'
import { } from '@/api/problem'
import { assertWithPrf, PASSKEY_DID_NOT_OPEN, PrfUnsupportedError, WRONG_PASSPHRASE, type PrfAssertion } from './prf'
import { rememberSelf } from './trust'
import {
  importPrivateScalar,
  parseSecretKeyCode,
  secretKeyCode,
  type AnySeal,
  type PassphraseSeal,
  type PublicJwk,
  type UserKeySeal,
} from './zk'
import {
  bindRsaKey,
  generateRsaKey,
  makeRsaStash,
  openRsaStash,
  openWithKek,
  passphraseSealKek,
  prfSealKek,
  resealV3,
  rsaKeyFromPkcs8,
  sealVersion,
  type OpenedSeal,
  type RsaKey,
  type RsaStash,
  newPrfSeal,
} from './keysetV3'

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
  /** The person's RSA-4096 key (zk-v3 §4), when their keyset has one and this unlock opened it:
   *  from a v3 seal, or the stash. Absent until it is made (an unlock makes it, in the
   *  background, for the next one). Never sent anywhere. */
  rsa?: RsaKey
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
 *  reports it, with no secret, to the server log. Opens a v1 seal and a v3 one (zk-v3 §4) alike. */
export async function openPasskeySeal(seal: UserKeySeal, userId: string, prf: Uint8Array,
                                      ks?: HealableKeyset): Promise<OpenedSeal> {
  let cause: unknown
  try {
    if (prf.length !== 32) throw new Error(`A passkey's PRF output must be 32 bytes, got ${prf.length}`)
    const { kek, info } = await prfSealKek(seal, userId, prf)
    return await openWithKek(seal, kek, info)
  } catch (e) {
    cause = e
  }
  let opened: OpenedSeal
  try {
    const { kek, info } = await prfSealKek(seal, userId, new Uint8Array(0))
    opened = await openWithKek(seal, kek, info)
  } catch {
    throw new Error(PASSKEY_DID_NOT_OPEN, { cause })
  }
  if (ks) await healEmptyPrfSeal(ks, seal, userId, opened, prf)
  return opened
}

async function healEmptyPrfSeal(ks: HealableKeyset, seal: UserKeySeal, userId: string, opened: OpenedSeal,
                                prf: Uint8Array): Promise<void> {
  const report = (outcome: 'ok' | 'failed', error: string) =>
    reportVaultClient({ stage: 'heal_empty_prf_seal', method: 'passkey', outcome, error, asked: ['passkey'] })
  try {
    const fresh = await newPrfSeal(opened.scalar, userId, seal.cred, prf, opened.pkcs8)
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

/** The scalar alone, for a caller that needs nothing else. */
export async function openScalar(ks: VaultKeysetOut, prompt: UnlockPrompt): Promise<Uint8Array> {
  return (await openKeysetSeal(ks, prompt)).scalar
}

/** Open one of the keyset's seals — passkey or passphrase, as the person chooses — keeping what
 *  re-seals it (`OpenedSeal`). `steppedUp`: the passkey touch also stepped up. */
export async function openKeysetSeal(ks: VaultKeysetOut, prompt: UnlockPrompt): Promise<OpenedSeal & { steppedUp?: boolean }> {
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
      return { ...(await openPasskeySeal(seal, ks.user_id, touch.prf, ks)), steppedUp: true }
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
      const { kek, info } = await passphraseSealKek(seal, ks.user_id, choice.passphrase, sk)
      const opened = await openWithKek(seal, kek, info)
      if (choice.secretKey) rememberSecretKey(ks.user_id, secretKeyCode(sk))
      return opened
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
  return unlockWithTouch(ks, touch, 'step-up')
}

/** The passkeys whose PRF output opens this keyset: a touch meant to unlock it asks only these. */
export const prfCreds = (ks: VaultKeysetOut): string[] => prfSeals(ks).map((s) => s.cred)

// ---- "a passkey opened this person's vault key in this browser" (no secret: who and when) ----
//
// The Connect tap for an agent opens the vault key before leaving for the provider only to find out
// early that it will open on the way back; once a passkey has done that here recently, it skips the
// touch, so a connect costs one passkey touch, not two. Any passkey that fails to open it forgets
// this, so the next Connect tap checks again.

const OPENED_HERE = 'canopy.vault.passkeyOpenedHere'
const OPENED_FOR_MS = 30 * 24 * 3600 * 1000

function localStore(): Storage | null {
  try {
    return typeof localStorage === 'undefined' ? null : localStorage
  } catch {
    return null
  }
}

/** A passkey opened `userId`'s vault key in this browser in the last 30 days, and none has failed since. */
export function passkeyOpenedHere(userId: string | number | null | undefined, now = Date.now()): boolean {
  if (userId == null || userId === '') return false
  try {
    const v = JSON.parse(localStore()?.getItem(OPENED_HERE) ?? 'null') as { user?: string; at?: number } | null
    return !!v && v.user === String(userId) && typeof v.at === 'number' && now - v.at < OPENED_FOR_MS
  } catch {
    return false
  }
}

function rememberPasskeyOpened(userId: string): void {
  try { localStore()?.setItem(OPENED_HERE, JSON.stringify({ user: String(userId), at: Date.now() })) } catch { /* private mode */ }
}

function forgetPasskeyOpened(): void {
  try { localStore()?.removeItem(OPENED_HERE) } catch { /* private mode */ }
}

/** Reported like `openScalar`'s: only the browser sees why the touch did not open the key. */
function reportUnlockFailure(error: string, outcome: 'failed' | 'cancelled' | 'unsupported' = 'failed') {
  if (outcome !== 'cancelled') forgetPasskeyOpened()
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
export async function unlockWithTouch(ks: VaultKeysetOut, touch: PrfAssertion,
                                      steppedUpBy?: 'step-up'): Promise<Unlocked | null> {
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
    const me = await opened(ks, await openPasskeySeal(seal, ks.user_id, touch.prf, ks), steppedUpBy === 'step-up')
    rememberPasskeyOpened(ks.user_id)
    return me
  } catch (e) {
    reportUnlockFailure(sealError(e))
    throw e
  }
}

/** Open the keyset — passkey or passphrase, as the person chooses. */
export async function unlockVaultKey(prompt: UnlockPrompt, ks?: VaultKeysetOut): Promise<Unlocked> {
  ks = ks ?? (await getKeyset())
  if (!ks.exists || !ks.public_jwk) throw new Error('Set up your vault key first (Settings → Security).')
  const o = await openKeysetSeal(ks, prompt)
  return opened(ks, o, o.steppedUp === true)
}

/** The key just opened is the person's own, so every unlock pins it (`trust.rememberSelf`):
 *  whichever page opened it, this browser now knows the key they hold. It also carries the
 *  person's RSA key when the keyset has one (`rsaOf`), and moves the keyset on to v3 in the
 *  background (`settleRsaKey`). */
async function opened(ks: VaultKeysetOut, o: OpenedSeal, steppedUp: boolean): Promise<Unlocked> {
  const pub = ks.public_jwk as Jwk
  await rememberSelf(ks.user_id, pub, o.scalar).catch(() => undefined)
  const rsa = await rsaOf(ks, o).catch(() => undefined)
  settleRsaKey(ks, o, steppedUp, rsa)
  return { userId: ks.user_id, privateKey: await importPrivateScalar(o.scalar, pub), publicJwk: pub, scalar: o.scalar,
           ...(rsa ? { rsa } : {}) }
}

// ---- the person's RSA key (zk-v3 §4; docs/architecture/vault-crypto.md § A person's keys) ----------

/** The RSA key a just-opened seal reaches: its own PKCS#8 when it is v3, else the stash. Checked
 *  against the keyset's kid, so a key the server swapped in is never taken as theirs. */
export async function rsaOf(ks: VaultKeysetOut, o: OpenedSeal): Promise<RsaKey | undefined> {
  if (!ks.rsa_kid) return undefined
  const stash = ks.rsa_stash as unknown as RsaStash | undefined
  const pkcs8 = o.pkcs8 ?? (stash?.alg === 'scalar-hkdf' ? await openRsaStash(stash, o.scalar, ks.user_id, ks.rsa_kid) : undefined)
  if (!pkcs8) return undefined
  const rsa = await rsaKeyFromPkcs8(pkcs8)
  if (rsa.kid !== ks.rsa_kid) throw new Error('the RSA key this seal holds is not the one your keyset names')
  return rsa
}

/** The unlock is done; what is left runs in the background and never costs a touch:
 *  - no RSA key yet: make one (1-10 s), bind it with the P-256 key and register it with its
 *    stash (`POST /api/vault/keyset/rsa`, no step-up needed);
 *  - the seal just opened is v1: re-seal it as v3 with the KEK this unlock derived — only
 *    while a passkey step-up is in force (`PUT /api/vault/keyset` needs one, and asking for a
 *    touch here would be a touch the person never asked for). Until then the stash serves.
 *  A failure is reported (no secret) and retried at the next unlock. */
export function settleRsaKey(ks: VaultKeysetOut, o: OpenedSeal, steppedUp: boolean, have?: RsaKey): void {
  // A canopy-web that does not say `rsa_kid` at all has no RSA keys to register.
  if (ks.test_key || ks.rsa_kid === undefined || ks.rsa_kid === null) return
  if (ks.rsa_kid && (!have || sealVersion(o.seal) === 3)) return
  void (async () => {
    let rsa = have
    if (!rsa) {
      rsa = await generateRsaKey()
      const binding = await bindRsaKey(o.scalar, ks.public_jwk as Jwk, ks.user_id, rsa.kid)
      const stash = await makeRsaStash(o.scalar, rsa.pkcs8, ks.user_id, rsa.kid)
      await addRsaKey({ public_jwk: rsa.publicJwk as unknown as Record<string, unknown>,
                        binding: binding as unknown as Record<string, unknown>,
                        stash: stash as unknown as Record<string, unknown> })
      reportVaultClient({ stage: 'rsa_key', method: 'none', outcome: 'ok', error: 'made and registered', asked: [] })
    }
    if (!steppedUp && !(await stepUpStillOn())) return
    const fresh = await resealV3(o, rsa.pkcs8)
    const now = await getKeyset()
    const same = (s: AnySeal) => s.alg === o.seal.alg && s.s === o.seal.s && sealVersion(s) === 1
    const seals = ((now.seals ?? []) as unknown as AnySeal[]).map((s) => (same(s) ? fresh : s))
    if (!seals.includes(fresh)) return
    await putKeyset({ public_jwk: now.public_jwk as Record<string, unknown>,
                      seals: seals as unknown as Record<string, unknown>[] })
  })().catch((e: unknown) => {
    try {
      reportVaultClient({ stage: 'rsa_key', method: 'none', outcome: 'failed', asked: [],
                          error: e instanceof Error ? `${e.name}: ${e.message}` : String(e) })
    } catch {
      // a report that cannot be sent costs nothing: the next unlock tries again
    }
  })
}

/** Is a passkey step-up still in force on this session (a minute left at least)? A read: it
 *  never prompts. */
async function stepUpStillOn(): Promise<boolean> {
  try {
    const s = await getStepUpStatus()
    return Boolean(s.active && s.until && Date.parse(s.until) - Date.now() > 60_000)
  } catch {
    return false
  }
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

export async function unlockedFrom(scalar: Uint8Array, userId: string, publicJwk: PublicJwk, rsa?: RsaKey): Promise<Unlocked> {
  const pub = publicJwk as Jwk
  return { userId, privateKey: await importPrivateScalar(scalar, pub), publicJwk: pub, scalar, ...(rsa ? { rsa } : {}) }
}


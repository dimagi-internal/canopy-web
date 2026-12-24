/** Setting up the person's vault key (passkey or passphrase), adding a seal, and the ONE recovery code. */
import { defaultLabel } from '@/auth/webauthn'
import {
  getKeyset,
  putKeyset,
  type VaultKeysetOut,
} from '@/api/vault'
import { } from '@/api/problem'
import { assertWithPrf, PrfUnsupportedError } from './prf'
import { rememberSelf } from './trust'
import {
  generateKeyPair,
  parseRecoveryCode,
  passphraseProblem,
  randomBytes,
  recoveryCode,
  secretKeyCode,
  signSuccession,
  type AnySeal,
  type PersonRecoverySeal,
} from './zk'
import {
  bindRsaKey,
  generateRsaKey,
  newPassphraseSeal,
  newPrfSeal,
  newRecoverySeal,
  openWithKek,
  prfSealKek,
  recoverySealKek,
  type OpenedSeal,
  type RsaKey,
} from './keysetV3'

import { type UnlockPrompt, openKeysetSeal, prfSeals, rememberSecretKey, rsaOf, stepUpAndUnlock, unlockVaultKey, unlockedFrom, upgradePasskey, vaultKeyRoute } from './userKey'
import { type Unlocked } from './userKey'
import type { Target } from './agentVault'
import { wrapAppKeys, type OpenAppKey } from './appKeyCopies'

type Jwk = { x?: string; y?: string }



// ---- the person's ONE recovery code (§4c) ---------------------------------------------------
//
// One code per person opens their key, and through it every agent they hold —
// instead of a code per agent. It is a seal like the passkey's and the
// passphrase's, made here from the open scalar; canopy-web never sees the code.

const sealsOf = (ks: VaultKeysetOut) => (ks.seals ?? []) as unknown as AnySeal[]

/** Recovery with a passkey whose answer on this device does not open its existing seal. */
export const PASSKEY_ANSWERS_DIFFERENTLY_HERE =
  'Your passkey answers differently on this device than on the one your vault key was set up on, so using ' +
  'it here would lock that device out. Nothing was changed. Choose a new passphrase instead, or recover on ' +
  'the computer you set your key up on.'

export function hasRecoveryCode(ks: VaultKeysetOut | null | undefined): boolean {
  return Boolean(ks?.exists) && sealsOf(ks!).some((s) => s.alg === 'recovery')
}

/** A recovery code for the person, ready but not yet stored: show `code`
 *  ONCE, then `commit` stores its seal (replacing any earlier one). */
export interface PreparedRecovery {
  code: string
  commit: () => Promise<VaultKeysetOut>
}

export async function prepareRecoveryCode(me: Unlocked): Promise<PreparedRecovery> {
  if (!me.scalar) throw new Error('Unlock your vault key again to make a recovery code.')
  const r = randomBytes(32)
  // Carries the RSA key when this unlock reached it (zk-v3 §4): the recovery code then opens both.
  const seal = await newRecoverySeal(me.scalar, me.userId, r, me.rsa?.pkcs8)
  return {
    code: recoveryCode(r),
    commit: async () => {
      const ks = await getKeyset()
      const keep = sealsOf(ks).filter((s) => s.alg !== 'recovery')
      return putKeyset({ public_jwk: ks.public_jwk as Record<string, unknown>,
                         seals: [...keep, seal] as unknown as Record<string, unknown>[] })
    },
  }
}

/**
 * Does this recovery code open your key? Opened here, in the browser, and then
 * thrown away — nothing is saved or sent. `'malformed'` is a typo the parser
 * can name (`detail`); `'wrong'` is a well-formed code for some other key.
 */
export async function checkRecoveryCode(code: string):
    Promise<{ result: 'works' | 'wrong' | 'malformed' | 'none'; detail?: string }> {
  let r: Uint8Array
  try {
    r = parseRecoveryCode(code)
  } catch (e) {
    return { result: 'malformed', detail: e instanceof Error ? e.message : '' }
  }
  const ks = await getKeyset()
  const seal = sealsOf(ks).find((s): s is PersonRecoverySeal => s.alg === 'recovery')
  if (!ks.exists || !seal) return { result: 'none' }
  try {
    const { kek, info } = await recoverySealKek(seal, ks.user_id, r)
    const o = await openWithKek(seal, kek, info)
    o.scalar.fill(0)
    o.pkcs8?.fill(0)
    return { result: 'works' }
  } catch {
    return { result: 'wrong' }
  }
}

/**
 * Lost every passkey (and the passphrase)? The recovery code opens the key;
 * it is then sealed again — under a passkey touched now (which also steps up),
 * or under a new passphrase + Secret Key (the caller must have stepped up, e.g.
 * by registering a new passkey). Returns the Secret Key's code for a passphrase.
 */
export async function recoverVaultKey(code: string, how: { passkey: true } | { passphrase: string }):
    Promise<{ keyset: VaultKeysetOut; secretKey?: string }> {
  const ks = await getKeyset()
  const seal = sealsOf(ks).find((s): s is PersonRecoverySeal => s.alg === 'recovery')
  if (!ks.exists || !seal) throw new Error('You have no recovery code on file.')
  let o: OpenedSeal
  try {
    const { kek, info } = await recoverySealKek(seal, ks.user_id, parseRecoveryCode(code))
    o = await openWithKek(seal, kek, info)
  } catch {
    throw new Error('That recovery code does not open your vault key.')
  }
  const scalar = o.scalar
  // The seal made below carries the RSA key too, when the keyset has one.
  const pkcs8 = (await rsaOf(ks, o).catch(() => undefined))?.pkcs8
  await rememberSelf(ks.user_id, ks.public_jwk as Jwk, scalar).catch(() => undefined)
  const pub = ks.public_jwk as Record<string, unknown>
  if ('passkey' in how) {
    const touch = await assertWithPrf(ks.prf_input)
    if (!touch.prf) throw new PrfUnsupportedError()
    // A synced passkey can answer differently on another device (1Password on Android vs on a Mac).
    // Replacing its seal with this device's answer would lock out the device it was made on.
    const old = prfSeals(ks).find((s) => s.cred === touch.cred)
    const opensWith = async (prf: Uint8Array) => prfSealKek(old!, ks.user_id, prf)
      .then(({ kek, info }) => openWithKek(old!, kek, info)).then(() => true, () => false)
    // A seal keyed with an EMPTY PRF output (the old 1Password-extension misread) is replaced: that heals it.
    if (old && !(await opensWith(touch.prf)) && !(await opensWith(new Uint8Array(0)))) {
      throw new Error(PASSKEY_ANSWERS_DIFFERENTLY_HERE)
    }
    const added = await newPrfSeal(scalar, ks.user_id, touch.cred, touch.prf, pkcs8)
    const keep = sealsOf(ks).filter((s) => !(s.alg === 'prf' && s.cred === touch.cred))
    return { keyset: await putKeyset({ public_jwk: pub, seals: [...keep, added] as unknown as Record<string, unknown>[] }) }
  }
  const problem = passphraseProblem(how.passphrase)
  if (problem) throw new Error(problem)
  const sk = randomBytes(16)
  const added = await newPassphraseSeal(scalar, ks.user_id, how.passphrase, sk, pkcs8)
  const keep = sealsOf(ks).filter((s) => s.alg !== '2skd')
  const keyset = await putKeyset({ public_jwk: pub, seals: [...keep, added] as unknown as Record<string, unknown>[] })
  const skCode = secretKeyCode(sk)
  rememberSecretKey(ks.user_id, skCode)
  return { keyset, secretKey: skCode }
}

/** The old key's signature over the new one, when the person could open the old key: keepers
 *  then give the new key every vault the old one had, and no admin is asked. */
async function successionFrom(old: Unlocked | null | undefined, newPub: { x?: string; y?: string }) {
  return old?.scalar ? { succession: await signSuccession({ ...old, scalar: old.scalar }, newPub) } : {}
}

/** The apps' keys to carry to the new vault key, opened; `leave`: replace it even where an app's data is then lost. */
export interface KeepApps { open: OpenAppKey[]; leave: boolean }

/** The keyset write's app copies: each wrapped to the key being made, and stored with it in one step, since for
 *  the only holder of an app's key there must be no moment without a copy. */
async function appsMember(apps: KeepApps | undefined, ks: VaultKeysetOut, pub: { x?: string; y?: string }, rsa: RsaKey | null,
                          binding: Record<string, unknown> | undefined) {
  if (!apps) return {}
  const me: Target = { kind: 'member', target: ks.user_id, publicJwk: pub, ecdhJkt: '',
                       ...(rsa ? { rsa: { publicJwk: rsa.publicJwk, kid: rsa.kid, binding } } : {}),
                       ...(ks.kem_algs ? { kemAlgs: ks.kem_algs } : {}) }
  return { app_copies: await wrapAppKeys(apps.open, me), leave_app_data: apps.leave }
}

/** Create the keyset with ONE passkey touch — which also steps up — and hand
 *  it back unlocked, so the flow that needed it goes on without a second
 *  prompt. Throws PrfUnsupportedError when the passkey gives no PRF. `old`: the
 *  key it replaces, unlocked, to vouch for the new one (`successionFrom`). */
export async function createVaultKeyWithPasskey(replace = false, allow?: string[], old?: Unlocked | null, apps?: KeepApps):
    Promise<{ keyset: VaultKeysetOut; me: Unlocked }> {
  const ks = await getKeyset()
  // The RSA key (zk-v3 §4) is made while the person touches their passkey.
  const rsaP = startRsaKey()
  const prfCapable = (ks.passkeys ?? []).filter((p) => p.prf_enabled === true).map((p) => p.credential_id)
  const touch = await assertWithPrf(ks.prf_input, { allow: allow ?? (prfCapable.length ? prfCapable : undefined) })
  if (!touch.prf) throw new PrfUnsupportedError()
  const pair = await generateKeyPair()
  const rsa = await rsaP
  const seal = await newPrfSeal(pair.scalar, ks.user_id, touch.cred, touch.prf, rsa?.pkcs8)
  const bound = await rsaMember(rsa, pair.scalar, pair.publicJwk, ks.user_id)
  const keyset = await putKeyset({ public_jwk: pair.publicJwk as unknown as Record<string, unknown>,
                                   seals: [seal as unknown as Record<string, unknown>], replace,
                                   ...(await successionFrom(old, pair.publicJwk)), ...bound,
                                   ...(await appsMember(apps, ks, pair.publicJwk, rsa, bound.rsa?.binding)) })
  return { keyset, me: await unlockedFrom(pair.scalar, ks.user_id, pair.publicJwk, rsa ?? undefined) }
}

/** The RSA key a new keyset is made with, generated while the person touches their passkey or
 *  types their passphrase (it takes seconds). Null when this browser cannot make one: the
 *  keyset is then made as before, and the next unlock makes the RSA key. */
function startRsaKey(): Promise<RsaKey | null> {
  return generateRsaKey().catch(() => null)
}

/** The keyset write's `rsa` member: the new RSA key bound by the new P-256 key. Its only seal
 *  carries it (v3), so no stash is needed. */
async function rsaMember(rsa: RsaKey | null, scalar: Uint8Array, pub: { x?: string; y?: string }, userId: string) {
  if (!rsa) return {}
  return { rsa: { public_jwk: rsa.publicJwk as unknown as Record<string, unknown>,
                  binding: (await bindRsaKey(scalar, pub, userId, rsa.kid)) as unknown as Record<string, unknown> } }
}

/** Create the keyset sealed by the passkey the person touches (PRF). */
export async function setUpVaultKey(replace = false): Promise<VaultKeysetOut> {
  return (await createVaultKeyWithPasskey(replace)).keyset
}

/** Create the keyset sealed by a passphrase + a new Secret Key, unlocked. The
 *  Secret Key's code is to show ONCE (the Emergency Kit); it is also
 *  remembered in this browser. */
export async function createVaultKeyWithPassphrase(passphrase: string, replace = false, old?: Unlocked | null, apps?: KeepApps):
    Promise<{ keyset: VaultKeysetOut; secretKey: string; me: Unlocked }> {
  const problem = passphraseProblem(passphrase)
  if (problem) throw new Error(problem)
  const ks = await getKeyset()
  const rsaP = startRsaKey()
  const pair = await generateKeyPair()
  const sk = randomBytes(16)
  const rsa = await rsaP
  const seal = await newPassphraseSeal(pair.scalar, ks.user_id, passphrase, sk, rsa?.pkcs8)
  const bound = await rsaMember(rsa, pair.scalar, pair.publicJwk, ks.user_id)
  const keyset = await putKeyset({ public_jwk: pair.publicJwk as unknown as Record<string, unknown>,
                                   seals: [seal as unknown as Record<string, unknown>], replace,
                                   ...(await successionFrom(old, pair.publicJwk)), ...bound,
                                   ...(await appsMember(apps, ks, pair.publicJwk, rsa, bound.rsa?.binding)) })
  const code = secretKeyCode(sk)
  rememberSecretKey(ks.user_id, code)
  return { keyset, secretKey: code, me: await unlockedFrom(pair.scalar, ks.user_id, pair.publicJwk, rsa ?? undefined) }
}

/** Create the keyset sealed by a passphrase + a new Secret Key. */
export async function setUpVaultKeyWithPassphrase(passphrase: string, replace = false):
    Promise<{ keyset: VaultKeysetOut; secretKey: string }> {
  const { keyset, secretKey } = await createVaultKeyWithPassphrase(passphrase, replace)
  return { keyset, secretKey }
}

/** Seal the vault key for one more passkey: unlock, then touch the new one. */
export async function addPasskeyToVaultKey(prompt: UnlockPrompt): Promise<VaultKeysetOut> {
  const ks = await getKeyset()
  const o = await openKeysetSeal(ks, prompt)
  const scalar = o.scalar
  const pkcs8 = (await rsaOf(ks, o).catch(() => undefined))?.pkcs8
  await rememberSelf(ks.user_id, ks.public_jwk as Jwk, scalar).catch(() => undefined)
  const unsealed = (ks.passkeys ?? []).filter((p) => !p.sealed).map((p) => p.credential_id)
  const touch = await assertWithPrf(ks.prf_input, { allow: unsealed })
  if (!touch.prf) throw new PrfUnsupportedError()
  if (prfSeals(ks).some((s) => s.cred === touch.cred)) throw new Error('That passkey already holds your vault key.')
  const added = await newPrfSeal(scalar, ks.user_id, touch.cred, touch.prf, pkcs8)
  return putKeyset({ public_jwk: ks.public_jwk as Record<string, unknown>,
                     seals: [...((ks.seals ?? []) as Record<string, unknown>[]), added as unknown as Record<string, unknown>] })
}

/** Add (or replace) the passphrase seal: unlock, then seal under a passphrase
 *  and a NEW Secret Key, shown once. */
export async function addPassphraseToVaultKey(prompt: UnlockPrompt, passphrase: string):
    Promise<{ keyset: VaultKeysetOut; secretKey: string }> {
  const problem = passphraseProblem(passphrase)
  if (problem) throw new Error(problem)
  const ks = await getKeyset()
  const o = await openKeysetSeal(ks, prompt)
  const scalar = o.scalar
  const pkcs8 = (await rsaOf(ks, o).catch(() => undefined))?.pkcs8
  await rememberSelf(ks.user_id, ks.public_jwk as Jwk, scalar).catch(() => undefined)
  const sk = randomBytes(16)
  const added = await newPassphraseSeal(scalar, ks.user_id, passphrase, sk, pkcs8)
  const keep = ((ks.seals ?? []) as unknown as AnySeal[]).filter((s) => s.alg !== '2skd')
  const keyset = await putKeyset({ public_jwk: ks.public_jwk as Record<string, unknown>,
                                   seals: [...keep, added] as unknown as Record<string, unknown>[] })
  const code = secretKeyCode(sk)
  rememberSecretKey(ks.user_id, code)
  return { keyset, secretKey: code }
}


/**
 * The person's vault key, unlocked, for a flow that needs it — created on the
 * spot when they have none, with as few touches as their passkeys allow:
 * one PRF touch (which also steps up), or a replacement passkey first when
 * theirs predates PRF. `null` when a passphrase setup is the only way left
 * (the caller shows it inline). `replaced` lists passkeys an upgrade made
 * redundant, for the caller to offer deleting.
 */
export async function vaultKeyForFlow(browser: boolean | null, prompt: UnlockPrompt):
    Promise<{ me: Unlocked; replaced: KeysetPasskey[] } | null> {
  const ks = await getKeyset()
  if (ks.exists && ks.public_jwk) {
    return { me: (await stepUpAndUnlock(ks)) ?? (await unlockVaultKey(prompt, ks)), replaced: [] }
  }
  const passkeys = ks.passkeys ?? []
  const route = vaultKeyRoute(passkeys, browser)
  if (route === 'passphrase') return null
  let allow: string[] | undefined
  let replaced: KeysetPasskey[] = []
  if (route === 'upgrade') {
    const old = passkeys.find((p) => p.prf_enabled !== true)
    const fresh = await upgradePasskey(old?.label || defaultLabel())
    if (fresh.prf_enabled !== true) return null
    allow = [fresh.credential_id]
    replaced = passkeys.filter((p) => p.prf_enabled !== true && p.credential_id !== fresh.credential_id)
  }
  try {
    return { me: (await createVaultKeyWithPasskey(false, allow)).me, replaced }
  } catch (e) {
    if (e instanceof PrfUnsupportedError) return null
    throw e
  }
}

export type KeysetPasskey = NonNullable<VaultKeysetOut['passkeys']>[number]


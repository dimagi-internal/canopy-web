/**
 * Approve the new key of machines I already approved (`fleet.new_key`) with ONE passkey touch, for
 * every organisation the request names (docs/architecture/vault.md).
 *
 * The touch made on the approval's own challenge also opens my vault key. Then this browser:
 *   1. checks, for each organisation, the machines' proof that the key is theirs (`charterVouch.ts`).
 *      One that does not check out stops everything: nothing is signed or sent;
 *   2. signs each key into the approval I already gave (`charterRsa.ts`) and sends the signatures
 *      with the assertion: the server stores all of them with the approval, or none;
 *   3. writes the approval into the vaults I can open (`charterVaults.ts`).
 */
import { beginPasskeyApproval, finishPasskeyApproval, type ApprovalCard } from '@/api/approvals'
import type { FleetCharterOfferOut, FleetCharterVaultOut } from '@/api/runnerFleets'
import type { VaultKeysetOut } from '@/api/vault'
import { signCharterRsa } from './charterRsa'
import { writeIntoVaults, writeMine, type VaultsLeft } from './charterVaults'
import { vouchedFor, type VouchedCharter } from './charterVouch'
import { touchWithPrf } from './prf'
import type { RsaJwk } from './registry'
import { prfCreds, unlockWithTouch, type Unlocked } from './userKey'

export class FleetNewKeyError extends Error {}

export const NOT_PROVEN = 'Your browser could not confirm that this key belongs to the machines you approved, so '
  + 'nothing was approved. The machines send fresh proof every few hours; if this happens again, tell the fleet’s owner.'

export interface FleetNewKeyDeps {
  keyset: () => Promise<VaultKeysetOut>
  offers: () => Promise<FleetCharterOfferOut[]>
  vaults: (tree: string | null) => Promise<FleetCharterVaultOut[]>
  /** The passphrase route, for a keyset no passkey opens. */
  unlockByPassphrase: (ks: VaultKeysetOut) => Promise<Unlocked>
  progress: (text: string) => void
  begin?: typeof beginPasskeyApproval
  touch?: typeof touchWithPrf
  unlock?: typeof unlockWithTouch
  finish?: typeof finishPasskeyApproval
  write?: typeof writeIntoVaults
}

type Signed = { offer: FleetCharterOfferOut; charter: string; by_jkt: string; sig: string }

/** My signature over the new key of each of `charters`, every proof checked before any is made. */
export async function signNewKeys(me: Unlocked, offers: readonly FleetCharterOfferOut[], charters: readonly string[]):
    Promise<Signed[]> {
  if (!me.scalar) throw new FleetNewKeyError('Unlock your vault key again to approve this.')
  const mine = charters.map((id) => offers.find((o) => o.mine?.id === id))
  if (!charters.length || mine.some((o) => !o)) {
    throw new FleetNewKeyError('Your approval of these machines changed since this was asked. Reload the page.')
  }
  const rows = mine as FleetCharterOfferOut[]
  for (const o of rows) {
    if (!(await vouchedFor(me, o.mine as unknown as VouchedCharter, o.ecdh_public_jwk as { x?: string; y?: string },
                           o.rsa_kid ?? '', o.rsa_public_jwk as unknown as RsaJwk))) throw new FleetNewKeyError(NOT_PROVEN)
  }
  const { scalar } = me
  return Promise.all(rows.map(async (o) => {
    const c = o.mine as unknown as VouchedCharter & { id: string }
    return { offer: o, charter: c.id,
             ...(await signCharterRsa(scalar, me.publicJwk, c, o.rsa_kid ?? '', o.rsa_public_jwk as unknown as RsaJwk)) }
  }))
}

/** The decided request, and the vaults the approval was not written into. */
export interface NewKeyApproved { card: ApprovalCard; left: VaultsLeft }

export async function approveFleetNewKey(cardId: number, charters: readonly string[], comment: string,
                                         deps: FleetNewKeyDeps): Promise<NewKeyApproved> {
  const begin = deps.begin ?? beginPasskeyApproval
  const touch = deps.touch ?? touchWithPrf
  const unlock = deps.unlock ?? unlockWithTouch
  const finish = deps.finish ?? finishPasskeyApproval
  const write = deps.write ?? writeIntoVaults
  const [ks, offers] = await Promise.all([deps.keyset(), deps.offers()])
  if (!ks.exists) throw new FleetNewKeyError('Set up your vault key first (Settings → Security).')
  const creds = prfCreds(ks)
  // No passkey opens this keyset: the passphrase first, so no challenge waits while it is typed.
  let me = creds.length ? null : await deps.unlockByPassphrase(ks)
  let touched = await touch(await begin(cardId), ks.prf_input, creds.length ? { allow: creds } : {})
  if (!me) {
    me = await unlock(ks, touched)
    if (!me) {
      // The passkey touched did not open the key (no PRF here): passphrase, then a fresh challenge.
      me = await deps.unlockByPassphrase(ks)
      touched = await touch(await begin(cardId), ks.prf_input)
    }
  }
  const signed = await signNewKeys(me, offers, charters)
  const card = await finish(cardId, touched.credential, {
    comment, attachment: { signatures: signed.map(({ charter, by_jkt, sig }) => ({ charter, by_jkt, sig })) } })
  const left: VaultsLeft = { skipped: [], failed: [] }
  if (card.status !== 'done') return { card, left }
  for (const { offer, sig } of signed) {
    const root = offer.tree_root
    try {
      const some = await write(await deps.vaults(offer.tree ?? null), me, writeMine(me, (c) => c.rsa_sig === sig),
        (done, total) => deps.progress(`Approved. Updating vault ${done} of ${total} for ${root}. Keep this page open.`))
      left.skipped.push(...some.skipped)
      left.failed.push(...some.failed)
    } catch {
      left.failed.push(`every vault of ${root}`)
    }
  }
  return { card, left }
}

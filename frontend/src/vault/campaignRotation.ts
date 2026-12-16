/**
 * A rotation campaign asks the holders of a vault's key to give it a fresh one
 * (docs/architecture/vault-crypto.md § Rotation campaigns). canopy-web cannot: only a holder can
 * make the next key. So when a holder opens the vault here and the campaign says it is due
 * (`ZkStateOut.rotation.due`), this browser rotates it, with nothing asked of the person
 * beyond the unlock the rotation needs anyway.
 *
 * The rows already carry what the campaign allows (`kem_algs`); a holder no allowed alg
 * reaches is `blocked` and left out (`agentKeyOps.rotateWith`), never given an older kind of
 * copy. canopy-web refuses anything else, and two browsers racing make one rotation (the
 * second is refused on the key version).
 */
import { reportRotationEntry, type ZkStateOut } from '@/api/vault'

/** The campaign wants this vault rotated now, and `userId` holds a copy of its current key. */
export function campaignRotationDue(state: ZkStateOut | null | undefined, userId: string | number | null | undefined):
    boolean {
  if (!state?.rotation?.due || userId == null || state.kv === 0) return false
  return state.wraps.some((w) => w.kind === 'member' && w.kv === state.kv && w.target === String(userId))
}

/** What the vault page says while it rotates for a campaign. */
export function campaignRotationText(state: ZkStateOut): string {
  const r = state.rotation
  if (!r) return ''
  const left = r.lacking?.length ?? 0
  const out = left && r.required
    ? ` ${left} holder${left === 1 ? '' : 's'} without a key of an allowed kind will be left out until they have one.`
    : ''
  return `This vault's key is being changed (rotation campaign: ${r.reason}).${out}`
}

/** Run `rotate` for the campaign's entry, telling the campaign it started and, if it fails, why. */
export async function rotateForCampaign<T>(state: ZkStateOut, rotate: () => Promise<T>): Promise<T> {
  const entry = state.rotation?.entry
  if (entry) await reportRotationEntry(entry, 'started').catch(() => undefined)
  try {
    return await rotate()
  } catch (e) {
    if (entry) await reportRotationEntry(entry, 'failed', e instanceof Error ? e.message : String(e)).catch(() => undefined)
    throw e
  }
}

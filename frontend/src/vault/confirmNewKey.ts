/**
 * Confirming a person's NEW vault key, for every vault they wait in, in one passkey touch.
 *
 * No keeper passes a vault's key to a changed key (it is also what a swapped one looks
 * like); a person who manages the vault must, and their grant is the confirmation: it
 * records the key in the keepers' record, so keepers trust it from then on
 * (`recordGranted`). The confirm page is where the admin has checked the fingerprint with
 * the person by another channel — the PersonTrustPrompt rule for a changed key, typed
 * once for all vaults — so this grants each vault through the ordinary grant path
 * (`grantPending` / `grantWorkspaceVaultPending`), narrowed to that one person and to
 * the key confirmed: a vault that names any other key for them is refused, not granted.
 */
import { getWorkspaceVaultZk, getZkState, type ZkTargetOut } from '@/api/vault'
import { grantPending } from './agentVault'
import { pinPerson } from './trust'
import type { Unlock, Unlocked } from './userKey'
import { grantWorkspaceVaultPending } from './workspaceVault'
import { jkt } from './zk'

export interface ConfirmVault {
  kind: string
  vault_id: string
  agent?: string | null
  name: string
}

export interface ConfirmResult {
  vault_id: string
  name: string
  /** `granted`: they now hold a copy; `already`: nothing was waiting (re-running is safe);
   *  `failed`: see `error`. */
  outcome: 'granted' | 'already' | 'failed'
  error?: string
}

type Jwk = { x?: string; y?: string }

/** Grant `person` every vault in `vaults` whose waiting key is exactly `person.jkt` (the
 *  key the admin confirmed). One unlock (one passkey touch) for all of them. */
export async function confirmNewKeyAndGrant(
  person: { userId: number; email: string; jkt: string },
  vaults: readonly ConfirmVault[],
  unlock: Unlock,
): Promise<ConfirmResult[]> {
  let opened: Promise<Unlocked> | null = null
  const once: Unlock = () => (opened = opened ?? unlock())
  const uid = String(person.userId)
  const results: ConfirmResult[] = []
  // First, so the one passkey touch that opens my key is also the step-up every vault's
  // zero-knowledge reads and writes below need (`useVaultUnlock`): no second prompt.
  if (vaults.length) await once()
  for (const v of vaults) {
    const row = { vault_id: v.vault_id, name: v.name }
    try {
      const agent = v.kind === 'agent' ? v.agent ?? '' : ''
      const state = agent ? await getZkState(agent) : await getWorkspaceVaultZk(v.vault_id)
      const waiting = state.pending.find((t) => t.kind === 'member' && t.target === uid)
      if (!waiting || !waiting.public_jwk) {
        results.push({ ...row, outcome: 'already' })
        continue
      }
      // The key this vault would wrap to, recomputed here: never the server's word for it.
      const key = waiting.public_jwk as Jwk
      if ((await jkt(key)) !== person.jkt) {
        throw new Error('This vault names a different key for them than the one you confirmed. Nothing was granted.')
      }
      const only = (t: ZkTargetOut) => t.kind === 'member' && t.target === uid
        && (t.public_jwk as Jwk | null)?.x === key.x && (t.public_jwk as Jwk | null)?.y === key.y
      if (agent) await grantPending(agent, once, only)
      else await grantWorkspaceVaultPending(v.vault_id, await once(), only)
      results.push({ ...row, outcome: 'granted' })
    } catch (e) {
      results.push({ ...row, outcome: 'failed', error: e instanceof Error ? e.message : 'Could not grant it' })
    }
  }
  // This browser trusts their new key from now on, as it would after the per-vault prompt.
  if (results.some((r) => r.outcome === 'granted')) pinPerson(uid, person.jkt, person.email)
  return results
}

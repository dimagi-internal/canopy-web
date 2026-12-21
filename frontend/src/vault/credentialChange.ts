/**
 * Approve an agent's request to change its own vault (`agent.credential_change`) with ONE passkey
 * touch, writing each value under the agent's vault key (docs/architecture/vault.md § How a value
 * enters a vault).
 *
 * The request's values were sealed, when it was filed, to everyone who may read the agent; the
 * approver manages the vault, so to them too. The touch made on the approval's own challenge also
 * yields the PRF output that opens the approver's vault key. Then, before the challenge lapses:
 *   1. open the approver's copy of the agent's vault key (`openVk`);
 *   2. open each sealed value (`openSealedValue`) and encrypt it under the vault key (`zk1`,
 *      `encryptValue`, bound to agent, name and kv);
 *   3. send the assertion with those values (`attachment`): the server checks and stores them in
 *      the approval's transaction, so a request is never approved without them.
 * canopy-web sees only ciphertext. A keyset with no passkey seal opens with the passphrase first.
 */
import { beginPasskeyApproval, finishPasskeyApproval, type ApprovalCard } from '@/api/approvals'
import type { CredentialChangeSealedOut, VaultKeysetOut, ZkStateOut } from '@/api/vault'
import { openVk } from './agentVault'
import { touchWithPrf } from './prf'
import { openSealedValue } from './registry'
import { prfCreds, unlockWithTouch, type Unlocked } from './userKey'
import { encryptValue } from './zk'

export class CredentialChangeError extends Error {}

export interface CredentialChangeDeps {
  keyset: () => Promise<VaultKeysetOut>
  /** The agent's vault: its id, kv and the approver's wrap. */
  state: () => Promise<ZkStateOut>
  /** The request's values, as sealed when it was filed. */
  sealed: () => Promise<CredentialChangeSealedOut>
  /** The passphrase route, for a keyset no passkey opens. */
  unlockByPassphrase: (ks: VaultKeysetOut) => Promise<Unlocked>
  begin?: typeof beginPasskeyApproval
  touch?: typeof touchWithPrf
  unlock?: typeof unlockWithTouch
  finish?: typeof finishPasskeyApproval
}

/** Each sealed value opened with `me` and encrypted under the vault key. */
function refuseRotated(state: ZkStateOut, sealed: CredentialChangeSealedOut): void {
  if (sealed.kv !== state.kv) {
    throw new CredentialChangeError('The agent\'s vault key was rotated after this was asked, so it cannot be '
      + 'approved: the agent asks again.')
  }
}

export async function underVaultKey(state: ZkStateOut, sealed: CredentialChangeSealedOut, me: Unlocked):
    Promise<{ kv: number; values: { name: string; value_zk: string }[] }> {
  refuseRotated(state, sealed)
  let vk: Uint8Array
  try {
    vk = await openVk(state, me)
  } catch {
    throw new CredentialChangeError('You hold no copy of this agent\'s vault key, so your browser cannot write '
      + 'these values under it. Someone who manages the vault grants you a copy on the agent\'s vault page.')
  }
  const values = []
  for (const [name, stored] of Object.entries(sealed.values)) {
    let plain: string
    try {
      plain = await openSealedValue(stored, state.agent_id, name, 'member', me.userId, me)
    } catch {
      throw new CredentialChangeError(`${name} was not sealed to your vault key, so your browser cannot open it. `
        + 'Another manager of the vault approves it, or the agent asks again.')
    }
    values.push({ name, value_zk: await encryptValue(vk, state.agent_id, name, state.kv, plain) })
  }
  return { kv: state.kv, values }
}

/** Approve credential change `cardId` with ONE passkey touch, its values written under the vault key. */
export async function approveCredentialChange(cardId: number, comment: string, deps: CredentialChangeDeps):
    Promise<ApprovalCard> {
  const begin = deps.begin ?? beginPasskeyApproval
  const touch = deps.touch ?? touchWithPrf
  const unlock = deps.unlock ?? unlockWithTouch
  const finish = deps.finish ?? finishPasskeyApproval
  const [ks, state, sealed] = await Promise.all([deps.keyset(), deps.state(), deps.sealed()])
  if (!ks.exists) throw new CredentialChangeError('Set up your vault key first (Settings → Security).')
  refuseRotated(state, sealed)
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
  const attachment = await underVaultKey(state, sealed, me)
  return finish(cardId, touched.credential, { comment, attachment })
}

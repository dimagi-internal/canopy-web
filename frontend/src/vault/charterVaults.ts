/** Writing my approval of a fleet into the vaults of an organisation: a keeper counts it for a
 *  vault only inside that vault's own signed record (`record.ts`). Used by the fleet's page and by
 *  the approval of a fleet's new key. */
import type { FleetCharterVaultOut } from '@/api/runnerFleets'
import { changeAgentRecord, withMyCharters } from './agentKeyOps'
import type { RecordBody, RecordCharter } from './record'
import type { Unlocked } from './userKey'
import { changeWorkspaceRecord } from './workspaceVault'

/** Vaults written at once: each is a read, a signature and a write (about a second apiece). */
const PARALLEL = 4

/** What writing into the vaults left undone: `skipped`, those I may not write (I hold no copy
 *  of the key, or am not an owner or admin of the vault); `failed`, those I may write but the
 *  write did not go through. */
export interface VaultsLeft { skipped: string[]; failed: string[] }

/** Write a change into the signed record of every vault I may change: in parallel, reporting
 *  progress. Each agent's vault is reached in its own workspace, so one organisation's page
 *  writes into the vaults of another tree the fleet serves. */
export async function writeIntoVaults(
  vaults: readonly FleetCharterVaultOut[], me: Unlocked,
  change: (v: FleetCharterVaultOut) => (body: RecordBody, revoked: string[]) => Promise<void> | void,
  progress: (done: number, total: number) => void,
): Promise<VaultsLeft> {
  const left: VaultsLeft = { skipped: [], failed: [] }
  let next = 0
  let done = 0
  const one = async (v: FleetCharterVaultOut) => {
    if (!(v.held && ['owner', 'admin'].includes(v.role ?? ''))) {
      left.skipped.push(v.name)
    } else {
      const ok = v.kind === 'agent'
        ? await changeAgentRecord(v.slug ?? '', me, change(v), v.workspace || undefined)
        : await changeWorkspaceRecord(v.vault_id ?? '', me, change(v))
      if (!ok) left.failed.push(v.name)
    }
    progress(++done, vaults.length)
  }
  await Promise.all(Array.from({ length: Math.min(PARALLEL, vaults.length) }, async () => {
    while (next < vaults.length) await one(vaults[next++])
  }))
  return left
}

/** My approvals as canopy-web hands them back, each checked against my key. `has`: the one this
 *  write is for. A vault it did not reach is listed as not written, never counted as done: one
 *  whose record refuses it (its fleet was removed there, `revoked`) would drop it on saving. */
export const writeMine = (me: Unlocked, has: (c: RecordCharter) => boolean) =>
  (v: FleetCharterVaultOut) => async (body: RecordBody, revoked: string[] = []) => {
    await withMyCharters(me, v.kind === 'agent' ? { agent: v.slug } : { vault: v.vault_id })(body)
    if (!body.charters.some((c) => has(c) && !revoked.includes(c.sig))) {
      throw new Error('the approval did not come back from canopy-web, or this vault refuses it')
    }
  }

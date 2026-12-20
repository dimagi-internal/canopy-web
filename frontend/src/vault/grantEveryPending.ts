/**
 * Grant every pending copy, across every vault I manage, with ONE unlock of my vault key.
 *
 * Each vault is granted by its own Grant pending (`grantPending` for an agent's vault,
 * `grantWorkspaceVaultPending` for a workspace vault): the same wrapping, the same
 * endorsements and keepers' record, the same server checks. It is narrowed (`only`) to the
 * targets the plan showed before the passkey touch, so it never grants more than the plan
 * said, nor more than the vault's own button would.
 */
import type { MyVaultGrantOut, ZkStateOut, ZkTargetOut } from '@/api/vault'
import { keyFlowError } from './prf'
import { grantPending, grantWorkspaceVaultPending, targetOf, type Unlock, type Unlocked } from './operations'

const keyOf = (t: { kind: string; target: string }) => `${t.kind}:${t.target}`

/** What one vault's row will grant, said before the touch. `grantable`: wrapped by this run.
 *  `held`: shown, but not wrapped (no copy can be made to it now: `blocked`). */
export interface VaultPlan {
  vault: MyVaultGrantOut
  grantable: readonly ZkTargetOut[]
  held: readonly ZkTargetOut[]
}

export function planOf(vault: MyVaultGrantOut): VaultPlan {
  const pending = vault.pending ?? []
  const grantable = vault.can_grant ? pending.filter((t) => targetOf(t) !== null) : []
  const ok = new Set(grantable.map(keyOf))
  return { vault, grantable, held: pending.filter((t) => !ok.has(keyOf(t))) }
}

export interface VaultGrantResult {
  vault: MyVaultGrantOut
  /** Given a copy by this run. */
  granted: readonly ZkTargetOut[]
  /** Still waiting after it (each named in `why`). */
  waiting: readonly ZkTargetOut[]
  /** Why this vault is still blocked, in words ("" when nothing is left waiting). */
  why: string
}

/** A pending target, in words: a machine by its runner (and fleet), a person by email. */
export function targetLabel(t: ZkTargetOut): string {
  if (t.kind === 'member') return t.email || 'a person'
  const name = t.runner_name || t.label || 'a machine'
  return t.fleet_name ? `${name} (${t.fleet_name} fleet)` : name
}

export function reasonText(v: MyVaultGrantOut): string {
  const who = v.granters?.length ? ` ${v.granters.join(', ')} can grant it.` : ' Nobody who manages it holds a copy.'
  if (v.reason === 'no_copy') return `You hold no copy of its current key.${who}`
  if (v.reason === 'not_agent_admin') return `You manage its vault but are not an owner or admin of the agent.${who}`
  return ''
}

const heldText = (held: readonly ZkTargetOut[]) =>
  held.map((t) => `${targetLabel(t)}: ${t.blocked ? `no copy can be made to it now (${t.blocked})` : 'its key cannot be wrapped to'}`).join('; ')

/** Grant each vault's planned targets, one after another, from one unlock (`unlockOnce`,
 *  asked at most once and only if some vault has something to grant). A failure on one vault
 *  is recorded and the rest go on. `onResult` reports each vault as it is done. */
export async function grantEveryPending(plans: readonly VaultPlan[], unlockOnce: Unlock,
                                        onResult?: (r: VaultGrantResult) => void): Promise<VaultGrantResult[]> {
  let opened: Promise<Unlocked> | null = null
  let unlockFailed = false
  const unlock: Unlock = () => (opened = opened ?? unlockOnce().catch((e: unknown) => {
    unlockFailed = true
    throw e
  }))
  const out: VaultGrantResult[] = []
  for (const p of plans) {
    const v = p.vault
    let r: VaultGrantResult
    if (!p.grantable.length) {
      r = { vault: v, granted: [], waiting: v.pending ?? [],
            why: v.can_grant ? heldText(p.held) : reasonText(v) }
    } else {
      const want = new Set(p.grantable.map(keyOf))
      const only = (t: ZkTargetOut) => want.has(keyOf(t))
      try {
        const after: ZkStateOut = v.kind === 'agent' && v.agent
          ? await grantPending(v.agent, unlock, only)
          : await grantWorkspaceVaultPending(v.vault_id, await unlock(), only)
        const left = new Set(after.pending.map(keyOf))
        const granted = p.grantable.filter((t) => !left.has(keyOf(t)))
        const waiting = (v.pending ?? []).filter((t) => left.has(keyOf(t)))
        const refused = waiting.filter((t) => want.has(keyOf(t)))
        const why = [refused.length ? `canopy-web still lists ${refused.map(targetLabel).join(', ')} as waiting` : '',
                     p.held.length ? heldText(p.held) : ''].filter(Boolean).join('; ')
        r = { vault: v, granted, waiting, why }
      } catch (e) {
        r = { vault: v, granted: [], waiting: v.pending ?? [], why: keyFlowError(e, 'Could not grant it') }
        // The unlock itself failed (cancelled, wrong passkey): nothing else can be granted.
        if (unlockFailed) {
          out.push(r)
          onResult?.(r)
          for (const rest of plans.slice(plans.indexOf(p) + 1)) {
            const s: VaultGrantResult = { vault: rest.vault, granted: [], waiting: rest.vault.pending ?? [],
                        why: 'Not tried: your vault key was not unlocked.' }
            out.push(s)
            onResult?.(s)
          }
          return out
        }
      }
    }
    out.push(r)
    onResult?.(r)
  }
  return out
}

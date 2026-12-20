/**
 * Grant every pending copy, across every vault I manage, with ONE unlock of my vault key.
 *
 * Each vault is granted by its own Grant pending (`grantPending` for an agent's vault,
 * `grantWorkspaceVaultPending` for a workspace vault): the same wrapping, the same
 * endorsements and keepers' record, the same server checks, every call pinned to the vault's
 * own workspace. It is narrowed (`only`) to the targets the plan showed before the passkey
 * touch, so it never grants more than the plan said, nor more than the vault's own button would.
 *
 * Nothing in the run waits on a person once it has started: the unlock and the passkey
 * step-up are asked for up front, once, and prompts are held for the rest of the run. Each
 * vault has `timeoutMs` to finish; one that does not is recorded as failed and the run goes
 * on, so no one vault holds up the others.
 */
import type { MyVaultGrantOut, ZkStateOut, ZkTargetOut } from '@/api/vault'
import { getStepUpStatus } from '@/api/passkeys'
import { ApiError } from '@/api/problem'
import { holdStepUpPrompts, requestStepUp, STEP_UP_REQUIRED } from '@/auth/stepUp'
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
  /** The grant was tried and did not finish (an error, or no answer in time): worth a retry. */
  failed: boolean
}

/** How long one vault's grant may take: its reads, the wrapping and its writes. */
export const VAULT_TIMEOUT_MS = 45_000
/** The step-up asked for up front must have at least this long left, or it is asked again. */
export const STEP_UP_MARGIN_MS = 4 * 60_000

export interface GrantRunOptions {
  /** Each vault's result, as it arrives. */
  onResult?: (r: VaultGrantResult) => void
  /** The vault being granted now: its place in `plans` and how many there are. */
  onStart?: (vault: MyVaultGrantOut, index: number, total: number) => void
  /** Asked once, after the unlock and before any vault: the passkey step-up every write of
   *  the run needs (`freshStepUp`). */
  stepUp?: () => Promise<void>
  timeoutMs?: number
}

/** A step-up with at least `marginMs` left, asked for (once) only when there is none: the
 *  unlock's own passkey touch usually is one. */
export async function freshStepUp(marginMs = STEP_UP_MARGIN_MS): Promise<void> {
  const s = await getStepUpStatus().catch(() => null)
  if (s?.active && s.until && Date.parse(s.until) - Date.now() > marginMs) return
  await requestStepUp({ hasPasskey: s?.has_passkey ?? true })
}

class TimedOut extends Error {}

/** `run`, given `ms` to finish: past it, its requests are cancelled (`signal`) and it is
 *  given up as timed out, so a retry never queues behind a request still in flight. */
function within<T>(run: (signal: AbortSignal) => Promise<T>, ms: number): Promise<T> {
  const ctl = new AbortController()
  let timer: ReturnType<typeof setTimeout> | undefined
  const late = new Promise<never>((_, reject) => {
    timer = setTimeout(() => {
      ctl.abort()
      reject(new TimedOut())
    }, ms)
  })
  return Promise.race([run(ctl.signal), late]).finally(() => clearTimeout(timer))
}

function failure(e: unknown, ms: number): string {
  if (e instanceof TimedOut) {
    return `No answer within ${Math.round(ms / 1000)} s, so it was left and the rest went on. Retry it.`
  }
  if (e instanceof ApiError && e.code === 'zk_vault_busy') {
    return 'Another change to this vault was in progress, so it was left and the rest went on. Retry it.'
  }
  if (e instanceof ApiError && e.code === STEP_UP_REQUIRED) {
    return 'Your passkey confirmation ran out before this vault. Retry it: it asks once more.'
  }
  return keyFlowError(e, 'Could not grant it')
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

/** Grant each vault's planned targets, one after another, from one unlock (`unlockOnce`) and
 *  one step-up (`opts.stepUp`), both asked before the first vault and only if some vault has
 *  something to grant. A failure or a timeout on one vault is recorded and the rest go on. */
export async function grantEveryPending(plans: readonly VaultPlan[], unlockOnce: Unlock,
                                        opts: GrantRunOptions = {}): Promise<VaultGrantResult[]> {
  const ms = opts.timeoutMs ?? VAULT_TIMEOUT_MS
  const out: VaultGrantResult[] = []
  const report = (r: VaultGrantResult) => {
    out.push(r)
    opts.onResult?.(r)
  }
  const unplanned = (p: VaultPlan): VaultGrantResult => ({
    vault: p.vault, granted: [], waiting: p.vault.pending ?? [], failed: false,
    why: p.vault.can_grant ? heldText(p.held) : reasonText(p.vault) })
  if (!plans.some((p) => p.grantable.length)) {
    plans.forEach((p) => report(unplanned(p)))
    return out
  }
  let me: Unlocked
  try {
    me = await unlockOnce()
    await opts.stepUp?.()
  } catch (e) {
    // The unlock or the step-up was refused (cancelled, wrong passkey): nothing can be granted.
    const why = `Not tried: ${keyFlowError(e, 'your vault key was not unlocked')}`
    for (const p of plans) report(p.grantable.length ? { ...unplanned(p), why, failed: true } : unplanned(p))
    return out
  }
  const unlock: Unlock = async () => me
  const release = holdStepUpPrompts()
  try {
    for (const [i, p] of plans.entries()) {
      const v = p.vault
      if (!p.grantable.length) {
        report(unplanned(p))
        continue
      }
      opts.onStart?.(v, i, plans.length)
      const want = new Set(p.grantable.map(keyOf))
      const only = (t: ZkTargetOut) => want.has(keyOf(t))
      try {
        const after: ZkStateOut = await within((signal) => (v.kind === 'agent' && v.agent
          ? grantPending(v.agent, unlock, only, v.workspace, signal)
          : grantWorkspaceVaultPending(v.vault_id, me, only, v.workspace, signal)), ms)
        const left = new Set(after.pending.map(keyOf))
        const granted = p.grantable.filter((t) => !left.has(keyOf(t)))
        const waiting = (v.pending ?? []).filter((t) => left.has(keyOf(t)))
        const refused = waiting.filter((t) => want.has(keyOf(t)))
        const why = [refused.length ? `canopy-web still lists ${refused.map(targetLabel).join(', ')} as waiting` : '',
                     p.held.length ? heldText(p.held) : ''].filter(Boolean).join('; ')
        report({ vault: v, granted, waiting, why, failed: false })
      } catch (e) {
        report({ vault: v, granted: [], waiting: v.pending ?? [], why: failure(e, ms), failed: true })
      }
    }
  } finally {
    release()
  }
  return out
}

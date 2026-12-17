import { useEffect, useState, type JSX } from 'react'
import { useSearchParams } from 'react-router-dom'
import { Button, StatusBadge } from 'canopy-ui/ui'

import {
  getFleetCharter,
  getFleetCharterVaults,
  signFleetCharter,
  type FleetCharterVaultOut,
  withdrawFleetCharter,
  type FleetCharterOfferOut,
} from '@/api/runnerFleets'
import { usePolled } from '@/hooks/usePolled'
import { changeAgentRecord, withMyCharters } from '@/vault/agentKeyOps'
import { unlockVaultKey } from '@/vault/operations'
import { addCharter, type RecordBody, type RecordCharter } from '@/vault/record'
import { changeWorkspaceRecord } from '@/vault/workspaceVault'
import { useUnlockPrompt } from '@/vault/UnlockPrompt'
import { signCharter } from '@/vault/zk'
import type { Unlocked } from '@/vault/userKey'

const POLL_MS = 60_000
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
  change: (v: FleetCharterVaultOut) => (body: RecordBody) => Promise<void> | void,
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

/** One approval of the fleet for an organisation's vaults (`apps/harness/fleet_charters.py`).
 *  The primary path is `canopy fleet approve <fleet>` on the person's laptop: it reads the
 *  fleet key from KMS with their own AWS sign-in and opens this page with that key's
 *  thumbprint (`?kms=`, `&tree=`), and Approve signs only for that key. Comparing the
 *  fingerprint by eye is the optional manual check. The person signs with their own vault
 *  key; keepers then give the fleet every vault whose record holds the approval. */
export function FleetCharter({ fleetId }: { fleetId: string }): JSX.Element | null {
  const { data, error, refresh } = usePolled(() => getFleetCharter(fleetId), { ms: POLL_MS, deps: [fleetId] })
  const unlocker = useUnlockPrompt()
  const [matched, setMatched] = useState<Record<string, boolean>>({})
  const [busy, setBusy] = useState<string | null>(null)
  const [note, setNote] = useState<string | null>(null)
  const [failed, setFailed] = useState<string | null>(null)
  const [remaining, setRemaining] = useState<string[]>([])
  const [notWritten, setNotWritten] = useState<string[]>([])
  // Leaving while the approval is being written into the vaults stops it part way.
  useEffect(() => {
    if (busy === null) return
    const stay = (e: BeforeUnloadEvent) => { e.preventDefault() }
    window.addEventListener('beforeunload', stay)
    return () => window.removeEventListener('beforeunload', stay)
  }, [busy])
  const [params] = useSearchParams()
  // The fleet key `canopy fleet approve` read from KMS, for the tree it names ("own": the fleet's own).
  const kms = params.get('kms') ?? ''
  const kmsTree = params.get('tree') ?? 'own'

  if (!data && !error) return null
  const keyOf = (o: FleetCharterOfferOut) => o.tree ?? 'own'
  const fromKms = (o: FleetCharterOfferOut) => (kms && kmsTree === keyOf(o) ? kms : '')

  const approve = async (o: FleetCharterOfferOut) => {
    setBusy(keyOf(o))
    setFailed(null)
    setNote(null)
    try {
      const me = await unlockVaultKey(unlocker.prompt)
      if (!me.scalar) throw new Error('Unlock your vault key again to approve the fleet.')
      // Sign what the page shows NOW (a fresh issued_at), after checking the key it names.
      const [fresh] = (await getFleetCharter(fleetId)).filter((x) => keyOf(x) === keyOf(o))
      if (!fresh || fresh.ecdh_jkt !== o.ecdh_jkt) throw new Error('The fleet key changed while you were comparing it. Compare it again.')
      if (fromKms(o) && fresh.ecdh_jkt !== fromKms(o)) throw new Error('This is not the fleet key KMS holds. Nothing was approved.')
      const { by_jkt, sig } = await signCharter(me.scalar, me.publicJwk, fresh, fresh.ecdh_public_jwk as { x?: string; y?: string })
      await signFleetCharter(fleetId, { tree: o.tree ?? null, issued_at: fresh.issued_at, by_jkt, sig })
      // A keeper counts the approval for a vault only inside that vault's own signed record:
      // write it into every vault of the organisation I can open.
      const charter: RecordCharter = {
        tree_root: fresh.tree_root, fleet_id: fresh.fleet_id, ecdh_jkt: fresh.ecdh_jkt, aws_account: fresh.aws_account,
        role_arn: fresh.role_arn, owner: fresh.owner, issued_at: fresh.issued_at, scope: 'tree', by: me.userId,
        by_email: '', by_jkt, by_public_jwk: { kty: 'EC', crv: 'P-256', x: me.publicJwk.x, y: me.publicJwk.y }, sig,
      }
      await writeEverywhere(o, me, () => addCharter(charter), fresh.tree_root)
      await refresh()
    } catch (e) {
      setFailed(e instanceof Error ? e.message : 'Could not approve the fleet')
    } finally {
      setBusy(null)
    }
  }

  const writeEverywhere = async (o: FleetCharterOfferOut, me: Unlocked,
                                  change: (v: FleetCharterVaultOut) => (body: RecordBody) => Promise<void> | void,
                                  root: string) => {
    setRemaining([])
    setNotWritten([])
    let vaults: FleetCharterVaultOut[]
    try {
      vaults = await getFleetCharterVaults(fleetId, o.tree ?? null)
    } catch (e) {
      throw new Error(`Could not list the vaults of ${root}: ${e instanceof Error ? e.message : 'unknown error'}. ` +
        'Nothing was written into them; try again.')
    }
    const left = await writeIntoVaults(vaults, me, change, (done, total) =>
      setNote(`Writing the approval into vault ${done} of ${total} of ${root}. Keep this page open.`))
    setRemaining(left.skipped)
    setNotWritten(left.failed)
    const written = vaults.length - left.skipped.length - left.failed.length
    setNote(`Approved for ${written} of ${vaults.length} vaults of ${root}.` +
      (left.skipped.length ? ' An owner or admin who holds a copy of each vault listed below approves the fleet here too.' : ''))
    if (left.failed.length) {
      setFailed(`The approval could not be written into ${left.failed.length === 1 ? 'this vault' : 'these vaults'}: ` +
        `${left.failed.join(', ')}. Press "Write my approval into every vault" to try again.`)
    }
  }

  // My approval, written again into every vault I may change: one that was missed (the page
  // closed part way, or a vault made since) gets it; the others keep the same one.
  const finish = async (o: FleetCharterOfferOut) => {
    setBusy(keyOf(o))
    setFailed(null)
    setNote(null)
    try {
      const me = await unlockVaultKey(unlocker.prompt)
      if (!me.scalar) throw new Error('Unlock your vault key again to write the approval.')
      await writeEverywhere(o, me, (v) => withMyCharters(me, v.kind === 'agent' ? { agent: v.slug } : { vault: v.vault_id }),
        o.tree_root)
      await refresh()
    } catch (e) {
      setFailed(e instanceof Error ? e.message : 'Could not write the approval')
    } finally {
      setBusy(null)
    }
  }

  const withdraw = async (o: FleetCharterOfferOut) => {
    setBusy(keyOf(o))
    setFailed(null)
    try {
      await withdrawFleetCharter(fleetId, o.tree ?? null)
      await refresh()
    } catch (e) {
      setFailed(e instanceof Error ? e.message : 'Could not withdraw the approval')
    } finally {
      setBusy(null)
    }
  }

  return (
    <section aria-label="Organisation approval" data-testid="fleet-charter">
      <h3 className="text-[15px] font-semibold text-foreground">Approved for your organisation&rsquo;s vaults</h3>
      <p className="mb-2 mt-0.5 text-[12px] text-muted-foreground">
        Approving writes the approval into every vault of the organisation you hold a copy of; keepers then give
        those vaults to the fleet with nobody asked again. Withdrawing it gives each of them a fresh key without
        the fleet. To approve, run <code>canopy fleet approve {'<fleet>'}</code> on your laptop: it reads the fleet
        key from KMS with your own AWS sign-in and brings you back here to approve exactly that key. Comparing the
        fingerprint below with the one <code>fleet.sh up</code> printed is an optional manual check.
      </p>
      {!data && error && <p className="text-[13px] text-destructive">{error.message}</p>}
      {data?.map((o) => (
        <div key={keyOf(o)} className="mb-3 rounded-md border border-border p-3 text-[13px]" data-testid={`fleet-charter-${keyOf(o)}`}>
          <div className="flex items-center justify-between gap-2">
            <div className="font-medium">{o.tree_root}</div>
            {o.charters.length
              ? <StatusBadge tone="success">Approved by {o.charters.map((c) => c.by_email).join(', ')}</StatusBadge>
              : <StatusBadge tone="warning">Not approved</StatusBadge>}
          </div>
          <div className="mt-2 text-[12px] text-muted-foreground">Fleet key fingerprint (P-256, the original key)</div>
          <div className="font-mono text-[14px] tracking-wide" data-testid="fleet-charter-fingerprint">{o.fingerprint}</div>
          <div className="mt-1 text-[12px] text-muted-foreground">
            AWS account {o.aws_account || 'unknown'} · role {o.role_arn} · owner {o.owner}
          </div>
          {fromKms(o) && (fromKms(o) === o.ecdh_jkt
            ? <p className="mt-2 text-[12px] text-foreground" data-testid="fleet-charter-kms-match">
                Your laptop read this fleet&rsquo;s key from KMS with your AWS sign-in: it is this key.
              </p>
            : <p className="mt-2 text-[12px] text-destructive" data-testid="fleet-charter-kms-mismatch">
                The key shown here is not the one your laptop read from KMS. Do not approve it.
              </p>)}
          {o.can_sign && !o.mine && !(fromKms(o) && fromKms(o) !== o.ecdh_jkt) && (
            <div className="mt-2 flex flex-wrap items-center gap-3">
              {!fromKms(o) && (
                <label className="flex items-center gap-2 text-[12px]">
                  <input type="checkbox" checked={!!matched[keyOf(o)]}
                         onChange={(e) => setMatched({ ...matched, [keyOf(o)]: e.target.checked })}
                         data-testid="fleet-charter-match" />
                  I compared the fingerprint with what <code>fleet.sh up</code> printed
                </label>
              )}
              <Button size="sm" disabled={!(fromKms(o) || matched[keyOf(o)]) || busy !== null} onClick={() => void approve(o)}
                      data-testid="fleet-charter-approve">
                {busy === keyOf(o) ? 'Approving…' : `Approve for ${o.tree_root}`}
              </Button>
            </div>
          )}
          {!o.can_sign && !o.charters.length && (
            <p className="mt-2 text-[12px] text-muted-foreground">
              An admin of {o.tree_root} with a vault key approves this, from this page.
            </p>
          )}
          {o.mine && (
            <div className="mt-2 flex flex-wrap items-center gap-3">
              <Button size="sm" variant="outline" disabled={busy !== null} onClick={() => void finish(o)}
                      data-testid="fleet-charter-finish">
                {busy === keyOf(o) ? 'Writing…' : 'Write my approval into every vault'}
              </Button>
              <Button size="sm" variant="outline" disabled={busy !== null} onClick={() => void withdraw(o)}
                      data-testid="fleet-charter-withdraw">
                Withdraw approval
              </Button>
            </div>
          )}
        </div>
      ))}
      {unlocker.element}
      {note && <p className="mt-1 text-[12px] text-muted-foreground" data-testid="fleet-charter-note">{note}</p>}
      {remaining.length > 0 && (
        <ul className="mt-1 list-disc pl-5 text-[12px] text-muted-foreground" data-testid="fleet-charter-remaining">
          {remaining.map((n) => <li key={n}>{n}</li>)}
        </ul>
      )}
      {failed && <p className="mt-1 text-[12px] text-destructive" data-testid="fleet-charter-error">{failed}</p>}
      {notWritten.length > 0 && (
        <ul className="mt-1 list-disc pl-5 text-[12px] text-destructive" data-testid="fleet-charter-failed">
          {notWritten.map((n) => <li key={n}>{n}</li>)}
        </ul>
      )}
    </section>
  )
}

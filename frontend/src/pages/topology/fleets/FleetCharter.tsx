import { useState, type JSX } from 'react'
import { Button, StatusBadge } from 'canopy-ui/ui'

import {
  getFleetCharter,
  listFleetAgents,
  signFleetCharter,
  withdrawFleetCharter,
  type FleetCharterOfferOut,
} from '@/api/runnerFleets'
import { usePolled } from '@/hooks/usePolled'
import { recordSelf } from '@/vault/agentKeyOps'
import { unlockVaultKey } from '@/vault/operations'
import { useUnlockPrompt } from '@/vault/UnlockPrompt'
import { signCharter } from '@/vault/zk'

const POLL_MS = 60_000

/** One approval of the fleet for an organisation's vaults (`apps/harness/fleet_charters.py`).
 *  The person compares the fleet key's fingerprint with the one `fleet.sh up` printed, then
 *  signs with their own vault key. Keepers then give the fleet every vault of the
 *  organisation, agents made later included, and check the signature themselves. */
export function FleetCharter({ fleetId }: { fleetId: string }): JSX.Element | null {
  const { data, error, refresh } = usePolled(() => getFleetCharter(fleetId), { ms: POLL_MS, deps: [fleetId] })
  const unlocker = useUnlockPrompt()
  const [matched, setMatched] = useState<Record<string, boolean>>({})
  const [busy, setBusy] = useState<string | null>(null)
  const [note, setNote] = useState<string | null>(null)
  const [failed, setFailed] = useState<string | null>(null)

  if (!data && !error) return null
  const keyOf = (o: FleetCharterOfferOut) => o.tree ?? 'own'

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
      const { by_jkt, sig } = await signCharter(me.scalar, me.publicJwk, fresh, fresh.ecdh_public_jwk as { x?: string; y?: string })
      await signFleetCharter(fleetId, { tree: o.tree ?? null, issued_at: fresh.issued_at, by_jkt, sig })
      // Keepers act on my approval for a vault only once that vault's record knows my key:
      // record it now in each vault of this fleet's agents I hold a copy of.
      const agents = (await listFleetAgents(fleetId).catch(() => [])).filter((a) => a.tree === fresh.tree_root)
      let recorded = 0
      for (const a of agents) if (await recordSelf(a.slug, me)) recorded++
      setNote(`Approved. Keepers will give the fleet each vault of ${fresh.tree_root}` +
        (recorded ? ` (your key is recorded in ${recorded} of them).` : '.'))
      await refresh()
    } catch (e) {
      setFailed(e instanceof Error ? e.message : 'Could not approve the fleet')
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
        One approval lets the fleet open the secrets of every agent in the organisation, including agents added
        later, with nobody asked again. Compare the fingerprint below with the one <code>fleet.sh up</code> printed
        before you approve.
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
          <div className="mt-2 text-[12px] text-muted-foreground">Fleet key fingerprint</div>
          <div className="font-mono text-[14px] tracking-wide" data-testid="fleet-charter-fingerprint">{o.fingerprint}</div>
          <div className="mt-1 text-[12px] text-muted-foreground">
            AWS account {o.aws_account || 'unknown'} · role {o.role_arn} · owner {o.owner}
          </div>
          {o.can_sign && !o.mine && (
            <div className="mt-2 flex flex-wrap items-center gap-3">
              <label className="flex items-center gap-2 text-[12px]">
                <input type="checkbox" checked={!!matched[keyOf(o)]}
                       onChange={(e) => setMatched({ ...matched, [keyOf(o)]: e.target.checked })}
                       data-testid="fleet-charter-match" />
                The fingerprint matches what <code>fleet.sh up</code> printed
              </label>
              <Button size="sm" disabled={!matched[keyOf(o)] || busy !== null} onClick={() => void approve(o)}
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
            <div className="mt-2">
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
      {failed && <p className="mt-1 text-[12px] text-destructive" data-testid="fleet-charter-error">{failed}</p>}
    </section>
  )
}

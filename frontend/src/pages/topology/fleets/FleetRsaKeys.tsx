import { useState, type JSX } from 'react'
import { Button, StatusBadge } from 'canopy-ui/ui'

import { approveFleetRsaKey, type RunnerFleetOut } from '@/api/runnerFleets'
import { Td, Th, Tr } from '@/components/DataTable'

/**
 * The RSA-4096 key each organisation's machines hold beside their ECDH key (its `-ecdh` stack
 * makes it in KMS; docs/runbooks/runner-rsa-keys.md). Shown only once a key exists: a fleet
 * whose stack made none reads as before. A key added after the fleet was approved waits for one
 * approval — its owner's here, an admin of the organisation's root on that tree's approve page.
 */
export function FleetRsaKeys({ fleet, onSaved }: {
  fleet: RunnerFleetOut
  onSaved: (f: RunnerFleetOut) => void
}): JSX.Element | null {
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const rows = [
    { key: 'own', workspace: fleet.workspace, has: !!fleet.has_rsa_key, fingerprint: fleet.rsa_fingerprint ?? '',
      waiting: !!fleet.rsa_waiting, own: true, approveUrl: '' },
    ...(fleet.trees ?? []).filter((t) => t.status !== 'retired').map((t) => ({
      key: t.id, workspace: t.workspace, has: !!t.has_rsa_key, fingerprint: t.rsa_fingerprint ?? '',
      waiting: !!t.rsa_waiting, own: false, approveUrl: t.approve_url,
    })),
  ].filter((r) => r.has)
  if (rows.length === 0) return null

  async function approve() {
    setBusy(true)
    setError(null)
    try {
      onSaved(await approveFleetRsaKey(fleet.id))
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Something went wrong')
    } finally {
      setBusy(false)
    }
  }

  return (
    <section>
      <h3 className="text-[15px] font-semibold text-foreground">RSA-4096 keys: replacing the P-256 keys above</h3>
      <p className="mb-2 mt-0.5 text-[12px] text-muted-foreground">
        Same job as the fleet key above: opening the vaults this fleet is approved for. Canopy is moving every
        vault to RSA-4096, so until that finishes the fleet holds both keys and each organisation has two
        fingerprints, which are meant to differ. Both keys live in AWS KMS. Compare the fingerprint here with
        the RSA one <code>fleet.sh keys</code> (or <code>fleet.sh up</code>) printed from KMS before you approve it.
      </p>
      <div className="overflow-x-auto">
        <table className="w-full text-[13px]" data-testid="fleet-rsa-keys">
          <thead className="text-left text-[12px] text-muted-foreground">
            <Tr rule="bottom">
              <Th density="roomy-gap">Workspace</Th><Th density="roomy-gap">Fingerprint</Th>
              <Th density="roomy-gap">Status</Th>
            </Tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <Tr rule="bottom" key={r.key}>
                <Td density="roomy-gap" tone="foreground">{r.workspace}</Td>
                <Td density="roomy-gap"><span className="font-mono text-[12px]">{r.fingerprint}</span></Td>
                <Td density="roomy-gap">
                  {!r.waiting && <StatusBadge tone="success">Approved</StatusBadge>}
                  {r.waiting && r.own && (
                    <Button type="button" size="sm" disabled={busy} onClick={() => void approve()}>
                      {busy ? 'Approving…' : 'Approve'}
                    </Button>
                  )}
                  {r.waiting && !r.own && (
                    <span className="text-[12px] text-muted-foreground">
                      <StatusBadge tone="warning">Needs approval</StatusBadge>{' '}
                      an admin of {r.workspace} approves it on <a href={r.approveUrl} className="text-primary hover:underline">its page</a>
                    </span>
                  )}
                </Td>
              </Tr>
            ))}
          </tbody>
        </table>
      </div>
      {error && <p className="mt-2 text-[13px] text-destructive">{error}</p>}
    </section>
  )
}

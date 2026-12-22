import { useEffect, useState, type JSX } from 'react'
import { useSearchParams } from 'react-router-dom'
import { Button, StatusBadge } from 'canopy-ui/ui'

import {
  getFleetCharter,
  getFleetCharterVaults,
  signFleetCharter,
  signFleetCharterRsa,
  type FleetCharterVaultOut,
  withdrawFleetCharter,
  type FleetCharterOfferOut,
} from '@/api/runnerFleets'
import { usePolled } from '@/hooks/usePolled'
import { useVaultUnlock } from '@/vault/useVaultUnlock'
import { signCharterRsa } from '@/vault/charterRsa'
import { writeIntoVaults, writeMine } from '@/vault/charterVaults'
import { vouchedFor, type VouchedCharter } from '@/vault/charterVouch'
import { NOT_PROVEN } from '@/vault/fleetNewKey'
import type { RsaJwk } from '@/vault/registry'
import { fingerprint, signCharter } from '@/vault/zk'
import type { Unlocked } from '@/vault/userKey'

const POLL_MS = 60_000
/** One approval of the fleet for an organisation's vaults (`apps/harness/fleet_charters.py`).
 *  The primary path is `canopy fleet approve <fleet>` on the person's laptop: it reads the
 *  fleet's keys from KMS with their own AWS sign-in and opens this page with their
 *  thumbprints (`?kms=`, `&kmsrsa=`, `&tree=`), and Approve signs only for those keys. Comparing
 *  the fingerprints by eye is the optional manual check. The person signs with their own vault
 *  key; keepers then give the fleet every vault whose record holds the approval. A new key of a fleet
 *  I already approved needs neither: its machines vouch for it (`vault/charterVouch.ts`). */
export function FleetCharter({ fleetId }: { fleetId: string }): JSX.Element | null {
  const { data, error, refresh } = usePolled(() => getFleetCharter(fleetId), { ms: POLL_MS, deps: [fleetId] })
  const { unlock, element } = useVaultUnlock()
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
  const kmsRsa = params.get('kmsrsa') ?? ''
  const kmsTree = params.get('tree') ?? 'own'

  if (!data && !error) return null
  const keyOf = (o: FleetCharterOfferOut) => o.tree ?? 'own'
  /** The keys a tick was for: it never carries over to others. The fingerprints shown are worked out here
   *  from the names the signatures cover, never taken from canopy-web's own text. */
  const compared = (o: FleetCharterOfferOut) => `${keyOf(o)}|${o.ecdh_jkt}|${o.rsa_kid ?? ''}`
  const fromKms = (o: FleetCharterOfferOut) => (kms && kmsTree === keyOf(o) ? kms : '')
  const rsaFromKms = (o: FleetCharterOfferOut) => (kmsRsa && kmsTree === keyOf(o) ? kmsRsa : '')
  /** The fleet has an RSA key my approval (if any) does not cover. */
  const needsRsa = (o: FleetCharterOfferOut) => !!o.rsa_kid && o.mine?.rsa_kid !== o.rsa_kid
  /** Every key KMS was read for is the key canopy-web names. */
  const matchesKms = (o: FleetCharterOfferOut) =>
    (!fromKms(o) || fromKms(o) === o.ecdh_jkt) && (!rsaFromKms(o) || rsaFromKms(o) === o.rsa_kid)
  /** A fleet I approved before it had this key: its machines vouch for it and my browser checks that,
   *  so its fingerprint is never compared by eye. Without a vouch (or KMS's word) it waits for one. */
  const byVouch = (o: FleetCharterOfferOut) => !!o.mine && needsRsa(o) && !rsaFromKms(o)
  /** I replaced my vault key since: nothing can be added to an approval the old one signed. */
  const oldKey = (o: FleetCharterOfferOut) => o.mine?.signer_key_current === false
  const vouched = (o: FleetCharterOfferOut) => !!o.mine?.rsa_vouch && o.mine.rsa_vouch_kid === o.rsa_kid
  /** A fleet I never approved, that KMS was not read for: I compare its fingerprints myself. */
  const byEye = (o: FleetCharterOfferOut) => !o.mine && (!fromKms(o) || (needsRsa(o) && !rsaFromKms(o)))

  // One approval, one passkey touch: my signature over the fleet's original key (unless I approved it
  // before the fleet had an RSA key: that one stays as it is), and one over its RSA key, bound to it.
  const approve = async (o: FleetCharterOfferOut) => {
    setBusy(keyOf(o))
    setFailed(null)
    setNote(null)
    try {
      const me = await unlock()
      if (!me.scalar) throw new Error('Unlock your vault key again to approve the fleet.')
      // Sign what the page shows NOW (a fresh issued_at), after checking the keys it names.
      const now = async () => (await getFleetCharter(fleetId)).find((x) => keyOf(x) === keyOf(o))
      let fresh = await now()
      if (!fresh || fresh.ecdh_jkt !== o.ecdh_jkt || fresh.rsa_kid !== o.rsa_kid) {
        throw new Error('The fleet\u2019s keys changed while you were comparing them. Compare them again.')
      }
      // What was asked of me (nothing, for a vouched key; a comparison, for a new fleet) was decided from
      // the page's copy: a different approval of mine now must not skip either check.
      if (fresh.mine?.id !== o.mine?.id || fresh.mine?.sig !== o.mine?.sig || (byEye(fresh) && !matched[compared(o)])) {
        throw new Error('Your approval of this fleet changed since the page loaded. Reload it. Nothing was approved.')
      }
      if (!matchesKms(fresh)) throw new Error('This is not the fleet key KMS holds. Nothing was approved.')
      if (byVouch(fresh) && !(await vouchedFor(me, fresh.mine as unknown as VouchedCharter,
                                               fresh.ecdh_public_jwk as { x?: string; y?: string }, fresh.rsa_kid ?? '',
                                               fresh.rsa_public_jwk as unknown as RsaJwk))) throw new Error(NOT_PROVEN)
      if (!fresh.mine) {
        const { by_jkt, sig } = await signCharter(me.scalar, me.publicJwk, fresh, fresh.ecdh_public_jwk as { x?: string; y?: string })
        await signFleetCharter(fleetId, { tree: o.tree ?? null, issued_at: fresh.issued_at, by_jkt, sig })
        fresh = { ...fresh, mine: { ...((await now())?.mine as NonNullable<FleetCharterOfferOut['mine']>), by_jkt, sig } }
      }
      const mine = fresh.mine as NonNullable<FleetCharterOfferOut['mine']>
      let rsaSig = ''
      if (needsRsa(fresh)) {
        const signed = await signCharterRsa(me.scalar, me.publicJwk, { ...fresh, sig: mine.sig ?? '' }, fresh.rsa_kid ?? '',
          fresh.rsa_public_jwk as unknown as RsaJwk)
        rsaSig = signed.sig
        await signFleetCharterRsa(fleetId, { tree: o.tree ?? null, rsa_kid: fresh.rsa_kid ?? '', ...signed })
      }
      // A keeper counts the approval for a vault only inside that vault's own signed record:
      // write it into every vault of the organisation I can open.
      await writeEverywhere(o, me, writeMine(me, (c) => c.sig === mine.sig && (!rsaSig || c.rsa_sig === rsaSig)), o.tree_root)
      await refresh()
    } catch (e) {
      setFailed(e instanceof Error ? e.message : 'Could not approve the fleet')
    } finally {
      setBusy(null)
    }
  }

  const writeEverywhere = async (o: FleetCharterOfferOut, me: Unlocked,
                                  change: ReturnType<typeof writeMine>,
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
        `${left.failed.join(', ')}. Press "Write my approval into every vault" to try again. ` +
        'If it keeps failing, withdraw your approval, wait a few minutes for the vaults to catch up, then approve the fleet again.')
    }
  }

  // My approval, written again into every vault I may change: one that was missed (the page
  // closed part way, or a vault made since) gets it; the others keep the same one.
  const finish = async (o: FleetCharterOfferOut) => {
    setBusy(keyOf(o))
    setFailed(null)
    setNote(null)
    try {
      const me = await unlock()
      if (!me.scalar) throw new Error('Unlock your vault key again to write the approval.')
      await writeEverywhere(o, me, writeMine(me, (c) => c.sig === o.mine?.sig &&
        (!o.mine?.rsa_sig || c.rsa_sig === o.mine.rsa_sig)), o.tree_root)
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
        those vaults to the fleet, and nobody is asked about the fleet&rsquo;s keys again. Withdrawing it gives each of them a fresh key without
        the fleet. A new key of a fleet you already approved needs only your passkey. To approve a new fleet, run <code>canopy fleet approve {'<fleet>'}</code> on your laptop: it reads the
        fleet&rsquo;s keys from KMS with your own AWS sign-in and brings you back here to approve exactly those keys.
        Comparing the fingerprints below with the ones <code>fleet.sh up</code> printed is an optional manual check.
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
          <div className="font-mono text-[14px] tracking-wide" data-testid="fleet-charter-fingerprint">{fingerprint(o.ecdh_jkt)}</div>
          {o.rsa_kid && (
            <>
              <div className="mt-2 text-[12px] text-muted-foreground">Fleet key fingerprint (RSA-4096, the new key)</div>
              <div className="font-mono text-[14px] tracking-wide" data-testid="fleet-charter-rsa-fingerprint">{fingerprint(o.rsa_kid)}</div>
            </>
          )}
          <div className="mt-1 text-[12px] text-muted-foreground">
            AWS account {o.aws_account || 'unknown'} · role {o.role_arn} · owner {o.owner}
          </div>
          {(fromKms(o) || rsaFromKms(o)) && (matchesKms(o)
            ? <p className="mt-2 text-[12px] text-foreground" data-testid="fleet-charter-kms-match">
                Your laptop read this fleet&rsquo;s {rsaFromKms(o) ? 'keys' : 'key'} from KMS with your AWS
                sign-in: {rsaFromKms(o) ? 'they are these keys' : 'it is this key'}.
              </p>
            : <p className="mt-2 text-[12px] text-destructive" data-testid="fleet-charter-kms-mismatch">
                A key shown here is not the one your laptop read from KMS. Do not approve it.
              </p>)}
          {o.can_sign && o.mine && needsRsa(o) && (
            <p className="mt-2 text-[12px] text-foreground" data-testid="fleet-charter-rsa-needed">
              Your approval covers the original key only. Approve the fleet&rsquo;s new key too, once for every
              agent of {o.tree_root}; until then each agent&rsquo;s approver is asked about it.
              {oldKey(o)
                ? ' You replaced your vault key since you approved it: withdraw the approval, wait a few minutes, then approve the fleet again.'
                : byVouch(o) && (vouched(o)
                ? ' The machines sent proof that it is theirs, which your browser checks before it approves.'
                : ' Waiting for the machines to prove it is theirs; this usually takes a few minutes.')}
            </p>
          )}
          {o.can_sign && (!o.mine || needsRsa(o)) && matchesKms(o) && !oldKey(o) && (!byVouch(o) || vouched(o)) && (
            <div className="mt-2 flex flex-wrap items-center gap-3">
              {byEye(o) && (
                <label className="flex items-center gap-2 text-[12px]">
                  <input type="checkbox" checked={!!matched[compared(o)]}
                         onChange={(e) => setMatched({ ...matched, [compared(o)]: e.target.checked })}
                         data-testid="fleet-charter-match" />
                  <span>I compared {o.rsa_kid ? 'both fingerprints' : 'the fingerprint'} with
                    what <code>fleet.sh up</code> printed</span>
                </label>
              )}
              <Button size="sm" disabled={(byEye(o) && !matched[compared(o)]) || busy !== null} onClick={() => void approve(o)}
                      data-testid="fleet-charter-approve">
                {busy === keyOf(o) ? 'Approving…' : o.mine ? `Approve the new key for ${o.tree_root}` : `Approve for ${o.tree_root}`}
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
      {element}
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

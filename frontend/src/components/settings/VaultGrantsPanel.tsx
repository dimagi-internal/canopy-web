import { useCallback, useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { Button } from 'canopy-ui/ui'
import { getMyVaultGrants, type MyVaultGrantOut } from '@/api/vault'
import { scopedPath, vaultHref, VAULT_GRANTS_PATH } from '@/lib/scopedLinks'
import { unlockVaultKey } from '@/vault/operations'
import { useUnlockPrompt } from '@/vault/UnlockPrompt'
import {
  freshStepUp,
  grantEveryPending,
  planOf,
  reasonText,
  targetLabel,
  type VaultGrantResult,
  type VaultPlan,
} from '@/vault/grantEveryPending'

const vaultPage = (v: MyVaultGrantOut) =>
  v.kind === 'agent' && v.agent ? scopedPath(v.workspace, `/agents/${v.agent}/settings/security#cred-zk`)
    : vaultHref(v.workspace, v.vault_id)

const KIND = { device: 'machine', member: 'person' } as const

/**
 * Grant every pending copy (`/settings/vault-grants`): every vault you manage where a machine
 * or a person waits for a copy of its key, granted together with ONE unlock of your vault key.
 * Before the touch it says vault by vault who will be given a copy; during the run, which
 * vault it is granting now and each result as it arrives; after it, which are still blocked
 * and why, and a retry of just the vaults that failed. Each vault is granted exactly as its
 * own Grant pending grants (`vault/grantEveryPending`), and none can hold up the rest.
 */
export function VaultGrantsPanel() {
  const unlocker = useUnlockPrompt()
  const [plans, setPlans] = useState<VaultPlan[] | null>(null)
  const [failed, setFailed] = useState('')
  const [busy, setBusy] = useState(false)
  const [results, setResults] = useState<Record<string, VaultGrantResult>>({})
  const [now, setNow] = useState<{ id: string; name: string; n: number; of: number } | null>(null)
  const fetchPlans = useCallback(async () => (await getMyVaultGrants()).vaults.map(planOf), [])
  const load = useCallback(() => {
    setFailed('')
    fetchPlans()
      .then(setPlans)
      .catch((e) => { setPlans([]); setFailed(e instanceof Error ? e.message : 'Could not load the vaults waiting on you') })
  }, [fetchPlans])
  useEffect(load, [load])

  if (plans === null) return <p className="text-sm text-muted-foreground">Loading…</p>
  const grantable = plans.filter((p) => p.grantable.length)
  const done = Object.keys(results).length > 0
  const go = async (todo: VaultPlan[], keep: Record<string, VaultGrantResult>) => {
    setResults(keep)
    try {
      await grantEveryPending(todo, () => unlockVaultKey(unlocker.prompt), {
        stepUp: () => freshStepUp(),
        onStart: (v, i, total) => setNow({ id: v.vault_id, name: v.name, n: i + 1, of: total }),
        onResult: (r) => setResults((m) => ({ ...m, [r.vault.vault_id]: r })),
      })
    } finally {
      setNow(null)
      setBusy(false)
    }
  }
  const run = () => {
    setBusy(true)
    return go(plans, {})
  }
  const failedIds = done && !busy ? Object.values(results).filter((r) => r.failed).map((r) => r.vault.vault_id) : []
  // Only the vaults that failed, read again first: what they wait for now is what is granted.
  const retry = async () => {
    setBusy(true)
    let fresh: VaultPlan[]
    try {
      fresh = await fetchPlans()
    } catch (e) {
      setBusy(false)
      setFailed(e instanceof Error ? e.message : 'Could not load the vaults waiting on you')
      return
    }
    const ids = new Set(failedIds)
    const keep = Object.fromEntries(Object.entries(results).filter(([id]) => !ids.has(id)))
    setPlans(plans.map((p) => fresh.find((f) => f.vault.vault_id === p.vault.vault_id && ids.has(p.vault.vault_id)) ?? p))
    const todo = fresh.filter((p) => ids.has(p.vault.vault_id))
    // A failed vault no longer listed waits for nobody now.
    for (const id of ids) {
      if (!todo.some((p) => p.vault.vault_id === id)) {
        const r = results[id]
        keep[id] = { ...r, granted: [], waiting: [], why: '', failed: false }
      }
    }
    await go(todo, keep)
  }
  const blocked = done && !busy ? Object.values(results).filter((r) => r.waiting.length) : []

  return (
    <section className="space-y-3" data-testid="vault-grants" id="vault-grants">
      <p className="text-sm text-foreground">
        Every vault you manage where a machine or a person is waiting for a copy of its key. One unlock of
        your vault key grants them all, exactly as each vault&rsquo;s own &ldquo;Give access&rdquo; would.
      </p>
      {failed && <p className="text-sm text-destructive" data-testid="vault-grants-failed">{failed}</p>}
      {!failed && plans.length === 0 && (
        <p className="text-sm text-success" data-testid="vault-grants-none">Nobody is waiting on you for a vault key.</p>
      )}
      {plans.length > 0 && (
        <ul className="divide-y divide-border rounded-md border border-border text-sm" data-testid="vault-grants-list">
          {plans.map((p) => {
            const v = p.vault
            const r = results[v.vault_id]
            const working = now?.id === v.vault_id
            return (
              <li key={v.vault_id} className="space-y-1 px-3 py-2" data-testid={`vault-grants-${v.name}`}>
                <p className="m-0">
                  <a href={vaultPage(v)} className="font-medium text-foreground hover:underline">{v.name}</a>
                  <span className="text-muted-foreground"> ({v.kind === 'agent' ? 'agent vault' : 'workspace vault'}, {v.workspace})</span>
                </p>
                {working && (
                  <p className="m-0 text-foreground" data-testid={`vault-grants-working-${v.name}`}>Granting now…</p>
                )}
                {!r && p.grantable.length > 0 && (
                  <p className="m-0 text-foreground" data-testid={`vault-grants-plan-${v.name}`}>
                    Will give a copy to: {p.grantable.map((t) => `${targetLabel(t)} (${KIND[t.kind]})`).join(', ')}
                  </p>
                )}
                {!r && p.held.length > 0 && (
                  <p className="m-0 text-warning" data-testid={`vault-grants-held-${v.name}`}>
                    {v.can_grant ? 'Cannot be granted now: ' : 'Waiting: '}
                    {p.held.map((t) => targetLabel(t) + (t.blocked ? ` (${t.blocked})` : '')).join(', ')}
                  </p>
                )}
                {!r && !v.can_grant && (
                  <p className="m-0 text-warning" data-testid={`vault-grants-reason-${v.name}`}>{reasonText(v)}</p>
                )}
                {r && r.granted.length > 0 && (
                  <p className="m-0 text-success" data-testid={`vault-grants-granted-${v.name}`}>
                    Granted: {r.granted.map(targetLabel).join(', ')}
                  </p>
                )}
                {r && r.failed && (
                  <p className="m-0 text-destructive" data-testid={`vault-grants-failed-${v.name}`}>
                    Not granted: {r.why}
                  </p>
                )}
                {r && !r.failed && r.waiting.length > 0 && (
                  <p className="m-0 text-warning" data-testid={`vault-grants-blocked-${v.name}`}>
                    Still waiting: {r.waiting.map(targetLabel).join(', ')}{r.why ? ` — ${r.why}` : ''}
                  </p>
                )}
                {r && !r.waiting.length && !r.granted.length && (
                  <p className="m-0 text-muted-foreground">Nothing left waiting.</p>
                )}
              </li>
            )
          })}
        </ul>
      )}
      {grantable.length > 0 && (
        <div className="flex flex-wrap items-center gap-3">
          <Button size="sm" disabled={busy} onClick={() => void run()} data-testid="vault-grants-run">
            {busy ? (now ? `Granting ${now.name} (${now.n} of ${now.of})…` : 'Granting…')
              : `Grant ${grantable.length === 1 ? 'it' : `all ${grantable.length} vaults`} (one passkey touch)`}
          </Button>
          {failedIds.length > 0 && (
            <Button size="sm" variant="outline" onClick={() => void retry()} data-testid="vault-grants-retry">
              {`Retry ${failedIds.length === 1 ? 'the one that failed' : `the ${failedIds.length} that failed`}`}
            </Button>
          )}
          {done && !busy && (
            <Button size="sm" variant="outline" onClick={() => { setResults({}); load() }} data-testid="vault-grants-reload">
              Check again
            </Button>
          )}
        </div>
      )}
      {done && !busy && (
        <p className={`text-sm ${blocked.length ? 'text-warning' : 'text-success'}`} data-testid="vault-grants-summary">
          {blocked.length
            ? `${blocked.length} vault${blocked.length === 1 ? ' is' : 's are'} still blocked: ${blocked.map((r) => r.vault.name).join(', ')}.`
            : 'Every vault you could grant is granted.'}
        </p>
      )}
      {unlocker.element}
    </section>
  )
}

/** On the Security section: how many vaults wait on you, and the link to grant them all.
 *  Nothing when none does. */
export function VaultGrantsNotice() {
  const [n, setN] = useState(0)
  useEffect(() => {
    let live = true
    // Best effort: a failed read shows nothing rather than an error on the Security card.
    Promise.resolve()
      .then(() => getMyVaultGrants())
      .then((d) => { if (live) setN(d.vaults.filter((v) => v.can_grant).length) })
      .catch(() => undefined)
    return () => { live = false }
  }, [])
  if (!n) return null
  return (
    <p className="rounded-md border border-warning/40 bg-warning/10 p-3 text-xs text-foreground" data-testid="vault-grants-notice">
      {n === 1 ? 'A vault you manage has' : `${n} vaults you manage have`} a machine or person waiting for a copy of
      its key. <Link to={VAULT_GRANTS_PATH} className="font-medium underline">Grant them all with one passkey touch</Link>.
    </p>
  )
}

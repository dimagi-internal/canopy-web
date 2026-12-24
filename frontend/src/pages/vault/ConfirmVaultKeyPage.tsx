import { useCallback, useEffect, useState, type JSX } from 'react'
import { Link, useParams } from 'react-router-dom'
import { Button, Loading } from 'canopy-ui/ui'
import { getPersonVaultWaits, type PersonVaultWaitsOut } from '@/api/vault'
import { ObjectPage } from '@/components/objectPage/ObjectPage'
import { Td, Th, Tr } from '@/components/DataTable'
import { scopedPath, vaultHref } from '@/lib/scopedLinks'
import { fingerprintMatches } from '@/vault/PersonTrustPrompt'
import { confirmNewKeyAndGrant, type ConfirmResult } from '@/vault/confirmNewKey'
import { useVaultUnlock } from '@/vault/useVaultUnlock'
import { onDate } from '@/vault/VaultWaiting'
import { fingerprint } from '@/vault/zk'

// One person whose vault key changed, and every vault they wait in. Keepers never pass a
// vault's key to a changed key; an admin who has checked the fingerprint with the person
// grants them here, every vault at once, in one passkey touch — which also records the
// new key, so keepers trust it from then on. Nothing here shows a key or a value.

const REASON: Record<string, string> = {
  key_changed: 'new vault key',
  pin_conflict: 'keepers’ record disagrees',
}

function vaultLink(workspace: string, v: PersonVaultWaitsOut['vaults'][number]): string {
  return v.kind === 'agent' && v.agent
    ? scopedPath(v.workspace || workspace, `/agents/${v.agent}/settings/security`)
    : vaultHref(v.workspace || workspace, v.vault_id)
}

export function ConfirmVaultKeyPage(): JSX.Element {
  const { workspace = '', userId = '' } = useParams()
  const id = Number(userId)
  const [data, setData] = useState<PersonVaultWaitsOut | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [typed, setTyped] = useState('')
  const [busy, setBusy] = useState(false)
  const [results, setResults] = useState<ConfirmResult[] | null>(null)
  const unlocker = useVaultUnlock()

  const load = useCallback(() => {
    setError(null)
    getPersonVaultWaits(workspace, id)
      .then(setData)
      .catch((e: unknown) => setError(e instanceof Error ? e.message : 'Could not load this person'))
  }, [workspace, id])
  useEffect(() => {
    if (Number.isInteger(id)) load()
  }, [id, load])

  const back = <Link to={scopedPath(workspace, '/settings/secrets')} className="text-primary hover:underline">All vaults →</Link>
  if (!Number.isInteger(id)) return <p className="text-sm text-destructive">No such person.</p>
  if (error) {
    return (
      <div className="max-w-4xl">
        <p className="text-[12px]">{back}</p>
        <p className="mt-6 text-sm text-destructive" data-testid="confirm-key-error">{error}</p>
      </div>
    )
  }
  if (!data) return <Loading rows={1} className="w-64" data-testid="confirm-key-loading" />

  const who = data.name || data.email
  const pinned = [...new Set(data.vaults.flatMap((v) => v.pinned_jkts))]
  const grantable = data.vaults.filter((v) => v.can_grant)
  const verified = data.key_jkt ? fingerprintMatches(typed, data.key_jkt) : false
  const when = onDate(data.key_changed_at)

  const confirmAll = async () => {
    setBusy(true)
    setResults(null)
    try {
      const out = await confirmNewKeyAndGrant({ userId: data.user_id, email: data.email, jkt: data.key_jkt },
        grantable, () => unlocker.unlock())
      setResults(out)
      load()
    } catch (e) {
      setResults([{ vault_id: '', name: 'all', outcome: 'failed', error: e instanceof Error ? e.message : 'Could not confirm' }])
    } finally {
      setBusy(false)
    }
  }

  return (
    <ObjectPage
      title={who}
      context="Confirm vault key"
      subtitle={`${who} ${data.replaced ? 'created a new vault key' : 'has a vault key keepers will not pass the key to'}${when ? ` ${when}` : ''}. Keepers won’t pass a vault’s key to a changed key until an admin confirms it’s really them.`}
      actions={back}
    >
      <div className="max-w-4xl space-y-4 text-[12px]" data-testid="confirm-key">
        <section className="space-y-1">
          <p className="m-0 text-foreground">
            <span className="text-muted-foreground">Their key now:</span>{' '}
            <span className="font-mono" data-testid="confirm-key-current">{data.key_jkt ? fingerprint(data.key_jkt) : 'none'}</span>
          </p>
          {pinned.length > 0 && (
            <p className="m-0 text-foreground">
              <span className="text-muted-foreground">The key keepers had for them:</span>{' '}
              <span className="font-mono" data-testid="confirm-key-pinned">{pinned.map((p) => fingerprint(p)).join(' · ')}</span>
            </p>
          )}
          {data.key_setup && (
            <p className="m-0 text-foreground" data-testid="confirm-key-setup">
              <span className="text-muted-foreground">How it was set up (canopy&rsquo;s records):</span> {data.key_setup}
            </p>
          )}
          <p className="m-0 text-muted-foreground">{data.email}</p>
        </section>

        {data.vaults.length === 0 ? (
          <p className="text-muted-foreground" data-testid="confirm-key-none">
            Nothing to confirm: {who} waits in no vault you manage.
          </p>
        ) : (
          <>
            <div className="overflow-x-auto">
              <table className="w-full" data-testid="confirm-key-vaults">
                <thead>
                  <Tr head="label">
                    <Th weight="normal">Vault</Th>
                    <Th weight="normal">Why they wait</Th>
                    <Th weight="normal">Who can grant it</Th>
                  </Tr>
                </thead>
                <tbody className="divide-y divide-border">
                  {data.vaults.map((v) => (
                    <tr key={v.vault_id} data-testid={`confirm-key-vault-${v.vault_id}`}>
                      <Td density="cozy" tone="foreground">
                        <Link to={vaultLink(workspace, v)} className="hover:underline">{v.name}</Link>
                        <span className="text-muted-foreground"> · {v.kind === 'agent' ? 'agent vault' : 'workspace vault'}</span>
                      </Td>
                      <Td density="cozy" tone="muted">{REASON[v.reason] ?? v.reason}</Td>
                      <Td density="cozy" tone="muted">
                        {v.can_grant ? 'you' : v.granters.length ? v.granters.join(', ') : 'nobody holding its key manages it'}
                      </Td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>

            {grantable.length > 0 ? (
              <section className="space-y-2 rounded-md border border-warning/40 bg-warning/10 p-3">
                <p className="m-0 text-foreground">
                  A changed key is also what a swapped one looks like. Confirm the fingerprint with {who} by another
                  channel (a call or Slack, not a reply to an email): ask them to read you the fingerprint their
                  Settings → Security shows, and type it here.
                </p>
                <input
                  type="text" autoComplete="off" spellCheck={false} value={typed}
                  onChange={(e) => setTyped(e.target.value)}
                  aria-label="Their new fingerprint, as they read it to you"
                  data-testid="confirm-key-typed"
                  placeholder="XXXX XXXX XXXX XXXX XXXX XXXX XXXX XXXX"
                  className="w-full font-mono"
                />
                {typed && !verified && (
                  <p className="m-0 text-destructive" data-testid="confirm-key-mismatch">
                    That is not the fingerprint canopy named for them. Do not continue.
                  </p>
                )}
                <Button type="button" size="sm" disabled={!verified || busy} onClick={() => void confirmAll()}
                        data-testid="confirm-key-grant">
                  Confirm and grant all ({grantable.length})
                </Button>
              </section>
            ) : (
              <p className="text-muted-foreground" data-testid="confirm-key-cannot">
                You can’t grant any of these yourself: you need to manage the vault and hold a copy of its key. Send
                this page to someone listed above.
              </p>
            )}
          </>
        )}

        {results && (
          <ul className="space-y-1" data-testid="confirm-key-results">
            {results.map((r) => (
              <li key={r.vault_id || r.name} className={r.outcome === 'failed' ? 'text-destructive' : 'text-foreground'}>
                {r.name}: {r.outcome === 'granted' ? 'granted' : r.outcome === 'already' ? 'nothing was waiting' : r.error}
              </li>
            ))}
          </ul>
        )}
      </div>
      {unlocker.element}
    </ObjectPage>
  )
}

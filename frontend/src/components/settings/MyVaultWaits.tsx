import { useEffect, useState } from 'react'
import { getMyVaultWaits, type PersonVaultWaitsOut } from '@/api/vault'
import { fingerprint } from '@/vault/zk'
import { onDate } from '@/vault/VaultWaiting'

/**
 * The vaults you wait in because your vault key changed: keepers never pass a vault's
 * key to a changed key, so an admin must confirm it's really you. Says so, with your
 * fingerprint to read them and the link to send them. Nothing when you wait in none.
 */
export function MyVaultWaits({ refresh }: { refresh?: unknown }) {
  const [data, setData] = useState<PersonVaultWaitsOut | null>(null)
  useEffect(() => {
    let live = true
    // Best effort: a failed read shows nothing rather than an error on your key's card.
    Promise.resolve()
      .then(() => getMyVaultWaits())
      .then((d) => { if (live) setData(d) })
      .catch(() => { if (live) setData(null) })
    return () => { live = false }
  }, [refresh])
  if (!data || data.vaults.length === 0) return null
  const when = onDate(data.key_changed_at)
  const granters = [...new Set(data.vaults.flatMap((v) => v.granters))]
  return (
    <div className="space-y-2 rounded-md border border-warning/40 bg-warning/10 p-3 text-xs" data-testid="my-vault-waits">
      <p className="m-0 text-foreground">
        You created a new vault key{when ? ` ${when}` : ''}. Keepers won&rsquo;t pass a vault&rsquo;s key to a changed
        key until an admin confirms it&rsquo;s really you.
        {data.key_jkt && <> Fingerprint: <span className="font-mono" data-testid="my-vault-waits-fingerprint">{fingerprint(data.key_jkt)}</span>.</>}
      </p>
      <p className="m-0 text-foreground">You are waiting on:</p>
      <ul className="m-0 list-disc pl-5 text-foreground">
        {data.vaults.map((v) => (
          <li key={v.vault_id} data-testid={`my-vault-waits-${v.vault_id}`}>
            {v.name} <span className="text-muted-foreground">
              ({v.kind === 'agent' ? 'agent vault' : 'workspace vault'}{v.granters.length ? `; ${v.granters.join(', ')} can confirm` : ''})
            </span>
          </li>
        ))}
      </ul>
      {data.confirm_url && (
        <p className="m-0 text-foreground">
          Ask an admin{granters.length ? ` (${granters.slice(0, 3).join(', ')})` : ''} to confirm your new key: send
          them this link, and read them your fingerprint by a call or Slack.{' '}
          <a href={data.confirm_url} className="break-all font-mono underline" data-testid="my-vault-waits-link">
            {data.confirm_url}
          </a>
        </p>
      )}
    </div>
  )
}

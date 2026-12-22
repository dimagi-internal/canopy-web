import { useState, type JSX } from 'react'
import {
  getRunnerCredentialStatus,
  listRunnerAccountLists,
  setRunnerAccountList,
  shareRunnerCredentials,
  type CredentialStatus,
  type RunnerAccountList,
} from '@/api/harness'
import { Link } from 'react-router-dom'
import { saveClass, smallButton } from '@/components/supervisor/CredentialKeyForms'
import { vaultHref } from '@/lib/scopedLinks'
import { revealWorkspaceVaultValue, sealWorkspaceVaultValue, type Unlocked } from '@/vault/operations'

type SetVault = RunnerAccountList['vaults'][number]

/** For each value `here` lacks, or holds an older copy of (`stale`: another tree was
 *  given a newer one since), another tree's vault of the list to copy it from: one that
 *  holds the newest, when you could open that vault's values (`can_read`) and seal into
 *  `here` (`can_write`) — both halves you could do by hand. Empty for anyone else. */
export function copySources(alist: RunnerAccountList, here: SetVault | undefined): { name: string; from: SetVault; stale: boolean }[] {
  if (!here?.can_write || here.kv === 0) return []
  const out: { name: string; from: SetVault; stale: boolean }[] = []
  const stale = here.stale ?? []
  for (const name of [...here.missing, ...stale]) {
    const from = alist.vaults.find((v) => v.vault_id !== here.vault_id && v.can_read && v.kv > 0
      && !v.missing.includes(name) && !(v.stale ?? []).includes(name))
    if (from) out.push({ name, from, stale: stale.includes(name) })
  }
  return out
}

const cap = (t: string) => t.charAt(0).toUpperCase() + t.slice(1)

/** What a shared list holds, in order: each entry's name, or its kind when it has none. */
function entriesLine(alist: RunnerAccountList): string {
  const kinds: Record<string, string> = { login: 'login', token: 'token', api_key: 'API key' }
  const entries = alist.entries ?? []
  if (!entries.length) return 'nothing yet'
  return entries.map((e) => (e.name ? `${e.name} (${kinds[e.kind] ?? e.kind})` : kinds[e.kind] ?? e.kind)).join(', ')
}

/** Whose list this is. An account list — "shared account list" on screen: it holds no
 *  secrets, so its name must not sound as if it did — is one list several of your cloud runners read:
 *  making one (from this runner's own list) is separate from choosing which runners read
 *  it. A runner on a shared list reads the list — in any workspace tree — and its VALUES
 *  from its own tree's vault: a vault never serves two trees, so each tree's vault holds
 *  its own copy of each value. A runner reading its own list can become a shared list, or read one. */
export function AccountListRow({ runnerId, status, busy, write, unlock }: {
  runnerId: string
  status: CredentialStatus
  busy: boolean
  write: (fn: () => Promise<CredentialStatus>, fallback: string) => Promise<boolean>
  /** Your vault key, to open a value in one tree's vault and seal it into another's. */
  unlock: () => Promise<Unlocked>
}): JSX.Element {
  const [sets, setSets] = useState<RunnerAccountList[] | null>(null)
  const alist = status.account_list ?? null

  if (alist) {
    const others = alist.runners.filter((r) => r.id !== runnerId)
    const mine = new Set((status.vaults ?? []).map((v) => v.vault_id))
    const here = alist.vaults.find((v) => mine.has(v.vault_id))
    const elsewhere = alist.vaults.filter((v) => !mine.has(v.vault_id))
    const candidates = alist.candidates ?? []
    const leave = () => {
      if (!window.confirm(`Take this runner off ${alist.name}? It goes back to an account list of its own, empty until you add to it.`)) return
      return write(() => setRunnerAccountList(runnerId, null), 'Failed to leave the list')
    }
    const copies = copySources(alist, here)
    const label = (name: string) => {
      const e = (status.credentials ?? []).find((c) => c.vault_secret === name)
      return e?.name || (e?.kind === 'api_key' ? 'the API key' : e ? 'the token' : name)
    }
    // Opened with your copy of the source vault's key and sealed for this tree's, here in
    // the browser: canopy-web stores and hands out ciphertext only, never the value.
    const copy = (name: string, from: SetVault) => here && write(async () => {
      const me = await unlock()
      await sealWorkspaceVaultValue(here.vault_id, name, await revealWorkspaceVaultValue(from.vault_id, name, me), me,
        from.vault_id)
      return getRunnerCredentialStatus(runnerId)
    }, `Failed to copy the value from ${from.root}`)
    const add = (id: string) => write(async () => {
      await setRunnerAccountList(id, alist.id)
      return getRunnerCredentialStatus(runnerId)
    }, 'Failed to add the runner')
    const stale = here?.stale ?? []
    return (
      <div className="flex flex-col gap-1 rounded-md border border-border p-2 text-[12px]" data-testid="account-list">
        <div className="flex flex-wrap items-center gap-2">
          <span className="text-foreground">Shared account list: <span className="font-medium">{alist.name}</span></span>
          {others.length ? (
            // A fleet's machines make this list long: a count, with the names one click away.
            <details className="text-[11px] text-foreground-secondary" data-testid="account-list-others">
              <summary className="cursor-pointer">
                Read by this runner and {others.length} {others.length === 1 ? 'other' : 'others'}
              </summary>
              <span className="text-foreground-subtle">{others.map((r) => r.name).join(', ')}</span>
            </details>
          ) : (
            <span className="text-[11px] text-foreground-secondary" data-testid="account-list-others">Read by this runner only, so far</span>
          )}
          <button type="button" onClick={() => void leave()} disabled={busy} data-testid="account-list-leave"
            className={`ml-auto ${smallButton}`}>Take this runner off it</button>
        </div>
        <span className="text-[11px] text-foreground-subtle" data-testid="account-list-explain">
          Which accounts to try, in order — it holds no secrets. Each workspace keeps the secrets in its own
          vault{here ? <>{' '}(here:{' '}
            <Link to={vaultHref(here.workspace, here.vault_id)} className="text-primary hover:underline" data-testid="account-list-vault">{here.name}</Link>)</> : ''}.
        </span>
        {here && here.missing.length > 0 && (
          <span className="text-[11px] text-warning" data-testid="account-list-missing">
            {cap(here.missing.map(label).join(', '))}: no secret in this workspace’s vault yet.
            {copies.some((c) => !c.stale) ? ' Copy it from another workspace below, or get a token.' : ' Get a token or add the key below.'}
          </span>
        )}
        {stale.length > 0 && (
          <span className="text-[11px] text-warning" data-testid="account-list-stale">
            {cap(stale.map(label).join(', '))}: replaced in another workspace since, so this workspace still has the old
            one{copies.some((c) => c.stale) ? ' — copy the newer one below' : ''}.
          </span>
        )}
        {copies.map(({ name, from, stale: old }) => (
          <div key={name} className="flex flex-wrap items-center gap-2" data-testid={`account-list-copy-row-${name}`}>
            <button type="button" onClick={() => void copy(name, from)} disabled={busy}
              data-testid={`account-list-copy-${name}`} className={saveClass}>
              {old ? `Copy the newer ${label(name).replace(/^the /, '')} from ${from.root}` : `Copy ${label(name)} from ${from.root}`}
            </button>
            <span className="text-[11px] text-foreground-subtle">
              opened and sealed again in this browser; canopy-web never sees it
            </span>
          </div>
        ))}
        {elsewhere.map((v) => (
          <span key={v.vault_id} className="text-[11px] text-foreground-subtle" data-testid={`account-list-tree-${v.root}`}>
            Runners in {v.root} use{' '}
            <Link to={vaultHref(v.workspace, v.vault_id)} className="hover:text-foreground hover:underline">{v.name}</Link>:{' '}
            {v.kv === 0 ? 'no key yet'
              : [v.missing.length ? `${v.missing.length} missing` : '',
                (v.stale ?? []).length ? `${(v.stale ?? []).length} out of date` : ''].filter(Boolean).join(', ')
                || 'every secret set'}
          </span>
        ))}
        {candidates.length > 0 && (
          <div className="flex flex-wrap items-center gap-2">
            <select value="" disabled={busy} data-testid="account-list-add"
              onChange={(ev) => { if (ev.target.value) void add(ev.target.value) }}
              className="rounded-md border border-input bg-background px-1.5 py-0.5 text-[12px] text-foreground">
              <option value="" disabled>Add a runner…</option>
              {candidates.map((c) => (
                <option key={c.id} value={c.id} disabled={!!c.refusal}>
                  {c.name}{c.refusal ? ` — ${c.refusal}` : c.new_tree ? ` — ${c.root}: its secrets go in that workspace’s vault` : ''}
                </option>
              ))}
            </select>
          </div>
        )}
      </div>
    )
  }

  const make = () => {
    const name = window.prompt('Name the shared account list. This runner\'s accounts move into it; you then choose which other runners read it.')?.trim()
    if (!name) return
    return write(async () => {
      await shareRunnerCredentials(runnerId, name)
      return getRunnerCredentialStatus(runnerId)
    }, 'Failed to share the account list')
  }
  const choose = (id: string) => write(() => setRunnerAccountList(runnerId, id), 'Failed to use the list')
  const open = async () => {
    try {
      setSets(await listRunnerAccountLists())
    } catch {
      setSets([])
    }
  }
  return (
    <div className="flex flex-col gap-1 text-[12px]" data-testid="account-list-none">
      <div className="flex flex-wrap items-center gap-2">
        <button type="button" onClick={() => void make()} disabled={busy} data-testid="account-list-share" className={smallButton}>
          Share this account list with other runners
        </button>
        {sets === null ? (
          <button type="button" onClick={() => void open()} disabled={busy} data-testid="account-list-use" className={smallButton}>
            Use a shared account list…
          </button>
        ) : sets.length === 0 ? (
          <span className="text-[11px] text-foreground-subtle">You have no shared account lists yet.</span>
        ) : (
          <select defaultValue="" disabled={busy} data-testid="account-list-pick"
            onChange={(ev) => { if (ev.target.value) void choose(ev.target.value) }}
            className="rounded-md border border-input bg-background px-1.5 py-0.5 text-[12px] text-foreground">
            <option value="" disabled>Choose a shared account list</option>
            {sets.map((c) => (
              <option key={c.id} value={c.id}>
                {c.name}: {entriesLine(c)} · {c.runners.length} runner{c.runners.length === 1 ? '' : 's'}
              </option>
            ))}
          </select>
        )}
      </div>
      <span className="text-[11px] text-foreground-subtle">
        A shared account list is one list of accounts, in order, that several of your cloud runners try: change it once and every runner on it changes. It holds no secrets; each workspace keeps those in its own vault.
      </span>
    </div>
  )
}

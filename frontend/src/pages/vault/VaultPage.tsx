import { useCallback, useEffect, useState, type JSX } from 'react'
import { Link, Navigate, useParams } from 'react-router-dom'
import {
  getWorkspaceVault, getWorkspaceVaultLog, getWorkspaceVaultZk, renameWorkspaceVault, type WorkspaceVaultOut, type ZkStateOut,
} from '@/api/vault'
import { ObjectPage } from '@/components/objectPage/ObjectPage'
import { VaultLog } from '@/components/vault/VaultLog'
import { VaultView } from '@/components/vault/VaultView'
import { scopedPath } from '@/lib/scopedLinks'
import { rotateWorkspaceVaultKey, type Unlocked } from '@/vault/operations'
import { useCampaignRotation } from '@/vault/useCampaignRotation'
import { useVaultUnlock } from '@/vault/useVaultUnlock'
import {
  machineCount, managesVault, servedOf, VaultKeyTab, VaultMachinesTab, VaultMakeKey, VaultPeopleTab, VaultSecretsTab, VaultServedTab,
} from './VaultTabs'

// A WORKSPACE VAULT'S ONE PAGE, `/w/:workspace/vaults/:vaultId`, drawn by the same
// `VaultView` an agent's vault uses (components/vault/VaultView.tsx): a summary
// line, then Secrets, Access (People, Agents, Projects, Workspaces, Machines),
// Encryption key and (for its managers) Log as collapsible sections
// (docs/architecture/pages.md, "One editor per object"). Settings → Secrets lists a
// workspace's vaults and links here; a runner's credentials link to the vault that
// holds them. This file is the workspace vault's ADAPTER: it reads the vault and
// gives the frame each section's body and one-line summary.
//
// The old tab addresses (`/overview`, `/members`, `/secrets`) still work: each opens
// the section that tab became (`/overview` → Encryption key, `/members` → Access).

export interface VaultOutletContext {
  vault: WorkspaceVaultOut
  /** A write changed it server-side: the page shows the fresh row. */
  onChange: (vault: WorkspaceVaultOut) => void
  /** Read it again (after a key-state write, which answers in another shape). */
  reload: () => void
  /** My vault key, unlocked, for a step that needs it. */
  unlock: () => Promise<Unlocked>
}

export function VaultPage(): JSX.Element {
  const { workspace = '', vaultId = '', tab } = useParams()
  const [vault, setVault] = useState<WorkspaceVaultOut | null>(null)
  const [error, setError] = useState<string | null>(null)
  const unlocker = useVaultUnlock()

  const load = useCallback(() => {
    setError(null)
    getWorkspaceVault(vaultId)
      .then(setVault)
      .catch((e: unknown) => setError(e instanceof Error ? e.message : 'Could not load this vault'))
  }, [vaultId])
  useEffect(() => {
    setVault(null)
    load()
  }, [vaultId, load])

  // The machines waiting for a copy of the key, for whoever can give them one. What the vault
  // serves decides who waits, so ask again each time the vault is read or changed.
  const [machinesWaiting, setMachinesWaiting] = useState(0)
  const [zk, setZk] = useState<ZkStateOut | null>(null)
  useEffect(() => {
    let live = true
    setMachinesWaiting(0)
    if (vault && managesVault(vault) && vault.kv > 0) {
      getWorkspaceVaultZk(vault.vault_id)
        .then((z) => { if (live) { setZk(z); setMachinesWaiting(z.pending.filter((p) => p.kind === 'device').length) } })
        .catch(() => undefined)
    }
    return () => { live = false }
  }, [vault])
  // A rotation campaign wants this vault's key changed: its holder's browser changes it on open
  // (vault/campaignRotation.ts), with only the unlock a rotation needs.
  const { unlock } = unlocker
  const rotateForCampaign = useCallback(
    async () => { await rotateWorkspaceVaultKey(vaultId, await unlock()) }, [vaultId, unlock])
  const campaign = useCampaignRotation(zk, rotateForCampaign, load)

  const back = (
    <Link to={scopedPath(workspace, '/settings/secrets')} className="text-primary hover:underline">All vaults →</Link>
  )
  if (error) {
    return (
      <div className="max-w-4xl">
        <p className="text-[12px]">{back}</p>
        <p className="mt-6 text-sm text-destructive" data-testid="vault-page-error">{error}</p>
        <button type="button" onClick={load} className="mt-2 text-[12px] text-primary hover:underline">Try again</button>
      </div>
    )
  }
  if (!vault) return <div className="h-8 w-64 animate-pulse rounded-md bg-muted" data-testid="vault-page-loading" />
  if (vault.workspace !== workspace) return <Navigate to={scopedPath(vault.workspace, `/vaults/${vault.vault_id}`)} replace />

  const ctx: VaultOutletContext = { vault, onChange: setVault, reload: load, unlock: unlocker.unlock }
  const machines = machineCount(vault)
  const waitingRunners = Math.max(machinesWaiting, vault.attachments.filter((a) => a.runner && a.access === 'waiting').length)
  const waiting = vault.members.filter((m) => m.has_vault_key && !m.has_copy).length
  const noKey = vault.kv === 0
  // A vault with no key says so once, as its first step above the sections.
  const attention = [
    campaign.notice, campaign.error,
    !noKey && waiting > 0 && `${waiting} ${waiting === 1 ? 'person is' : 'people are'} waiting for the key`,
    machinesWaiting > 0 && `${machinesWaiting} ${machinesWaiting === 1 ? 'machine is' : 'machines are'} waiting for the key: give it to them under Access, Machines`,
  ].filter((a): a is string => Boolean(a))
  const agents = servedOf(vault, 'agents').length
  const projects = servedOf(vault, 'projects').length
  const workspaces = servedOf(vault, 'workspaces').length
  const count = (n: number, one: string, many = `${one}s`) => `${n} ${n === 1 ? one : many}`
  const accessSummary = [
    count(vault.members.length, 'person', 'people'),
    agents && count(agents, 'agent'),
    projects && count(projects, 'project'),
    workspaces && count(workspaces, 'workspace'),
    count(machines, 'machine'),
  ].filter(Boolean).join(' · ')

  return (
    <ObjectPage
      title={managesVault(vault) ? <VaultName vault={vault} onChange={setVault} /> : vault.name}
      context="Vault"
      subtitle={vault.approved_jobs_only
        ? `A locked vault in ${vault.workspace}: no agent reads it. It opens only for an app’s job a workspace owner approved, while that job runs — canopy-web never can.`
        : `A workspace vault in ${vault.workspace}: only its members, and the machines they work for, can open it — canopy-web never can.`}
      actions={back}
    >
      <VaultView
        facts={{
          secrets: vault.secrets.length,
          people: vault.members.length,
          machines,
          attention,
        }}
        firstStep={noKey ? <VaultMakeKey {...ctx} /> : undefined}
        secrets={{
          summary: vault.secrets.length ? vault.secrets.join(', ') : 'none yet',
          tone: 'ok',
          defaultOpen: !tab || tab === 'secrets',
          body: <VaultSecretsTab {...ctx} />,
        }}
        access={{
          summary: accessSummary,
          tone: waiting > 0 || waitingRunners > 0 ? 'attention' : 'quiet',
          defaultOpen: tab === 'members',
          anchors: ['members', 'serves'],
          intro: <>Who gets this vault&rsquo;s secrets. An agent, project or workspace given the vault reads them in its
            turns; the people who can use it become members, and the machines that run it hold a copy of the key.</>,
          tabs: [
            { kind: 'people', count: vault.members.length, attention: waiting > 0, body: <VaultPeopleTab {...ctx} /> },
            { kind: 'agents', count: agents, body: <VaultServedTab {...ctx} kind="agents" /> },
            { kind: 'projects', count: projects, body: <VaultServedTab {...ctx} kind="projects" /> },
            { kind: 'workspaces', count: workspaces, body: <VaultServedTab {...ctx} kind="workspaces" /> },
            { kind: 'machines', count: machines, attention: waitingRunners > 0, anchors: ['runners'],
              body: <VaultMachinesTab {...ctx} /> },
          ],
        }}
        encryptionKey={{
          summary: noKey ? 'no key yet' : `version ${vault.kv}`,
          tone: noKey ? 'attention' : 'quiet',
          defaultOpen: tab === 'overview',
          anchors: ['key'],
          body: <VaultKeyTab {...ctx} />,
        }}
        log={managesVault(vault) ? {
          summary: 'changes and reads',
          defaultOpen: tab === 'log',
          body: <VaultLog load={() => getWorkspaceVaultLog(vault.vault_id)} />,
        } : undefined}
      />
      {unlocker.element}
    </ObjectPage>
  )
}


/** The vault's name, renamed in place by those who manage it: a runner's vault starts as
 *  "<runner> Claude credentials" and may come to serve a whole shared account list. Machines and
 *  agents name it by id, so a new name changes nothing they read. */
function VaultName({ vault, onChange }: { vault: WorkspaceVaultOut; onChange: (v: WorkspaceVaultOut) => void }): JSX.Element {
  const [editing, setEditing] = useState(false)
  const [value, setValue] = useState(vault.name)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const commit = async () => {
    const name = value.trim()
    if (!name || name === vault.name) { setEditing(false); setValue(vault.name); return }
    setBusy(true)
    setError('')
    try {
      onChange(await renameWorkspaceVault(vault.vault_id, name))
      setEditing(false)
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not rename the vault')
    } finally {
      setBusy(false)
    }
  }
  if (!editing) {
    return (
      <button
        type="button"
        onClick={() => { setValue(vault.name); setError(''); setEditing(true) }}
        title="Rename this vault"
        data-testid="vault-rename"
        className="text-left hover:underline"
      >
        {vault.name} <span className="text-[0.6em] text-foreground-subtle">✎</span>
      </button>
    )
  }
  return (
    <span className="flex flex-col gap-1">
      <input
        autoFocus
        value={value}
        disabled={busy}
        maxLength={120}
        aria-label="Vault name"
        data-testid="vault-rename-input"
        onChange={(e) => setValue(e.target.value)}
        onBlur={() => { if (!error) void commit() }}
        onKeyDown={(e) => {
          if (e.key === 'Enter') void commit()
          if (e.key === 'Escape') { setEditing(false); setError('') }
        }}
        className="min-w-0 rounded-md border border-input bg-background px-2 py-0.5 text-foreground"
      />
      {error && <span className="text-[12px] font-normal text-destructive" data-testid="vault-rename-error">{error}</span>}
    </span>
  )
}

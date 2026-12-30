import { useCallback, useEffect, useState, type JSX } from 'react'
import { Link, useParams } from 'react-router-dom'
import { Button, confirmAction, CopyButton, Switch, Loading } from 'canopy-ui/ui'

import { listAgents, type AgentOut } from '@/api/agents'
import {
  addMailDomain,
  deleteMailRoute,
  refreshMailDomain,
  removeMailDomain,
  saveMailRoute,
  shareMailDomain,
  unshareMailDomain,
  updateMailDomain,
  listMailDomains,
  type MailDomainListOut,
  type MailDomainOut,
  type MailRouteOut,
} from '@/api/mail'
import { listMembers, type MemberOut } from '@/api/workspaces'
import { scopedPath } from '@/lib/scopedLinks'
import { InboundMailLog } from '@/pages/InboundMailLog'
import { ProductMail } from '@/pages/ProductMail'
import { errorText } from '../api/problem'
import { Td, Th, Tr } from '@/components/DataTable'
import { AgentPicker } from '@/components/agents/AgentPicker'

// A workspace's own email domain run through canopy (apps/mail, SES). Any member
// can read it; the server answers `can_manage` for the list and per domain, so this
// page never guesses at a role. Forwards go only to workspace members, so there is
// deliberately no free-text email field anywhere here.
//
// A domain is either the workspace's own (`owned`: DNS, catch-all, domain-wide cap) or
// shared with it by a superuser from another workspace (`owner_workspace`): then this
// workspace only adds its own addresses, under its own send cap. A superuser sees
// `can_share` on an owned domain and picks which workspaces (and their children) share it.


const heading = 'text-[11px] font-medium uppercase tracking-wide text-muted-foreground'

type Kind = 'agent' | 'forward' | 'drop' | 'team'

const STATUS: Record<string, { label: string; cls: string }> = {
  pending: { label: 'Pending DNS', cls: 'text-warning' },
  verified: { label: 'Verified', cls: 'text-success' },
  suspended: { label: 'Suspended', cls: 'text-destructive' },
}

function manyFound(found: readonly string[]): boolean {
  return found.filter((v) => v.toLowerCase().startsWith('v=spf1')).length > 1
}

function goesTo(r: MailRouteOut): string {
  if (r.kind === 'agent') return r.agent_slug
  if (r.kind === 'forward') return r.keep_copy ? `${r.forward_to_email} (and kept in their canopy inbox)` : r.forward_to_email
  if (r.kind === 'team') return 'Every agent in this team'
  return 'Dropped'
}

function DomainSection({ workspace, domain, agents, members, team, teamAddress, onChange, onRemoved }: {
  workspace: string
  domain: MailDomainOut
  /** This workspace is a team: it may give one address to the whole team (kind `team`). */
  team: boolean
  /** The team's address now, "" when it has none. */
  teamAddress: string
  agents: AgentOut[]
  members: MemberOut[]
  onChange: (d: MailDomainOut) => void
  onRemoved: () => void
}): JSX.Element {
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [local, setLocal] = useState('')
  const [kind, setKind] = useState<Kind>('agent')
  const [agent, setAgent] = useState('')
  const [member, setMember] = useState('')
  const [enabled, setEnabled] = useState(true)
  const [keepCopy, setKeepCopy] = useState(true)
  const [cap, setCap] = useState(String(domain.daily_send_cap))
  const manage = domain.can_manage
  const owned = domain.owned
  const [shareWith, setShareWith] = useState('')
  const status = STATUS[domain.status] ?? { label: domain.status, cls: 'text-muted-foreground' }
  const spfMany = domain.records.some((r) => r.purpose === 'spf' && manyFound(r.found))
  // Every record found and SES agrees: nothing to do in DNS, so the table folds away.
  const dnsOk = domain.status === 'verified' && domain.records.every((r) => r.ok)
  const [showDns, setShowDns] = useState(false)

  async function run(fn: () => Promise<void>, fallback: string) {
    setBusy(true)
    setError(null)
    try { await fn() } catch (e: unknown) { setError(errorText(e, fallback)) } finally { setBusy(false) }
  }

  const reload = async () => onChange((await listMailDomains(workspace)).items.find((d) => d.id === domain.id) ?? domain)

  async function saveRoute() {
    await run(async () => {
      await saveMailRoute(workspace, domain.id, {
        local_part: local.trim(),
        kind,
        agent_slug: kind === 'agent' ? agent : '',
        forward_to_user_id: kind === 'forward' ? Number(member) : null,
        enabled,
        keep_copy: kind === 'forward' ? keepCopy : false,
      })
      setLocal('')
      setEnabled(true)
      setKeepCopy(true)
      await reload()
    }, 'Could not save the address')
  }

  // Flips one route on or off through the same PUT, keeping everything else as it is.
  async function toggleRoute(r: MailRouteOut, change: { enabled?: boolean; keep_copy?: boolean } = { enabled: !r.enabled }) {
    await run(async () => {
      await saveMailRoute(workspace, domain.id, {
        local_part: r.local_part,
        kind: r.kind,
        agent_slug: r.agent_slug,
        forward_to_user_id: r.forward_to_user_id ?? null,
        enabled: r.enabled,
        keep_copy: r.keep_copy,
        ...change,
      })
      await reload()
    }, 'Could not change the address')
  }

  const canSave = local.trim() !== '' && (kind === 'drop' || kind === 'team' || (kind === 'agent' ? agent !== '' : member !== ''))

  // Set up once: first while any record is missing, then folded at the bottom.
  const dns = owned && (
    <div>
      <div className="flex flex-wrap items-center gap-3">
        <h4 className={heading}>DNS records</h4>
        {dnsOk && (
          <>
            <span className="text-[12px] text-success" data-testid="mail-records-summary">
              {`All ${domain.records.length} in place`}
            </span>
            <Button variant="link" size="inline" className="text-[12px]" aria-expanded={showDns}
              onClick={() => setShowDns((v) => !v)}>
              {showDns ? 'Hide records' : 'Show records'}
            </Button>
          </>
        )}
        <Button variant="outline" size="xs" disabled={busy}
          title={domain.verification_error ? 'Re-check DNS and restart SES verification' : undefined}
          onClick={() => void run(async () => onChange(await refreshMailDomain(workspace, domain.id)), 'Could not re-check')}>
          {domain.verification_error ? 'Re-check and restart verification' : 'Re-check'}
        </Button>
      </div>
      {(!dnsOk || showDns) && (
        <div className="overflow-x-auto"><table className="mt-1 w-full text-[12px]" data-testid="mail-records">
          <thead className="text-left text-muted-foreground">
            <Tr rule="bottom">
              <Th density="compact-gap">Purpose</Th>
              <Th density="compact-gap">Type</Th>
              <Th density="compact-gap">Name</Th>
              <Th density="compact-gap">Value</Th>
              <Th density="compact-gap">Priority</Th>
              <Th>Status</Th>
            </Tr>
          </thead>
          <tbody>
            {domain.records.map((r, i) => (
              <Tr rule="bottom" top key={`${r.purpose}-${i}`}>
                <Td density="cozy-gap" tone="foreground">{r.purpose}</Td>
                <Td density="cozy-gap" tone="secondary">{r.type}</Td>
                <Td density="cozy-gap" tone="secondary" mono className="break-all">{r.name}</Td>
                <Td density="cozy-gap">
                  <span className="break-all font-mono text-foreground">{r.value}</span>{' '}
                  <CopyButton text={r.value} aria-label={`Copy ${r.purpose} value`} />
                </Td>
                <Td density="cozy-gap" tone="secondary">{r.priority ?? ''}</Td>
                <Td density="cozy">
                  {r.ok ? <span className="text-success">✓</span> : <span className="text-destructive">✗</span>}
                  {!r.ok && r.found.length > 0 && (
                    <span className="ml-1 break-all text-muted-foreground">found: {r.found.join(', ')}</span>
                  )}
                  {!r.ok && r.note && <span className="ml-1 text-muted-foreground">{r.note}</span>}
                </Td>
              </Tr>
            ))}
          </tbody>
        </table></div>
      )}
    </div>
  )

  return (
    <section className="flex flex-col gap-4" data-testid={`mail-domain-${domain.id}`}>
      <div className="flex flex-wrap items-center gap-3 text-[13px]">
        <h3 className="text-[14px] font-semibold text-foreground">{domain.name}</h3>
        <span className={status.cls}>{status.label}</span>
        <span className="text-muted-foreground">Receiving: {domain.receiving ? 'live' : 'not yet'}</span>
        {!owned && (
          <span className="text-muted-foreground" data-testid="mail-shared-from">
            Shared from {domain.owner_workspace}
          </span>
        )}
      </div>

      {/* What needs doing comes first: a problem with the domain, then the DNS records
          while any is missing, then the addresses (the routine job here) and the domain's
          settings. Once every record checks out, DNS folds away below them; removing the
          domain is last. */}
      {owned && domain.verification_error && (
        <p className="text-[12px] text-destructive" data-testid="mail-verification-error">
          {domain.verification_error}
          <span className="block text-muted-foreground">
            Re-check restarts SES verification when the DNS records are green (at most every 10 minutes).
          </span>
        </p>
      )}
      {owned && domain.restart_note && (
        <p className="text-[12px] text-muted-foreground" data-testid="mail-restart-note">{domain.restart_note}</p>
      )}
      {owned && !domain.receiving && domain.mx_provider && (
        <p className="text-[12px] text-warning" data-testid="mail-mx-elsewhere">
          {domain.mx_points_at_google
            ? `This domain's MX points at Google, so its mail goes to Gmail, not here. Google Workspace sign-in and Drive work without Gmail — keep canopy's MX record (under DNS records) and the agents' mail stays here.`
            : `${domain.mx_provider} currently receives mail for this domain — switching MX moves all of it here.`}
        </p>
      )}
      {spfMany && (
        <p className="text-[12px] text-warning">
          Only one SPF record may exist on a domain. This domain has several; replace them all with the SPF value under DNS records.
        </p>
      )}
      {domain.status === 'suspended' && (
        <p className="flex items-center gap-2 text-[12px] text-destructive">
          Sending suspended{domain.suspended_reason ? `: ${domain.suspended_reason}` : ''}
          {manage && owned && (
            <Button variant="outline" size="xs" disabled={busy}
              onClick={() => void run(async () => onChange(await updateMailDomain(workspace, domain.id, { unsuspend: true })), 'Could not lift the suspension')}>
              Lift suspension
            </Button>
          )}
        </p>
      )}

      {!dnsOk && dns}

      <div>
        <h4 className={heading}>Addresses</h4>
        {owned && manage ? (
          <label className="mt-1 flex items-start gap-2 text-[12px] text-foreground" data-testid="mail-agent-addresses">
            <Switch
              label="Give every agent an address"
              checked={domain.agent_addresses ?? false}
              disabled={busy}
              onCheckedChange={(on) => {
                void run(async () => onChange(await updateMailDomain(workspace, domain.id, { agent_addresses: on })),
                  'Could not change the agent addresses')
              }}
            />
            <span>
              Give every agent an address: <span className="font-mono">{`<agent>@${domain.name}`}</span>
              <span className="block text-muted-foreground">
                Every agent in this workspace and in the workspaces this domain is shared with, kept up to date
                as agents are added or moved. An address someone already has is never taken.
              </span>
            </span>
          </label>
        ) : domain.agent_addresses ? (
          <p className="mt-1 text-[12px] text-muted-foreground" data-testid="mail-agent-addresses">
            {`Every agent here gets <agent>@${domain.name} automatically.`}
          </p>
        ) : null}
        {(domain.agent_addresses_skipped ?? []).length > 0 && (
          <p className="mt-1 text-[12px] text-warning" data-testid="mail-agent-addresses-skipped">
            {`No automatic address for ${(domain.agent_addresses_skipped ?? []).join(', ')}: another route already has it.`}
          </p>
        )}
        {domain.routes.length === 0 ? (
          <p className="mt-1 text-[12px] text-muted-foreground">No addresses yet.</p>
        ) : (
          <div className="overflow-x-auto"><table className="mt-1 w-full text-[12px]" data-testid="mail-routes">
            <thead className="text-left text-muted-foreground">
              <Tr rule="bottom">
                <Th density="compact-gap">Address</Th>
                <Th density="compact-gap">Goes to</Th>
                <Th density="compact-gap">Enabled</Th>
                <Th density="compact-gap" title="Also keep each forwarded message in the member's canopy inbox, readable only by them">
                  Keep a copy in canopy
                </Th>
                {manage && <Th weight="inherit" />}
              </Tr>
            </thead>
            <tbody>
              {domain.routes.map((r) => (
                <Tr rule="bottom" key={r.id}>
                  <Td density="cozy-gap" tone="foreground">
                    {r.address}
                    {r.auto && (
                      <span className="ml-2 rounded bg-muted px-1.5 py-0.5 text-[10px] text-muted-foreground"
                        title="Made by “Give every agent an address”. Editing it makes it yours.">
                        automatic
                      </span>
                    )}
                  </Td>
                  <Td density="cozy-gap" tone="secondary">{goesTo(r)}</Td>
                  <Td density="cozy-gap" tone="secondary">
                    {manage ? (
                      <label className="-my-2.5 inline-flex min-h-11 min-w-11 cursor-pointer items-center justify-center">
                        <Switch
                          label={`Enabled: ${r.address}`}
                          checked={r.enabled}
                          disabled={busy}
                          onCheckedChange={() => void toggleRoute(r)}
                        />
                      </label>
                    ) : (r.enabled ? 'Yes' : 'No')}
                  </Td>
                  <Td density="cozy-gap" tone="secondary" data-testid={`keep-copy-${r.local_part}`}>
                    {r.kind !== 'forward' ? (
                      <span className="text-muted-foreground" title="Only forwarding addresses can keep a copy">—</span>
                    ) : manage ? (
                      <label className="-my-2.5 inline-flex min-h-11 cursor-pointer items-center gap-1.5">
                        <Switch
                          label={`Keep a copy in canopy: ${r.address}`}
                          checked={r.keep_copy}
                          disabled={busy}
                          onCheckedChange={() => void toggleRoute(r, { keep_copy: !r.keep_copy })}
                        />
                        {r.keep_copy ? 'On' : 'Off'}
                      </label>
                    ) : (r.keep_copy ? 'On' : 'Off')}
                  </Td>
                  {manage && (
                    <Td density="cozy" nowrap align="right">
                      <Button variant="link" size="inline" className="px-2"
                        onClick={() => {
                          setLocal(r.local_part); setKind(r.kind as Kind); setAgent(r.agent_slug)
                          setMember(r.forward_to_user_id ? String(r.forward_to_user_id) : '')
                          setEnabled(r.enabled); setKeepCopy(r.kind === 'forward' ? r.keep_copy ?? true : true)
                        }}>Edit</Button>
                      {!r.auto && <Button variant="link-danger" size="inline" className="px-2" disabled={busy}
                        onClick={async () => {
                          if (!(await confirmAction({ title: `Remove ${r.address}?`, body: 'It stops receiving mail. Existing threads are kept.', action: 'Remove', destructive: true }))) return
                          void run(async () => { await deleteMailRoute(workspace, domain.id, r.id); await reload() }, 'Could not remove the address')
                        }}>
                        Remove
                      </Button>}
                    </Td>
                  )}
                </Tr>
              ))}
            </tbody>
          </table></div>
        )}

        {manage && (
          <div className="mt-2 flex flex-wrap items-center gap-2">
            <input aria-label="Local part" placeholder={owned ? 'jjackson, or * for everything else' : 'jjackson'} value={local}
              onChange={(e) => setLocal(e.target.value)} className="w-56" />
            <select aria-label="Route kind" value={kind} onChange={(e) => setKind(e.target.value as Kind)}>
              <option value="agent">Agent</option>
              <option value="forward">Forward to member</option>
              <option value="drop">Drop</option>
              {team && <option value="team">Whole team</option>}
            </select>
            {kind === 'team' && (
              <span className="text-[12px] text-foreground-secondary" data-testid="team-address-hint">
                {teamAddress && teamAddress !== `${local.trim().toLowerCase()}@${domain.name}`
                  ? `This team's address is ${teamAddress}. Remove it first to use another.`
                  : 'Mail to it reaches every agent in this team that has its own address.'}
              </span>
            )}
            {kind === 'agent' && (
              <AgentPicker agents={agents} value={agent} onChange={setAgent}
                placeholder="Choose an agent" empty="This workspace has no agent to route mail to." />
            )}
            {kind === 'forward' && (
              <select aria-label="Member" value={member} onChange={(e) => setMember(e.target.value)}>
                <option value="">Choose a member</option>
                {members.map((m) => <option key={m.user_id} value={m.user_id}>{`${m.email} (${m.role})`}</option>)}
              </select>
            )}
            <label className="inline-flex min-h-11 cursor-pointer items-center gap-1.5 text-[12px] text-foreground-secondary sm:min-h-0">
              <input type="checkbox" checked={enabled} onChange={(e) => setEnabled(e.target.checked)}
                aria-label="Enabled" className="h-3.5 w-3.5 accent-primary" />
              Enabled
            </label>
            {kind === 'forward' && (
              <label className="inline-flex min-h-11 cursor-pointer items-center gap-1.5 text-[12px] text-foreground-secondary sm:min-h-0"
                title="Also keep each message in that member's canopy inbox, readable only by them">
                <input type="checkbox" checked={keepCopy} onChange={(e) => setKeepCopy(e.target.checked)}
                  aria-label="Keep a copy in their canopy inbox" className="h-3.5 w-3.5 accent-primary" />
                Keep a copy in their canopy inbox
              </label>
            )}
            <Button size="sm" disabled={busy || !canSave} onClick={() => void saveRoute()}>
              Save address
            </Button>
          </div>
        )}
      </div>


      {manage && owned && domain.status !== 'pending' && (
        <ProductMail key={domain.daily_send_cap} workspace={workspace} domainId={domain.id} domainName={domain.name} />
      )}

      {manage && owned && domain.status !== 'pending' && <InboundMailLog workspace={workspace} domainId={domain.id} />}

      {(!owned || manage || domain.can_share || domain.can_set_sign_in || domain.sign_in) && (
        <div className="flex flex-col gap-3" data-testid="mail-settings">
          <h4 className={heading}>Settings</h4>
          {!owned && (
            <p className="text-[12px] text-muted-foreground">
              {`This workspace may send to ${domain.daily_send_cap} recipients a day from ${domain.name}.`}
            </p>
          )}

          {manage && owned && (
            <label className="flex items-center gap-2 text-[12px] text-muted-foreground">
              Daily send cap
              <input type="number" min={0} aria-label="Daily send cap" value={cap}
                onChange={(e) => setCap(e.target.value)} className="w-24" />
              <Button variant="outline" size="xs" disabled={busy || cap === '' || Number(cap) === domain.daily_send_cap}
                onClick={() => void run(async () => onChange(await updateMailDomain(workspace, domain.id, { daily_send_cap: Number(cap) })), 'Could not save the cap')}>
                Save
              </Button>
            </label>
          )}

          {owned && (domain.can_set_sign_in || domain.sign_in) && (
            <label className="flex items-start gap-2 text-[12px] text-foreground" data-testid="mail-sign-in">
              <Switch
                label={`People with a Google account @${domain.name} can sign in`}
                checked={domain.sign_in}
                disabled={busy || !domain.can_set_sign_in}
                onCheckedChange={(on) => {
                  void run(async () => onChange(await updateMailDomain(workspace, domain.id, { sign_in: on })),
                    'Could not change who may sign in')
                }}
              />
              <span>
                People with a Google account @{domain.name} (e.g. free Google Workspace logins) can sign in and ask to
                join this workspace.
                <span className="block text-muted-foreground">
                  They are let in at the workspace&rsquo;s auto-approve role, or an admin approves each one.
                </span>
              </span>
            </label>
          )}
          {domain.can_share && (
            <div data-testid="mail-shares">
              <h4 className={heading}>Shared with</h4>
              <p className="mt-1 text-[12px] text-muted-foreground">
                Each workspace listed, and every workspace below it, can add its own addresses here.
              </p>
              {(domain.shares ?? []).map((sh) => (
                <p key={sh.workspace} className="mt-1 flex items-center gap-2 text-[12px] text-foreground">
                  {sh.workspace}
                  <span className="text-muted-foreground">{`${sh.daily_send_cap}/day each`}</span>
                  <Button variant="link-danger" size="inline" className="px-2" disabled={busy}
                    onClick={async () => {
                      if (!(await confirmAction({ title: `Stop sharing ${domain.name} with ${sh.workspace}?`, body: 'Its addresses stop working; nothing is deleted.', action: 'Stop sharing' }))) return
                      void run(async () => onChange(await unshareMailDomain(workspace, domain.id, sh.workspace)), 'Could not stop sharing')
                    }}>
                    Stop sharing
                  </Button>
                </p>
              ))}
              <div className="mt-2 flex flex-wrap items-center gap-2">
                <input aria-label="Share with workspace" placeholder="workspace slug" value={shareWith}
                  onChange={(e) => setShareWith(e.target.value)} className="w-48" />
                <Button variant="outline" size="xs" disabled={busy || shareWith.trim() === ''}
                  onClick={() => void run(async () => {
                    onChange(await shareMailDomain(workspace, domain.id, shareWith.trim()))
                    setShareWith('')
                  }, 'Could not share the domain')}>
                  Share
                </Button>
              </div>
            </div>
          )}

        </div>
      )}

      {dnsOk && dns}

      {manage && owned && (
        <div className="border-t border-border pt-3">
          <Button variant="link-danger" size="inline" className="text-[12px]" disabled={busy}
            onClick={async () => {
              if (!(await confirmAction({ title: `Remove ${domain.name}?`, body: 'Its addresses stop receiving mail. Existing threads are kept.', action: 'Remove', destructive: true }))) return
              void run(async () => { await removeMailDomain(workspace, domain.id); onRemoved() }, 'Could not remove the domain')
            }}>
            Remove domain
          </Button>
        </div>
      )}

      {error && <p className="text-[12px] text-destructive" data-testid="mail-error">{error}</p>}
    </section>
  )
}

export function WorkspaceEmailPage(): JSX.Element {
  const { workspace: slug = '' } = useParams()
  const [list, setList] = useState<MailDomainListOut | null>(null)
  const [agents, setAgents] = useState<AgentOut[]>([])
  const [members, setMembers] = useState<MemberOut[]>([])
  const [lookupError, setLookupError] = useState<string | null>(null)
  const [name, setName] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  const load = useCallback(() => {
    listMailDomains(slug).then(setList).catch((e: unknown) => setError(errorText(e, 'Could not load email')))
  }, [slug])

  // Agents and members fill the route pickers; a failure is said, not swallowed.
  const addLookupError = (m: string) => setLookupError((prev) => (prev ? `${prev} ${m}` : m))

  useEffect(() => {
    load()
    setLookupError(null)
    listAgents().then((p) => setAgents(p.items.filter((a) => a.workspace === slug)))
      .catch((e: unknown) => addLookupError(`Could not load agents: ${errorText(e, 'unknown error')}`))
    listMembers(slug).then(setMembers)
      .catch((e: unknown) => addLookupError(`Could not load members: ${errorText(e, 'unknown error')}`))
  }, [slug, load])

  async function add() {
    setBusy(true)
    setError(null)
    try {
      await addMailDomain(slug, name.trim().toLowerCase())
      setName('')
      load()
    } catch (e: unknown) {
      setError(errorText(e, 'Could not add the domain'))
    } finally {
      setBusy(false)
    }
  }

  if (!list) {
    return error
      ? <p className="text-[13px] text-destructive" data-testid="mail-error">{error}</p>
      : <Loading />
  }

  return (
    <div className="flex max-w-5xl flex-col gap-5" data-testid="workspace-email">
      <section>
        <h2 className="text-[15px] font-semibold text-foreground">Email</h2>
        <p className="mt-1 max-w-3xl text-[13px] text-foreground-secondary">
          Addresses on your own domain, and where each one goes: an agent, a member of this workspace, or
          nowhere.{list.team ? ' A team can also have one address for all its agents: mail to it reaches each of them, and when one of them writes to it, the others.' : ''}{' '}
          <Link to={scopedPath(slug, '/mail')} className="text-primary underline">Your forwarded mail</Link>
        </p>
      </section>

      {!list.enabled ? (
        <p className="text-[13px] text-muted-foreground">Email domains are off on this deployment.</p>
      ) : (
        <>
          {lookupError && (
            <p className="text-[12px] text-destructive" data-testid="mail-lookup-error">{lookupError}</p>
          )}
          {!list.items.some((d) => d.owned) && list.can_manage && (
            <div className="flex flex-wrap items-center gap-2">
              <input aria-label="Domain" placeholder="example.com" value={name}
                onChange={(e) => setName(e.target.value)} className="w-64" />
              <Button size="sm" disabled={busy || name.trim() === ''} onClick={() => void add()}>
                Add domain
              </Button>
            </div>
          )}
          {list.items.map((d) => (
            <DomainSection key={d.id} workspace={slug} domain={d} agents={agents} members={members}
              team={list.team ?? false} teamAddress={list.team_address ?? ''}
              onChange={(next) => setList({ ...list, items: list.items.map((x) => (x.id === next.id ? next : x)) })}
              onRemoved={load} />
          ))}
          {error && <p className="text-[12px] text-destructive" data-testid="mail-error">{error}</p>}
        </>
      )}
    </div>
  )
}

export default WorkspaceEmailPage

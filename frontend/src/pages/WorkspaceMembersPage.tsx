import { useEffect, useMemo, useState, type JSX } from 'react'
import { copyText } from 'canopy-ui/lib'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { Button, Input, Table, TableBody, TableCell, TableHead, TableHeader, TableRow } from 'canopy-ui/ui'
import { useWorkspace } from '@/workspace/WorkspaceProvider'
import { useAuth } from '@/auth/AuthProvider'
import {
  createInvite,
  listInvites,
  listMembers,
  reissueInvite,
  removeMember,
  revokeInvite,
  setMemberRole,
  type InviteOut,
  type InviteRole,
  type MemberOut,
  type MemberRole,
} from '@/api/workspaces'
import { AddPersonForm, PeopleTable, type PersonRow } from '@/components/people/PeopleTable'
import { InviteAppMemberForm, type InvitableApp } from '@/components/people/InviteAppMemberForm'
import { getInstalledApp, listInstalledApps } from '@/api/workspaceApps'
import { AddToTeam } from '@/components/people/AddToTeam'
import { roleOptions } from '@/components/people/roles'
import { WorkspaceAgentDefaults } from '@/components/agents/WorkspaceAgentDefaults'
import { MemberLearningModeSection } from '@/components/people/MemberLearningMode'
import { WorkspaceCoachesSection } from '@/components/people/WorkspaceCoaches'
import { scopedPath } from '@/lib/scopedLinks'
import { Td, Th, Tr } from '@/components/DataTable'
import { grantableRoles, isAppMember, mayManageMember, memberRoleWord, roleAllows, ROLE_RANK, type Capability, type WorkspaceRole } from '@/lib/workspaceRoles'
import { emailOutcomeText, inviteExpiryLabel, inviteLink, isInviteOutstanding, isInvitePending, type EmailStatus } from './workspaceInvites'
import { ApiError } from '@/api/problem'
import { PageHeader } from '@/components/PageHeader'



// What each workspace role may do, as a table read off MINIMUM_ROLE (the mirror
// of apps/workspaces/permissions.py), so it cannot drift from what the server
// enforces. Workspace roles are not agent roles: a workspace ADMIN runs the
// workspace but holds no agent's keys; a workspace OWNER is every agent's admin.
const ROLE_COLUMNS: WorkspaceRole[] = ['viewer', 'editor', 'admin', 'owner', 'superuser']
const PERMISSION_ROWS: { label: string; capability: Capability }[] = [
  { label: 'Read the workspace, ask its agents', capability: 'read' },
  { label: 'Create and change content, send agents work', capability: 'agent.work' },
  { label: 'Every log, runners and the fleet map', capability: 'logs.read' },
  { label: 'Invite and manage members below admin', capability: 'members.manage' },
  { label: 'Integrations: Slack, email, connectors', capability: 'integrations' },
  { label: 'Retention and admission rules', capability: 'retention.manage' },
  { label: 'The shared vault, host sites, deleting the workspace', capability: 'own' },
]

/** What happens to an agent's outbound actions (email, a post, anything that leaves canopy)
 *  in a run someone in each role starts. Not a capability: it is the turn-mode ladder
 *  (apps/harness/turn_mode.py). By default a viewer is answered in read mode; everyone
 *  from editor is on the workspace's editor line, which is manual only, so their runs
 *  wait for an agent admin; an owner is every agent's admin. */
const OUTBOUND: Record<WorkspaceRole, string> = {
  viewer: 'Answers only',
  editor: 'Wait for approval',
  admin: 'Wait for approval',
  owner: 'Run',
  superuser: 'Run',
}

/** An app member (or any role this build does not know) sorts below a viewer. */
function roleRank(role: string): number {
  return role in ROLE_RANK ? ROLE_RANK[role as WorkspaceRole] : -1
}

export function WorkspaceMembersPage(): JSX.Element | null {
  const { workspace: slug } = useParams()
  const navigate = useNavigate()
  const { workspaces, refresh: refreshWorkspaces } = useWorkspace()
  // What I may do here, asked by capability (lib/workspaceRoles mirrors
  // apps/workspaces/permissions.py): an admin manages members and invites
  // strictly below admin; an owner manages everyone.
  const here = workspaces.find((w) => w.slug === slug)
  const myRole = here?.role
  // A team takes people and agents already in the organisation, named one by one: no invites.
  const isTeam = here?.kind === 'team'
  const canManage = roleAllows(myRole, 'members.manage')
  const grantable = grantableRoles(myRole) as InviteRole[]
  const auth = useAuth()
  const myEmail = auth.status === 'authenticated' ? auth.user.email.toLowerCase() : null

  const [members, setMembers] = useState<MemberOut[] | null>(null)
  const [invites, setInvites] = useState<InviteOut[] | null>(null)
  const [loadError, setLoadError] = useState<string | null>(null)
  const [rowError, setRowError] = useState<string | null>(null)

  const [created, setCreated] = useState<{ email: string; link: string; status: EmailStatus | null } | null>(null)
  const [copied, setCopied] = useState(false)
  // Per-row link actions on an outstanding invite: which row's link was just
  // copied, which is mid-reissue, and the fresh link a reissue produced (shown
  // on screen too, since the clipboard can be blocked).
  const [copiedInviteId, setCopiedInviteId] = useState<number | null>(null)
  const [reissuingId, setReissuingId] = useState<number | null>(null)
  const [reissued, setReissued] = useState<{ email: string; link: string; status: EmailStatus | null } | null>(null)

  useEffect(() => {
    if (!slug) return
    let cancelled = false
    setMembers(null)
    setInvites(null)
    setLoadError(null)
    Promise.all([listMembers(slug), listInvites(slug)])
      .then(([m, i]) => {
        if (cancelled) return
        setMembers(m)
        setInvites(i)
      })
      .catch((e: unknown) => {
        if (cancelled) return
        if (e instanceof ApiError && e.status === 404) {
          // Non-member — the API 404s rather than leaking existence. Bounce
          // to the workspace home instead of showing a broken members page.
          navigate('/', { replace: true })
          return
        }
        setLoadError(e instanceof Error ? e.message : 'Failed to load members')
      })
    return () => {
      cancelled = true
    }
  }, [slug, navigate])

  // The apps I may invite someone to use as an app member: those I maintain that have an app
  // role an app member can hold. Asked only of someone who manages members.
  const [invitableApps, setInvitableApps] = useState<InvitableApp[]>([])
  useEffect(() => {
    if (!slug || !canManage || isTeam) return
    let cancelled = false
    listInstalledApps(slug)
      .then((summaries) => Promise.all(summaries.map((a) => getInstalledApp(slug, a.key).catch(() => null))))
      .then((apps) => {
        if (cancelled) return
        setInvitableApps(apps.flatMap((a) => (a && a.may_maintain && (a.app_member_roles ?? []).length
          ? [{ key: a.key, name: a.name, roles: a.app_member_roles ?? [] }] : [])))
      })
      .catch(() => { if (!cancelled) setInvitableApps([]) })
    return () => { cancelled = true }
  }, [slug, canManage, isTeam])

  // Search by name, address or role; sort by name (the default) or by role, highest first.
  const [query, setQuery] = useState('')
  const [sortBy, setSortBy] = useState<'name' | 'role'>('name')
  const people = useMemo(() => {
    if (members === null) return null
    const q = query.trim().toLowerCase()
    const nameOf = (m: MemberOut) => (m.display_name || m.email).toLowerCase()
    const shown = q
      ? members.filter((m) => [m.display_name, m.email, m.role, m.agent_slug].some((f) => f?.toLowerCase().includes(q)))
      : [...members]
    return shown.sort((a, b) =>
      (sortBy === 'role' ? roleRank(b.role) - roleRank(a.role) : 0) || nameOf(a).localeCompare(nameOf(b)))
  }, [members, query, sortBy])

  const outstandingInvites = useMemo(() => (invites ?? []).filter(isInviteOutstanding), [invites])
  // Owners of a parent workspace own this one too (`inherited`). They count
  // toward "is anyone else an owner" — the server lets the last DIRECT owner
  // step down beside them — but they have no row here to change or remove.
  const directOwnerCount = useMemo(
    () => (members ?? []).filter((m) => m.role === 'owner' && !m.inherited).length,
    [members],
  )
  const hasInheritedOwner = useMemo(() => (members ?? []).some((m) => m.inherited), [members])

  // Both reject on failure: the shared PeopleTable shows the error inline on
  // the row that failed, which is where the person is looking.
  async function handleRoleChange(userId: number, role: MemberRole) {
    if (!slug) return
    const updated = await setMemberRole(slug, userId, role)
    setMembers((prev) => (prev ?? []).map((m) => (m.user_id === userId ? updated : m)))
    // The cached workspace list (header switcher, this page's own `canManage`)
    // is fetched once and otherwise never invalidated — if I just changed
    // MY OWN role, refresh it now so `canManage` reflects reality immediately
    // instead of continuing to render owner-only controls I can no longer
    // use until a full page reload (see WorkspaceProvider.refresh's docstring).
    if (myEmail && updated.email.toLowerCase() === myEmail) {
      void refreshWorkspaces()
    }
  }

  async function handleRemoveMember(userId: number) {
    if (!slug) return
    await removeMember(slug, userId)
    setMembers((prev) => (prev ?? []).filter((m) => m.user_id !== userId))
  }

  async function handleRevoke(inviteId: number) {
    if (!slug) return
    setRowError(null)
    try {
      await revokeInvite(slug, inviteId)
      setInvites((prev) => (prev ?? []).filter((i) => i.id !== inviteId))
      setReissued((prev) => (prev && invites?.find((i) => i.id === inviteId)?.email === prev.email ? null : prev))
    } catch (e) {
      setRowError(e instanceof Error ? e.message : 'Failed to revoke invite')
    }
  }

  async function copyInviteLink(inv: InviteOut) {
    if (await copyText(inviteLink(inv.token))) {
      setCopiedInviteId(inv.id)
    } else {
      // clipboard blocked — fall back to putting the link on screen to select by hand
      setReissued({ email: inv.email, link: inviteLink(inv.token), status: null })
    }
  }

  async function handleReissue(inv: InviteOut) {
    if (!slug) return
    setRowError(null)
    setReissuingId(inv.id)
    setCopiedInviteId(null)
    try {
      const fresh = await reissueInvite(slug, inv.id)
      setInvites((prev) => (prev ?? []).map((i) => (i.id === fresh.id ? fresh : i)))
      setReissued({ email: fresh.email, link: inviteLink(fresh.token), status: fresh.email_status ?? null })
    } catch (e) {
      setRowError(e instanceof Error ? e.message : 'Failed to resend the invite')
    } finally {
      setReissuingId(null)
    }
  }

  // Rejects on failure; the shared add row shows the server's words inline.
  async function handleCreateInvite(email: string, role: InviteRole) {
    if (!slug) return
    setCreated(null)
    setCopied(false)
    const inv = await createInvite(slug, email, role)
    // Re-inviting an address with an outstanding invite returns THAT row
    // (re-armed server-side), not a new one — replace, don't duplicate.
    setInvites((prev) => [inv, ...(prev ?? []).filter((i) => i.id !== inv.id)])
    setCreated({ email: inv.email, link: inviteLink(inv.token), status: inv.email_status ?? null })
  }

  async function handleCopy() {
    if (!created) return
    // Clipboard blocked (e.g. insecure context): the link is still on screen to select by hand.
    if (await copyText(created.link)) setCopied(true)
  }

  if (!slug) return null

  return (
    <div className="max-w-4xl">
      {loadError && <div className="mb-4 text-sm text-destructive">{loadError}</div>}
      {rowError && <div className="mb-4 text-sm text-destructive">{rowError}</div>}

      <div className="mb-8">
        <PageHeader
          title="Members"
          count={people?.length}
          actions={isTeam ? undefined :
            <Link
              to={scopedPath(slug, '/settings/member-tree')}
              className="text-[13px] text-primary hover:underline"
            >
              Members across workspaces
            </Link>
          }
        />
        {members !== null && members.length > 5 && (
          <div className="mb-3 flex flex-wrap items-center gap-2">
            <Input
              type="search"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="Search by name, email or role"
              aria-label="Search members"
              className="h-8 max-w-xs text-[13px]"
            />
            <label className="flex items-center gap-1.5 text-[13px] text-muted-foreground">
              Sort by
              <select
                value={sortBy}
                onChange={(e) => setSortBy(e.target.value as 'name' | 'role')}
                aria-label="Sort members"
                className="h-8 rounded-md border border-border bg-background px-2 text-[13px] text-foreground"
              >
                <option value="name">Name</option>
                <option value="role">Role</option>
              </select>
            </label>
          </div>
        )}
        {people === null ? (
          <div className="h-24 animate-pulse rounded-lg bg-muted" />
        ) : (
          <PeopleTable
            actions={canManage}
            rows={people.map((m): PersonRow => {
              const isSoleOwner =
                m.role === 'owner' && !m.inherited && directOwnerCount === 1 && !hasInheritedOwner
              // A row I may act on: below me (an owner may act on anyone).
              const manageable = !m.inherited && mayManageMember(myRole, m.role)
              // An app member is in for named apps (their `label` says which): removed like anyone,
              // never re-roled from here — an app member is made only by an app-member invite.
              const guest = isAppMember(m.role)
              return {
                key: m.user_id,
                name: m.display_name || m.email,
                email: m.email,
                actor: m.agent_slug
                  ? { kind: 'agent', slug: m.agent_slug, name: m.display_name || null }
                  : { kind: 'person', email: m.email, name: m.display_name || null },
                href: scopedPath(slug, `/members/${m.user_id}`),
                role: m.role,
                options: roleOptions(grantable),
                editable: manageable && !guest,
                roleLabel: guest ? 'App member' : undefined,
                roleDisabled: isSoleOwner,
                why: m.is_test
                  ? `Test · ${guest ? m.label || 'App member' : 'a login made for testing'}`
                  : guest
                  ? m.label || 'App member'
                  : m.inherited
                  ? 'via parent workspace'
                  : manageable && isSoleOwner
                    ? 'Only owner — promote someone else first'
                    : null,
                onRoleChange: (next) => handleRoleChange(m.user_id, next as MemberRole),
                onRemove: manageable || (guest && canManage) ? () => handleRemoveMember(m.user_id) : undefined,
              }
            })}
          />
        )}
      </div>

      {canManage && isTeam && members !== null && (
        <AddToTeam team={slug} roles={grantable as readonly MemberRole[]} onAdded={(m) => setMembers((prev) => [...(prev ?? []), m])} />
      )}

      {canManage && !isTeam && (
        <div className="mb-8 rounded-lg border border-border bg-card p-5">
          <h2 className="mb-3 text-sm font-semibold text-foreground">Invite someone</h2>
          <AddPersonForm
            options={roleOptions(grantable)}
            defaultRole="viewer"
            onAdd={(email, role) => handleCreateInvite(email, role as InviteRole)}
            submitLabel="Send invite"
            busyLabel="Sending…"
            placeholder="teammate@example.com"
          />
          {invitableApps.length > 0 && (
            <div className="mt-5 border-t border-border pt-4">
              <h3 className="mb-1 text-sm font-semibold text-foreground">Invite someone to use one app</h3>
              <p className="mb-3 text-[13px] text-muted-foreground">
                An app member sees only that app, at the app role you choose, and nothing else of this workspace.
              </p>
              <InviteAppMemberForm
                workspace={slug}
                apps={invitableApps}
                onInvited={(inv) => setInvites((prev) => [inv, ...(prev ?? []).filter((i) => i.id !== inv.id)])}
              />
            </div>
          )}

          {created && (
            <div
              className={
                created.status === 'sent'
                  ? 'mt-4 rounded-lg border border-success/30 bg-success/5 p-4'
                  : 'mt-4 rounded-lg border border-warning/30 bg-warning/5 p-4'
              }
            >
              <p className="text-[12px] font-semibold text-foreground">
                {emailOutcomeText(created.status, created.email)}
              </p>
              <div className="mt-2 flex items-center gap-2">
                <code className="min-w-0 flex-1 truncate rounded bg-background px-2 py-1 text-[12px] text-foreground-secondary">
                  {created.link}
                </code>
                <Button type="button" size="sm" variant="outline" onClick={() => void handleCopy()}>
                  {copied ? 'Copied!' : 'Copy link'}
                </Button>
              </div>
            </div>
          )}
        </div>
      )}

      <WorkspaceAgentDefaults workspace={slug} />

      {!isTeam && <div className="mb-8">
        <PageHeader title="Pending invites" count={outstandingInvites.length} />
        {reissued && (
          <div className="mb-3 rounded-lg border border-primary/30 bg-primary/5 p-4">
            <p className="text-[12px] font-semibold text-foreground">
              {reissued.status === null
                ? `Invite link for ${reissued.email}:`
                : `New link for ${reissued.email}; the previous one no longer works. ${emailOutcomeText(reissued.status, reissued.email)}`}
            </p>
            <code className="mt-2 block truncate rounded bg-background px-2 py-1 text-[12px] text-foreground-secondary">
              {reissued.link}
            </code>
          </div>
        )}
        {invites === null ? (
          <div className="h-16 animate-pulse rounded-lg bg-muted" />
        ) : outstandingInvites.length === 0 ? (
          <p className="text-[13px] text-muted-foreground">No pending invites.</p>
        ) : (
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Email</TableHead>
                <TableHead>Role</TableHead>
                <TableHead>Status</TableHead>
                <TableHead>Invited</TableHead>
                {canManage && <TableHead className="text-right">Actions</TableHead>}
              </TableRow>
            </TableHeader>
            <TableBody>
              {outstandingInvites.map((inv) => {
                const live = isInvitePending(inv)
                return (
                  <TableRow key={inv.id}>
                    <TableCell className="whitespace-normal text-foreground">{inv.email}</TableCell>
                    <TableCell>
                      <span className="capitalize">{memberRoleWord(inv.role)}</span>
                      {isAppMember(inv.role) && (
                        <div className="text-[11px] text-muted-foreground">
                          {Object.entries((inv.scope as { apps?: Record<string, string> } | undefined)?.apps ?? {})
                            .map(([key, r]) => `${invitableApps.find((a) => a.key === key)?.name ?? key} (${r})`)
                            .join(', ')}
                        </div>
                      )}
                    </TableCell>
                    <TableCell className={live ? 'text-muted-foreground' : 'text-warning'}>
                      {inviteExpiryLabel(inv)}
                    </TableCell>
                    <TableCell className="whitespace-normal text-muted-foreground">
                      {inv.created_at ? new Date(inv.created_at).toLocaleDateString() : '—'}
                      {inv.invited_by_email && <span> · {inv.invited_by_email}</span>}
                      {inv.last_emailed_at && (
                        <div className="text-[11px]">emailed {new Date(inv.last_emailed_at).toLocaleString()}</div>
                      )}
                    </TableCell>
                    {canManage && (
                      <TableCell className="text-right">
                        {mayManageMember(myRole, null, inv.role) && (
                        <div className="flex justify-end gap-1">
                          {live && (
                            <Button
                              type="button"
                              variant="ghost"
                              size="sm"
                              onClick={() => void copyInviteLink(inv)}
                              aria-label={`Copy invite link for ${inv.email}`}
                            >
                              {copiedInviteId === inv.id ? 'Copied!' : 'Copy link'}
                            </Button>
                          )}
                          <Button
                            type="button"
                            variant="ghost"
                            size="sm"
                            disabled={reissuingId === inv.id}
                            onClick={() => void handleReissue(inv)}
                            aria-label={`Resend invite to ${inv.email}`}
                            title="Emails a new link; the previous link stops working"
                          >
                            {reissuingId === inv.id ? 'Sending…' : 'Resend'}
                          </Button>
                          <Button
                            type="button"
                            variant="ghost"
                            size="sm"
                            onClick={() => void handleRevoke(inv.id)}
                            aria-label={`Revoke invite to ${inv.email}`}
                          >
                            Revoke
                          </Button>
                        </div>
                        )}
                      </TableCell>
                    )}
                  </TableRow>
                )
              })}
            </TableBody>
          </Table>
        )}
      </div>}

      {slug && <WorkspaceCoachesSection slug={slug} canManage={roleAllows(myRole, 'own')} />}

      {slug && roleAllows(myRole, 'own') && <MemberLearningModeSection slug={slug} />}

      <div className="rounded-lg border border-border bg-card p-5" data-testid="workspace-role-help">
        <h2 className="mb-2 text-sm font-semibold text-foreground">What each role can do</h2>
        {/* Five roles do not fit a phone beside the labels: the table scrolls, and each
            role heading has its own padding so the row never reads as one word. */}
        <div className="-mx-1 overflow-x-auto px-1">
        <table className="w-full min-w-[34rem] text-[12px] text-foreground-secondary">
          <thead>
            <Tr head="label">
              <Th srOnly>Permission</Th>
              {ROLE_COLUMNS.map((r) => (
                <Th key={r} density="dense" align="center">{r.charAt(0).toUpperCase() + r.slice(1)}</Th>
              ))}
            </Tr>
          </thead>
          <tbody>
            {PERMISSION_ROWS.map((row) => (
              <Tr key={row.capability} rule="top">
                <Td>{row.label}</Td>
                {ROLE_COLUMNS.map((r) => (
                  <Td key={r} density="dense" align="center">
                    {roleAllows(r, row.capability)
                      ? <span aria-label="yes" className="text-foreground">✓</span>
                      : <span aria-label="no" className="text-muted-foreground">·</span>}
                  </Td>
                ))}
              </Tr>
            ))}
            <Tr rule="top" data-testid="role-outbound">
              <Td>Outbound actions in a run they start (email, posts)</Td>
              {ROLE_COLUMNS.map((r) => (
                <Td key={r} density="dense" align="center"
                  className={OUTBOUND[r] === 'Run' ? 'text-foreground' : 'text-muted-foreground'}>
                  {OUTBOUND[r]}
                </Td>
              ))}
            </Tr>
          </tbody>
        </table>
        </div>
        <p className="m-0 mt-2 text-[11px] text-muted-foreground">
          &ldquo;Wait for approval&rdquo; means an admin of that agent approves first. An admin holds no
          agent&rsquo;s keys unless made one. An owner is every agent&rsquo;s admin and gets the
          workspace&rsquo;s alert and access-request email. A superuser can do everything an owner can,
          here and in every workspace below, without the email.
        </p>
      </div>
    </div>
  )
}

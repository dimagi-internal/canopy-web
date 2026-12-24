import { useCallback, useEffect, useState, type JSX } from 'react'

import { Button, confirmAction } from 'canopy-ui/ui'
import {
  listInvites,
  listMembers,
  removeAppMemberApp,
  revokeInvite,
  setAppMemberApp,
  type InviteOut,
  type MemberOut,
} from '@/api/workspaces'
import type { InstalledApp } from '@/api/workspaceApps'
import { InviteAppMemberForm } from '@/components/people/InviteAppMemberForm'
import { RoleSelect } from '@/components/people/RoleSelect'
import { roleOptions } from '@/components/people/roles'
import { isAppMember } from '@/lib/workspaceRoles'
import { Td, Tr } from '@/components/DataTable'
import { appInvites, inviteExpiryLabel } from './workspaceInvites'

type Apps = { apps?: Record<string, string> }
const appsOf = (scope: unknown): Record<string, string> => (scope as Apps | undefined)?.apps ?? {}

/**
 * The people who use ONE app without being in its workspace: app members
 * (docs/architecture/access.md § App members) — a household's assistant, a contractor. Each sees
 * this app, at their app role, and nothing else of the workspace. Shown to someone who manages
 * members and maintains the app, the two rights inviting one needs.
 */
export function AppMembers({ workspace, app }: { workspace: string; app: InstalledApp }): JSX.Element | null {
  const roles = app.app_member_roles ?? []
  const [members, setMembers] = useState<MemberOut[] | null>(null)
  const [invites, setInvites] = useState<InviteOut[]>([])
  const [error, setError] = useState<string | null>(null)

  const load = useCallback(() => {
    listMembers(workspace).then(
      (ms) => setMembers(ms.filter((m) => isAppMember(m.role) && appsOf(m.scope)[app.key] !== undefined)),
      () => setMembers([]),
    )
    listInvites(workspace).then((is) => setInvites(appInvites(is, app.key)), () => setInvites([]))
  }, [workspace, app.key])
  useEffect(load, [load])

  if (roles.length === 0) return null

  const change = (fn: () => Promise<unknown>) => {
    setError(null)
    fn().then(load, (e: unknown) => setError(e instanceof Error ? e.message : String(e)))
  }
  const removeFromApp = async (m: MemberOut) => {
    const others = Object.keys(appsOf(m.scope)).filter((k) => k !== app.key)
    const who = m.display_name || m.email
    const yes = await confirmAction({
      title: `Take ${who} out of ${app.name}?`,
      body: others.length ? 'They keep their other apps.' : 'It is their only app, so they leave the workspace too.',
      action: 'Take them out',
      destructive: true,
    })
    if (yes) change(() => removeAppMemberApp(workspace, m.user_id, app.key))
  }

  return (
    <section className="rounded-lg border border-border bg-card">
      <header className="border-b border-border px-4 py-2.5">
        <h2 className="font-semibold">App members</h2>
      </header>
      <div className="space-y-3 p-4">
        <p className="text-sm text-muted-foreground">
          People who use {app.name} without being in the workspace. They see {app.name} and nothing else of it;
          their app role says what they can do here. The agents this app offers reach them by that role.
        </p>
        {error && <div className="text-sm text-destructive">{error}</div>}
        <div className="overflow-x-auto">
          <table className="w-full text-sm">
            <tbody>
              {(members ?? []).map((m) => {
                const others = Object.keys(appsOf(m.scope)).filter((k) => k !== app.key)
                return (
                  <Tr rule="bottom-last" key={m.user_id}>
                    <Td density="cozy">
                      {m.display_name || m.email}
                      {m.display_name && <div className="text-xs text-muted-foreground">{m.email}</div>}
                      {others.length > 0 && <div className="text-xs text-muted-foreground">{m.label.replace(/^App member: /, 'In ')}</div>}
                    </Td>
                    <Td density="cozy">
                      <RoleSelect ariaLabel={`App role for ${m.email}`} value={appsOf(m.scope)[app.key]}
                        options={roleOptions(roles)}
                        onChange={(r) => change(() => setAppMemberApp(workspace, m.user_id, app.key, r))} />
                    </Td>
                    <Td density="cozy" align="right">
                      <Button variant="link-danger" size="inline" className="text-xs"
                        onClick={() => removeFromApp(m)}>Remove from {app.name}</Button>
                    </Td>
                  </Tr>
                )
              })}
              {invites.map((i) => (
                <Tr rule="bottom-last" key={`invite-${i.id}`}>
                  <Td density="cozy">
                    {i.email}
                    <div className="text-xs text-muted-foreground">Invited · {inviteExpiryLabel(i)}</div>
                  </Td>
                  <Td density="cozy" className="capitalize">{appsOf(i.scope)[app.key]}</Td>
                  <Td density="cozy" align="right">
                    <Button variant="link-danger" size="inline" className="text-xs"
                      onClick={async () => (await confirmAction({ title: `Revoke the invite to ${i.email}?`, action: 'Revoke', destructive: true }))
                        && change(() => revokeInvite(workspace, i.id))}>Revoke</Button>
                  </Td>
                </Tr>
              ))}
              {members !== null && members.length === 0 && invites.length === 0 && (
                <Tr><Td density="cozy" tone="muted" colSpan={3}>No app members yet.</Td></Tr>
              )}
            </tbody>
          </table>
        </div>
        <InviteAppMemberForm workspace={workspace} apps={[{ key: app.key, name: app.name, roles }]} onInvited={load} />
        <p className="text-xs text-muted-foreground">
          Someone already in the workspace needs no invite: give them a role under <b>Who has which role in this app</b>.
          The invite link is on the Members page too, where it can be resent.
        </p>
      </div>
    </section>
  )
}

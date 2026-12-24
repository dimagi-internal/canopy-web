import { useCallback, useEffect, useRef, useState, type JSX } from 'react'
import { Button, Loading } from 'canopy-ui/ui'
import { PeopleTable, type PersonRow } from '@/components/people/PeopleTable'
import type { RoleOption } from '@/components/people/roles'
import type { RunnerAdmin } from '@/api/harness'
import { listMembers, type MemberOut } from '@/api/workspaces'

// One grantable role; the owner is shown, never granted.
const ADMIN_OPTIONS: RoleOption[] = [{ value: 'admin', label: 'Admin' }]
const OWNER_OPTIONS: RoleOption[] = [{ value: 'owner', label: 'Owner' }]

/** Reads and changes one thing's admins. Keep it stable (`useMemo`): a new one is a new read. */
export type AdminsApi = {
  list: () => Promise<RunnerAdmin[]>
  grant: (email: string) => Promise<unknown>
  revoke: (userId: number) => Promise<void>
}

export type AdminsWords = { owns: string; refused: string; nobody: string; note: string }

/**
 * Who may look after a machine or a fleet, and the form to say so. Anyone who already does
 * reads the list; only the owner (`canManage`) adds or removes, so the add row and Remove are
 * absent otherwise. A refused read says so, never "nobody".
 */
export function AdminsTable({ api, words, testId, workspace, canManage, ownerEmail }: {
  api: AdminsApi
  words: AdminsWords
  /** Prefix of every test id here: `<testId>s`, `<testId>-owner`, `<testId>s-pick`. */
  testId: string
  /** Who may be granted is this workspace's members. */
  workspace?: string | null
  canManage: boolean
  ownerEmail?: string | null
}): JSX.Element {
  const [admins, setAdmins] = useState<RunnerAdmin[] | null>(null)
  const [refused, setRefused] = useState(false)
  const alive = useRef(true)
  useEffect(() => () => { alive.current = false }, [])

  const load = useCallback(() => {
    api.list()
      .then((rows) => { if (alive.current) { setAdmins(rows); setRefused(false) } })
      .catch(() => { if (alive.current) { setAdmins([]); setRefused(true) } })
  }, [api])

  useEffect(load, [load])

  // Who may be granted: a person in this box's workspace (its own members and the
  // owners above it — the server's rule, `wsvc.is_member`), picked from a list
  // rather than typed, so a grant can't miss on a typo or name a stranger.
  const [members, setMembers] = useState<MemberOut[] | null>(null)
  useEffect(() => {
    if (!canManage || !workspace) return
    listMembers(workspace)
      .then((rows) => { if (alive.current) setMembers(rows) })
      .catch(() => { if (alive.current) setMembers([]) })
  }, [canManage, workspace])
  const [pick, setPick] = useState('')
  const [granting, setGranting] = useState(false)
  const [grantErr, setGrantErr] = useState<string | null>(null)

  // Both reject with the server's own words, which the shared table / add row
  // show inline: "no account with email …" and "not a member of the workspace
  // this runner belongs to" are the two real failures, and both are fixable by
  // the person reading them. Paraphrasing would lose that.
  const grant = (email: string) => {
    setGranting(true)
    setGrantErr(null)
    api.grant(email)
      .then(() => { if (alive.current) { setPick(''); load() } })
      .catch((e: unknown) => { if (alive.current) setGrantErr(e instanceof Error ? e.message : 'could not grant') })
      .finally(() => { if (alive.current) setGranting(false) })
  }
  const taken = new Set([ownerEmail?.toLowerCase(), ...(admins ?? []).map((a) => a.email.toLowerCase())])
  const candidates = (members ?? [])
    .filter((m) => !taken.has(m.email.toLowerCase()))
    .sort((a, b) => a.email.localeCompare(b.email))

  const revoke = async (admin: RunnerAdmin) => {
    await api.revoke(admin.user_id)
    if (alive.current) load()
  }

  // The owner heads the table as a fixed row: they are why the others exist,
  // and the only one who may change the list.
  const rows: PersonRow[] = [
    ...(ownerEmail
      ? [{
          key: 'owner',
          testId: `${testId}-owner`,
          name: ownerEmail,
          role: 'owner',
          roleLabel: 'Owner',
          options: OWNER_OPTIONS,
          editable: false,
          why: words.owns,
        } satisfies PersonRow]
      : []),
    ...(admins ?? []).map((a): PersonRow => ({
      key: a.user_id,
      testId: `${testId}-${a.user_id}`,
      name: a.email,
      role: 'admin',
      options: ADMIN_OPTIONS,
      editable: false,
      why: a.granted_by_email ? `granted by ${a.granted_by_email}` : null,
      onRemove: canManage ? () => revoke(a) : undefined,
    })),
  ]

  return (
    <div className="flex flex-col gap-2 rounded-lg border border-border bg-card p-3" data-testid={`${testId}s`}>
      <span className="text-[11px] uppercase tracking-wide text-muted-foreground">Administrators</span>

      {refused ? (
        <p className="text-[12px] text-muted-foreground" data-testid={`${testId}s-refused`}>
          {words.refused}
        </p>
      ) : admins === null ? (
        <Loading rows={1} className="w-40" data-testid={`${testId}s-loading`} />
      ) : (
        <>
          {rows.length > 0 && <PeopleTable rows={rows} actions={canManage} />}
          {admins.length === 0 && (
            <p className="text-[12px] text-muted-foreground" data-testid={`${testId}s-empty`}>
              {words.nobody}
            </p>
          )}
        </>
      )}

      {canManage && (
        <div className="flex flex-col gap-1">
          <div className="flex gap-2">
            <select
              value={pick}
              onChange={(e) => setPick(e.target.value)}
              disabled={granting || members === null}
              aria-label="Person to make an administrator"
              data-testid={`${testId}s-pick`}
              className="min-w-0 flex-1"
            >
              <option value="">
                {members === null ? 'Loading people…' : candidates.length ? 'Choose someone in this workspace…' : 'Everyone in this workspace already administers it'}
              </option>
              {candidates.map((m) => (
                <option key={m.user_id} value={m.email}>{m.email}</option>
              ))}
            </select>
            <Button
              onClick={() => pick && grant(pick)}
              disabled={!pick || granting}
              data-testid={`${testId}s-grant`}
              size="sm"
            >
              {granting ? 'Saving…' : 'Add'}
            </Button>
          </div>
          {grantErr && <p className="text-[12px] text-destructive" data-testid={`${testId}s-error`}>{grantErr}</p>}
        </div>
      )}

      <p className="text-[11px] text-foreground-subtle">
        {words.note}
      </p>
    </div>
  )
}

import { useEffect, useId, useState, type FormEvent, type JSX } from 'react'
import { Button } from 'canopy-ui/ui'

import { addTreeMember, listTeamCandidates, type MemberOut, type MemberRole, type TeamCandidateOut } from '@/api/workspaces'

const SELECT = 'h-9 rounded-md border border-border bg-background px-2 text-[13px] text-foreground'

/** Add a person or an agent to a team: someone already in the organisation, picked from the
 *  list the server gives. Nobody else can be in a team, so there is no address box. */
export function AddToTeam({ team, roles, onAdded }: {
  team: string
  roles: readonly MemberRole[]
  onAdded: (member: MemberOut) => void
}): JSX.Element {
  const uid = useId()
  const [candidates, setCandidates] = useState<TeamCandidateOut[] | null>(null)
  const [who, setWho] = useState('')
  const [role, setRole] = useState<MemberRole>('editor')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    let live = true
    listTeamCandidates(team)
      .then((rows) => { if (live) setCandidates(rows) })
      .catch((e: unknown) => { if (live) setError(e instanceof Error ? e.message : 'Failed to load who you could add') })
    return () => { live = false }
  }, [team])

  const add = async (e: FormEvent) => {
    e.preventDefault()
    if (!who || busy) return
    setBusy(true)
    setError(null)
    try {
      onAdded(await addTreeMember(team, Number(who), role))
      setCandidates((prev) => (prev ?? []).filter((c) => String(c.user_id) !== who))
      setWho('')
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not add them')
    } finally {
      setBusy(false)
    }
  }

  const group = (label: string, rows: TeamCandidateOut[]) => rows.length > 0 && (
    <optgroup label={label}>
      {rows.map((c) => (
        <option key={c.user_id} value={String(c.user_id)}>
          {c.display_name ? `${c.display_name} (${c.agent_slug || c.email})` : c.agent_slug || c.email}
        </option>
      ))}
    </optgroup>
  )

  return (
    <div className="mb-8 rounded-lg border border-border bg-card p-5" data-testid="add-to-team">
      <h2 className="mb-1 text-sm font-semibold text-foreground">Add someone to this team</h2>
      <p className="mb-3 text-[13px] text-muted-foreground">
        They will see everything in the team: its agents, conversations and email. Someone new joins the
        organisation first.
      </p>
      {candidates?.length === 0 ? (
        <p className="text-[13px] text-muted-foreground">Everyone you could add is already here.</p>
      ) : (
        <form onSubmit={(e) => void add(e)} className="flex flex-wrap items-end gap-2">
          <label htmlFor={`${uid}-who`} className="min-w-[14rem] flex-1 text-[11px] text-muted-foreground">
            Person or agent
            <select id={`${uid}-who`} required value={who} onChange={(e) => setWho(e.target.value)}
              disabled={candidates === null} className={`mt-1 block w-full ${SELECT}`}>
              <option value="">{candidates === null ? 'Loading…' : 'Choose…'}</option>
              {group('People', (candidates ?? []).filter((c) => !c.agent_slug))}
              {group('Agents', (candidates ?? []).filter((c) => c.agent_slug))}
            </select>
          </label>
          <label htmlFor={`${uid}-role`} className="text-[11px] text-muted-foreground">
            Role
            <select id={`${uid}-role`} value={role} onChange={(e) => setRole(e.target.value as MemberRole)}
              className={`mt-1 block capitalize ${SELECT}`}>
              {roles.map((r) => <option key={r} value={r}>{r}</option>)}
            </select>
          </label>
          <Button type="submit" size="sm" disabled={busy || !who}>{busy ? 'Adding…' : 'Add'}</Button>
        </form>
      )}
      {error && <p role="alert" className="mt-2 text-[13px] text-destructive">{error}</p>}
    </div>
  )
}

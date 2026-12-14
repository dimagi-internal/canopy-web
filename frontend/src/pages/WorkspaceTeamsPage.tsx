import { useEffect, useState, type FormEvent, type JSX } from 'react'
import { Link, useNavigate, useParams } from 'react-router-dom'
import { Button, Input } from 'canopy-ui/ui'

import { createTeam, listTeams, type TeamOut } from '@/api/workspaces'
import { PageHeader } from '@/components/PageHeader'
import { scopedPath } from '@/lib/scopedLinks'
import { roleAllows } from '@/lib/workspaceRoles'
import { useWorkspace } from '@/workspace/WorkspaceProvider'

const count = (n: number, word: string) => `${n} ${n === 1 ? word : word === 'person' ? 'people' : `${word}s`}`

/** The teams inside this workspace that you are in, and where an admin makes one.
 *  A team you are not in is neither listed nor counted (docs/architecture/teams.md). */
export function WorkspaceTeamsPage(): JSX.Element | null {
  const { workspace: slug } = useParams()
  const navigate = useNavigate()
  const { workspaces, refresh } = useWorkspace()
  const canMake = roleAllows(workspaces.find((w) => w.slug === slug)?.role, 'members.manage')
  const [teams, setTeams] = useState<TeamOut[] | null>(null)
  const [name, setName] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    if (!slug) return
    let live = true
    setTeams(null)
    setError(null)
    listTeams(slug)
      .then((rows) => { if (live) setTeams(rows) })
      .catch((e: unknown) => { if (live) setError(e instanceof Error ? e.message : 'Failed to load teams') })
    return () => { live = false }
  }, [slug])

  if (!slug) return null

  const make = async (e: FormEvent) => {
    e.preventDefault()
    if (!name.trim() || busy) return
    setBusy(true)
    setError(null)
    try {
      const team = await createTeam(slug, name.trim())
      await refresh()
      navigate(scopedPath(team.slug, '/settings/members'))
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not make the team')
      setBusy(false)
    }
  }

  return (
    <div className="max-w-3xl">
      <PageHeader title="Teams" count={teams?.length} />
      <p className="mb-4 text-[13px] text-muted-foreground">
        A team is a few people and agents with a space of their own. Nobody else can see into it, including this
        workspace&rsquo;s owners, so you see only the teams you are in.
      </p>
      {error && <p role="alert" className="mb-4 text-sm text-destructive">{error}</p>}
      {teams === null ? (
        !error && <div className="h-16 animate-pulse rounded-lg bg-muted" />
      ) : teams.length === 0 ? (
        <p className="text-[13px] text-muted-foreground">You are not in a team here.</p>
      ) : (
        <ul className="divide-y divide-border rounded-lg border border-border">
          {teams.map((t) => (
            <li key={t.slug} className="flex flex-wrap items-center gap-x-4 gap-y-1 px-4 py-3 text-[13px]">
              <Link to={scopedPath(t.slug, '/agents')} className="min-w-0 flex-1 font-medium text-foreground hover:text-primary">
                {t.name}
              </Link>
              <span className="text-muted-foreground">{count(t.people, 'person')}, {count(t.agents, 'agent')}</span>
              <Link to={scopedPath(t.slug, '/settings/members')} className="text-primary hover:underline">Who is in it</Link>
            </li>
          ))}
        </ul>
      )}
      {canMake && (
        <form onSubmit={(e) => void make(e)} className="mt-6 rounded-lg border border-border bg-card p-5">
          <label htmlFor="team-name" className="mb-1 block text-sm font-semibold text-foreground">Make a team</label>
          <p className="mb-3 text-[13px] text-muted-foreground">You start as its owner and only member, then add people and agents.</p>
          <div className="flex flex-wrap gap-2">
            <Input id="team-name" required maxLength={200} value={name} onChange={(e) => setName(e.target.value)}
              placeholder="Executive committee" className="min-w-[14rem] flex-1" />
            <Button type="submit" disabled={busy || !name.trim()}>{busy ? 'Making…' : 'Make team'}</Button>
          </div>
        </form>
      )}
    </div>
  )
}

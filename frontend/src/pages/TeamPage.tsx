import { useEffect, useState, type JSX } from 'react'
import { Loading } from 'canopy-ui/ui'
import { Link, useParams } from 'react-router-dom'

import { getTeam, type TeamPageOut } from '@/api/workspaces'
import { PageHeader } from '@/components/PageHeader'
import { scopedPath } from '@/lib/scopedLinks'
import { TeamPurpose } from './TeamPurpose'


/** One team, as its members see it: who is in it and the machines its agents run on. An account
 *  its agents use is a connection lent to them, on the connection's page (apps/connections). */
export function TeamPage(): JSX.Element | null {
  const { workspace: slug = '' } = useParams()
  const [team, setTeam] = useState<TeamPageOut | null>(null)
  const [error, setError] = useState<string | null>(null)

  useEffect(() => {
    if (!slug) return
    getTeam(slug).then(setTeam).catch((e: unknown) => setError(e instanceof Error ? e.message : 'Failed to load the team'))
  }, [slug])

  if (!slug) return null

  return (
    <div className="max-w-3xl space-y-6" data-testid="team-page">
      <PageHeader title={team?.name ?? 'Team'} />
      <p className="text-[13px] text-muted-foreground">
        A team is closed: nobody outside it can see into it, including the owners of the workspace it is in.
      </p>
      {error && <p role="alert" className="text-sm text-destructive">{error}</p>}
      {team === null ? (
        !error && <Loading rows={2} />
      ) : (
        <>
          <TeamPurpose team={team} onSaved={setTeam} />
          <section>
            <h2 className="mb-2 text-sm font-semibold text-foreground">People</h2>
            <ul className="divide-y divide-border rounded-lg border border-border text-[13px]">
              {(team.people ?? []).map((p) => (
                <li key={p.user_id} className="flex gap-4 px-4 py-2">
                  <span className="min-w-0 flex-1 text-foreground">{p.name || p.email}</span>
                  <span className="text-muted-foreground">{p.role}</span>
                </li>
              ))}
            </ul>
            {team.can_manage && (
              <Link to={scopedPath(slug, '/settings/members')} className="mt-1 inline-block text-[13px] text-primary hover:underline">
                Add or remove people and agents
              </Link>
            )}
          </section>
          <section>
            <h2 className="mb-2 text-sm font-semibold text-foreground">Agents</h2>
            {(team.agents ?? []).length === 0 ? (
              <p className="text-[13px] text-muted-foreground">No agents yet.</p>
            ) : (
              <ul className="divide-y divide-border rounded-lg border border-border text-[13px]">
                {(team.agents ?? []).map((a) => (
                  <li key={a.slug} className="flex flex-wrap gap-x-4 px-4 py-2">
                    <Link to={scopedPath(slug, `/agents/${a.slug}`)} className="min-w-0 flex-1 text-foreground hover:text-primary">{a.name}</Link>
                    <span className="text-muted-foreground">{a.email}</span>
                    {a.description && <span className="w-full text-muted-foreground">{a.description}</span>}
                  </li>
                ))}
              </ul>
            )}
          </section>
          <section>
            <h2 className="mb-2 text-sm font-semibold text-foreground">Machines its agents run on</h2>
            {(team.machines ?? []).length === 0 ? (
              <p className="text-[13px] text-muted-foreground">No machine runs this team’s agents yet.</p>
            ) : (
              <ul className="divide-y divide-border rounded-lg border border-border text-[13px]" data-testid="team-machines">
                {(team.machines ?? []).map((m) => (
                  <li key={m.name} className="flex flex-wrap gap-x-4 px-4 py-2">
                    <span className="min-w-0 flex-1 text-foreground">{m.name}</span>
                    <span className="text-muted-foreground">{m.online ? 'online' : 'offline'} · {m.owner_name}</span>
                    <span className="w-full text-muted-foreground">Runs {(m.agents ?? []).join(', ')}</span>
                  </li>
                ))}
              </ul>
            )}
          </section>
          <section id="accounts">
            <h2 className="mb-1 text-sm font-semibold text-foreground">Accounts its agents use</h2>
            <p className="text-[13px] text-muted-foreground" data-testid="team-accounts">
              An agent here uses a Google or Salesforce account when its owner lends it a connection:
              they connect it under Connectors in {team.workspace ? (
                <Link to={scopedPath(team.workspace, '/settings/connections')} className="text-primary hover:underline">the workspace</Link>
              ) : 'the workspace'}, or on the agent it belongs to, then pick these agents on its page.
              Each agent’s Connections tab shows what is lent to it.
            </p>
          </section>
        </>
      )}
    </div>
  )
}

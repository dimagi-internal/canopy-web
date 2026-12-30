import { useEffect, useState, type JSX } from 'react'
import { Link } from 'react-router-dom'
import { Button } from 'canopy-ui/ui'

import { getRepairAgent, setRepairAgent, type RepairAgentOut } from '@/api/workspaces'
import { AgentPicker } from '@/components/agents/AgentPicker'
import { scopedPath } from '../../lib/scopedLinks'

/** Which agent looks into this organisation's failed work, and, for whoever runs it, the choice. An
 *  organisation that named none gets none: this is where its admins find that out. */
export function RepairAgentSection({ slug }: { slug: string }): JSX.Element {
  const [data, setData] = useState<RepairAgentOut | null>(null)
  const [choice, setChoice] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  useEffect(() => {
    const show = (out: RepairAgentOut) => { setData(out); setChoice(out.agent?.slug ?? '') }
    getRepairAgent(slug).then(show)
      .catch((e: unknown) => setError(e instanceof Error ? e.message : 'Could not load who looks into failed work'))
  }, [slug])

  const save = async () => {
    setBusy(true)
    setError('')
    try {
      setData(await setRepairAgent(slug, choice))
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Could not change who looks into failed work')
    } finally {
      setBusy(false)
    }
  }

  const here = data?.organisation === slug
  return (
    <section aria-label="Failed work">
      <h2 className="mb-1 text-[13px] font-semibold text-foreground">Failed work</h2>
      {error && <p role="alert" className="text-[12px] text-destructive">{error}</p>}
      {data && <p className="text-[12px] text-muted-foreground">{words(data)}</p>}
      {data && !data.team && !here && (
        <p className="text-[12px] text-muted-foreground">
          This is chosen for the whole organisation, in{' '}
          <Link to={scopedPath(data.organisation, '/health')} className="text-primary hover:underline">{data.organisation}</Link>.
        </p>
      )}
      {data && here && data.can_set && (
        <form className="mt-2 flex flex-wrap items-center gap-2" onSubmit={(e) => { e.preventDefault(); void save() }}>
          <AgentPicker agents={data.candidates} value={choice} onChange={setChoice} disabled={busy}
                       label="Agent that looks into failed work" placeholder="No agent"
                       empty={`No agent can be chosen yet: it must belong to ${slug} and have its own canopy login.`} />
          {(data.candidates.length > 0 || choice !== '') && (
            <Button size="sm" variant="outline" type="submit" disabled={busy || choice === (data.agent?.slug ?? '')}>Save</Button>
          )}
        </form>
      )}
    </section>
  )
}

function words({ team, agent, organisation }: RepairAgentOut): string {
  if (team) return "When an agent's work fails here, this team's owners and admins are told. No agent outside the team sees it."
  if (!agent) {
    return `No agent looks into failed work in ${organisation}. When an agent's work fails, canopy starts nothing to find `
      + 'out why. Choose an agent to have it read what failed, and either fix it or ask a person. It also gets the other '
      + 'alerts here that an agent can work on.'
  }
  return `When an agent's work fails in ${organisation}, ${agent.name} looks into it: it reads what failed, and either `
    + 'fixes it or asks a person. It also gets the other alerts here that an agent can work on.'
}

import type { JSX } from 'react'
import { useOutletContext, useParams } from 'react-router-dom'

import { PageHeader } from '@/components/PageHeader'
import type { AgentOutletContext } from '@/pages/AgentWorkspacePage'
import { LearnedOn } from '@/pages/learning/LearnedOn'

/** What Canopy Brain found about this agent, or has to change in it, of what the viewer may read. */
export function AgentLearningSection(): JSX.Element {
  const { workspace = '' } = useParams()
  const { agent } = useOutletContext<AgentOutletContext>()
  return (
    <div className="max-w-5xl px-6 py-8">
      <PageHeader title="Learning" subtitle="What Canopy Brain found about this agent, or has to change in it." />
      <LearnedOn workspace={agent.workspace ?? workspace} thing={`agent:${agent.slug}`} it="this agent" />
    </div>
  )
}

import type { JSX } from 'react'

import { Section } from '@/components/objectPage/settingsLayout'
import { ProposalCard } from '@/components/projects/ProposalCard'

import { useProject } from './projectContext'

/** What waits on a yes or no: the project itself, or tasks a check-in suggested. */
export function Decisions(): JSX.Element {
  const { detail, reload } = useProject()
  const proposed = detail.proposed_tasks ?? []
  return (
    <>
      {detail.proposal && (
        <Section id="project-proposal" title="Proposal" description="This project was proposed. Start it or decline it here.">
          <ProposalCard proposal={detail.proposal} onChanged={reload} />
        </Section>
      )}
      {proposed.length > 0 && (
        <Section id="project-proposed" title="Proposed tasks" description="Tasks a check-in suggested. Start or decline each one.">
          <div className="grid gap-4 xl:grid-cols-2">
            {proposed.map((t) => (
              <ProposalCard key={`${t.agent}-${t.ref}`} task={t} onChanged={reload} />
            ))}
          </div>
        </Section>
      )}
    </>
  )
}

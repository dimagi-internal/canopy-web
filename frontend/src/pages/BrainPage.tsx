import type { JSX } from 'react'
import { Link, useParams, useSearchParams } from 'react-router-dom'

import { BackLink } from '@/components/BackLink'
import { SetupTab } from './brain/SetupTab'
import { BrainAudits } from './BrainAudits'
import { Findings } from './BrainFindings'
import { BrainLevels } from './BrainLevels'
import { HealthViews } from './health/HealthViews'

// THE BRAIN of one workspace (/w/:workspace/brain): canopy learning in it and the workspaces below it, as the
// viewer's role there allows. Its owners and admins see the subtree's counts, links, runs and findings; a member sees
// their own. It renders; it never decides: every count and every refusal is the server's (`apps/brain/state.py`), and
// every read is pinned to this workspace. Its owners and admins (or an ancestor's, or a canopy admin) turn "Learning
// reads" on or off here, enable and configure the learners whose operator lives here, and start a learner's run
// ("Run now"), reading only this subtree. It opens on the findings (what to decide next, best first, and
// everything else learning found, `BrainFindings.tsx`, under a line for the random audits, `BrainAudits.tsx`). Behind it: "By level"
// (`?tab=levels`: whether anything learns at each level and how well, for its owners and admins, `BrainLevels.tsx`)
// and "Setup and audit" (`?tab=setup`: everything that makes learning run and what it read, `brain/SetupTab.tsx`).

const LINK = 'inline-flex min-h-6 items-center text-foreground-secondary underline-offset-2 hover:text-foreground hover:underline aria-[current]:font-medium aria-[current]:text-foreground'
const MORE = [{ tab: 'levels', label: 'By level' }, { tab: 'setup', label: 'Setup and audit' }]

export function BrainPage(): JSX.Element {
  const { workspace = '' } = useParams()
  const [search] = useSearchParams()
  const tab = MORE.find((m) => m.tab === search.get('tab'))?.tab
  return (
    <div className="space-y-4">
      <HealthViews title="Learning" more={
        <nav aria-label="More about learning" className="flex flex-wrap gap-x-4">
          {MORE.map((m) => (
            <Link key={m.tab} className={LINK} aria-current={tab === m.tab ? 'page' : undefined} to={`?tab=${m.tab}`}>{m.label}</Link>
          ))}
          <Link className={LINK} to="/settings/learning">Your settings</Link>
        </nav>
      } />
      {tab && <BackLink to="?">Findings</BackLink>}
      {tab === 'setup' ? <SetupTab key={workspace} ws={workspace} />
        : tab === 'levels' ? <BrainLevels key={workspace} ws={workspace} />
          : <div key={workspace} className="space-y-8"><BrainAudits ws={workspace} /><Findings ws={workspace} /></div>}
    </div>
  )
}

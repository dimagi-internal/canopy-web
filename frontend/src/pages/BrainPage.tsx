import type { JSX } from 'react'
import { Link, useParams, useSearchParams } from 'react-router-dom'
import { Tabs, TabsList, TabsTrigger } from 'canopy-ui/ui'

import { SetupTab } from './brain/SetupTab'
import { Findings } from './BrainFindings'
import { BrainLevels } from './BrainLevels'
import { BrainReview } from './BrainReview'
import { HealthViews } from './health/HealthViews'

// THE BRAIN of one workspace (/w/:workspace/brain): canopy learning in it and the workspaces below it, as the
// viewer's role there allows. Its owners and admins see the subtree's counts, links, runs and findings; a member sees
// their own. It renders; it never decides: every count and every refusal is the server's (`apps/brain/state.py`), and
// every read is pinned to this workspace. Its owners and admins (or an ancestor's, or a canopy admin) turn "Learning
// reads" on or off here, enable and configure the learners whose operator lives here, and start a learner's run
// ("Run now"), reading only this subtree. Four tabs: "This week" (the default; the few findings to decide now, ranked,
// and how the shadow auto-decider is doing, `BrainReview.tsx`), Findings (`?tab=findings`: everything learning found,
// `BrainFindings.tsx`), "By level" (`?tab=levels`: whether anything learns at each level and how well, for its owners
// and admins, `BrainLevels.tsx`) and "Setup and audit" (`?tab=setup`: everything that makes learning run and what it
// read, `brain/SetupTab.tsx`).

export function BrainPage(): JSX.Element {
  const { workspace = '' } = useParams()
  const [search, setSearch] = useSearchParams()
  const asked = search.get('tab')
  const tab = asked === 'setup' || asked === 'findings' || asked === 'levels' ? asked : 'review'
  return (
    <div className="space-y-4">
      <HealthViews title="Learning" />
      <nav aria-label="Related" className="flex flex-wrap gap-3 text-[13px]">
        <Link className="underline" to="/settings/learning">Your learning settings</Link>
      </nav>
      <Tabs value={tab} onValueChange={(next) => setSearch(next === 'review' ? {} : { tab: next })}>
        <TabsList>
          <TabsTrigger value="review">This week</TabsTrigger>
          <TabsTrigger value="findings">Findings</TabsTrigger>
          <TabsTrigger value="levels">By level</TabsTrigger>
          <TabsTrigger value="setup">Setup and audit</TabsTrigger>
        </TabsList>
      </Tabs>
      {tab === 'setup' ? <SetupTab key={workspace} ws={workspace} />
        : tab === 'findings' ? <Findings key={workspace} ws={workspace} />
          : tab === 'levels' ? <BrainLevels key={workspace} ws={workspace} />
          : <BrainReview key={workspace} ws={workspace} />}
    </div>
  )
}

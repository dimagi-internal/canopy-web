// A project's first tab: what needs a decision, how it is going, its milestones and what is
// next, with its facts beside them. A section with nothing in it is not drawn; it is in Add.
import type { JSX } from 'react'
import { Link } from 'react-router-dom'

import { ObjectColumns } from '@/components/objectPage/Facts'
import { Section } from '@/components/objectPage/settingsLayout'
import { StatusChip } from '@/components/StatusChip'
import { ScopeChart, scopePoints } from '@/components/work/ScopeChart'
import { relativeAge } from '@/lib/relativeAge'
import { scopedPath } from '@/lib/scopedLinks'

import { Decisions } from './Decisions'
import { LearnedSection, ReadsNothing } from './ProjectLearning'
import { NextTasks } from './NextTasks'
import { ProjectFacts, ProjectWhere } from './ProjectFacts'
import { MilestonesSection } from './ProjectMilestones'
import { UpdatesSection } from './ProjectUpdates'
import { useProject } from './projectContext'
import { SpecialtyOverview } from './SpecialtyOverview'

const RUNS = 5

export function ProjectOverviewTab({ onPostUpdate, onAddMilestone }: {
  onPostUpdate: () => void
  onAddMilestone: () => void
}): JSX.Element {
  const { detail, workspace, handle, reload } = useProject()
  if (detail.kind === 'specialty') return <SpecialtyOverview />

  const milestones = detail.milestones ?? []
  const scope = scopePoints(detail.progress?.scope_history)
  return (
    <ObjectColumns side={<><ProjectFacts /><ProjectWhere /></>}>
      <Decisions />
      <ReadsNothing />
      {(detail.latest_update || (detail.draft_updates ?? []).length > 0) && (
        <UpdatesSection detail={detail} workspace={workspace} handle={handle} onChanged={reload} onPost={onPostUpdate} />
      )}
      {milestones.length > 0 && (
        <MilestonesSection
          milestones={milestones}
          editable={detail.may_edit}
          workspace={workspace}
          handle={handle}
          onChanged={reload}
          onAdd={onAddMilestone}
        />
      )}
      <NextTasks />
      <LearnedSection />
      {/* Scope against done says something once there is a date or a milestone to compare it with. */}
      {(milestones.length > 0 || detail.target_date) && scope.length > 1 && (
        <Section id="project-scope" title="Scope and done" description="Tasks done against tasks planned, week by week. Repeating tasks are not counted.">
          <ScopeChart points={scope} />
        </Section>
      )}
      <RecentRuns />
    </ObjectColumns>
  )
}

function RecentRuns(): JSX.Element | null {
  const { detail, workspace, lead } = useProject()
  const runs = (detail.recent_turns ?? []).slice(0, RUNS)
  if (runs.length === 0) return null
  return (
    <Section id="project-activity" title="Recent runs" description="Agent work on this project's tasks, newest first.">
      <ul className="divide-y divide-border rounded-lg border border-border bg-card">
        {runs.map((run) => (
          <li key={run.id}>
            <Link
              to={lead ? scopedPath(workspace, `/agents/${lead}/turns#${run.id}`) : scopedPath(workspace, '/activity')}
              data-testid={`turn-${run.id}`}
              className="flex min-h-11 items-center gap-2 px-3 py-1.5 text-[13px] hover:bg-muted/50 sm:min-h-0"
            >
              <span className="w-24 shrink-0"><StatusChip kind="run" status={run.status} /></span>
              <span className="min-w-0 flex-1 truncate text-foreground">{run.prompt_preview || '(no prompt)'}</span>
              <span className="shrink-0 text-[12px] text-muted-foreground">
                {relativeAge(run.created_at, new Date(), { seconds: false })}
              </span>
            </Link>
          </li>
        ))}
      </ul>
    </Section>
  )
}

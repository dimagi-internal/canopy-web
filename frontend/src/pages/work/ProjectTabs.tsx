// The tabs of a project's page after its overview, but for Settings: its tasks, views, ideas,
// meetings, and files and tools. Each is the whole of one thing, at its own address.
import { useMemo, useState, type JSX } from 'react'
import { useLocation, useSearchParams } from 'react-router-dom'
import { X } from 'lucide-react'
import { IconButton } from 'canopy-ui/ui'

import { EmptyState } from '@/components/EmptyState'
import { Section } from '@/components/objectPage/settingsLayout'
import { TasksView } from '@/components/work/TasksView'
import { ProjectViewsSection } from '@/dynamicViews/ProjectViewsSection'
import { scopedPath } from '@/lib/scopedLinks'
import { CheckinTimeline } from '@/pages/agents/CheckinParts'
import { CheckinsPanel } from '@/pages/agents/ProjectCheckins'
import { ProjectOverview } from '@/pages/agents/ProjectOverview'
import { ProjectKbLink, ProjectMcpInstall } from '@/pages/projects/WorkspaceProjects'

import { ProjectFiles } from './ProjectFiles'
import { ProjectMeetings } from './ProjectMeetings'
import { ProjectServices } from './ProjectServices'
import { useProject } from './projectContext'

/** What the page's Add menu asked this tab to open with. */
function useAsked(): string | null {
  const { state } = useLocation()
  return (state as { add?: string } | null)?.add ?? null
}

/** The workspace's Tasks list pinned to the project (and to a milestone a link names), its work
 *  first and its repeating templates in their own group. */
export function ProjectTasksTab(): JSX.Element {
  const { detail, workspace, handle, reload } = useProject()
  const [params, setParams] = useSearchParams()
  const milestone = params.get('milestone') ?? ''
  const fixed = useMemo(
    () => ({ project: `${workspace}/${handle}`, recurring: 'false' as const, ...(milestone ? { milestone } : {}) }),
    [workspace, handle, milestone],
  )
  return (
    <div id="project-tasks">
      {milestone && (
        <p className="mb-3 inline-flex items-center gap-1 rounded-md border border-primary/30 bg-primary/10 py-0.5 pl-2 pr-1 text-[13px] text-primary" data-testid="milestone-filter">
          Milestone: {milestone}
          <IconButton
            label="Show every milestone"
            onClick={() => setParams((p) => {
              const next = new URLSearchParams(p)
              next.delete('milestone')
              return next
            }, { replace: true })}
          >
            <X aria-hidden="true" className="size-3.5" />
          </IconButton>
        </p>
      )}
      <TasksView workspace={workspace} fixed={fixed} nest repeating canCreate={detail.may_edit} onChanged={reload} />
    </div>
  )
}

export function ProjectViewsTab(): JSX.Element {
  const { detail, workspace, handle } = useProject()
  return <ProjectViewsSection workspace={workspace} handle={handle} projectName={detail.name} />
}

export function ProjectIdeasTab(): JSX.Element {
  const { detail, workspace, lead, agentRef } = useProject()
  if (!lead || !agentRef) return <EmptyState title="Ideas need a lead agent.">Choose one on the project's overview.</EmptyState>
  return (
    <ProjectOverview
      agent={lead}
      projectRef={agentRef}
      pageHref={(personId) => scopedPath(workspace, `/agents/${lead}/projects/${encodeURIComponent(agentRef)}/people/${personId}`)}
      showRefs={detail.may_edit}
    />
  )
}

export function ProjectMeetingsTab(): JSX.Element {
  const { detail, workspace, handle, lead, agentRef, save } = useProject()
  const asked = useAsked()
  // A run started or a check-in deleted: the timeline re-reads.
  const [version, setVersion] = useState(0)
  const project = { agent: lead, ref: agentRef, workspace: detail.workspace || workspace }
  return (
    <>
      <ProjectMeetings
        key={`meetings-${asked === 'meeting'}`}
        detail={detail}
        workspace={workspace}
        handle={handle}
        startAdding={asked === 'meeting'}
        onSave={(meeting_instructions) => save({ meeting_instructions })}
      />
      {lead && agentRef && (
        <>
          <Section id="project-checkins" title="Check-ins" description="Regular meetings an agent runs for this project.">
            <CheckinsPanel
              key={`checkins-${asked === 'checkin'}`}
              project={project}
              projectAgent={lead}
              canAdd={detail.may_edit}
              startAdding={asked === 'checkin'}
              onRan={() => setVersion((v) => v + 1)}
            />
          </Section>
          <Section id="project-timeline" title="Past check-ins" description="Each one that ran, newest first.">
            <CheckinTimeline project={project} version={version} />
          </Section>
        </>
      )}
    </>
  )
}

export function ProjectToolsTab(): JSX.Element {
  const { detail, workspace, handle, reload } = useProject()
  return (
    <>
      <ProjectFiles />
      <ProjectServices detail={detail} workspace={workspace} handle={handle} onChanged={reload} />
      {(detail.mcp_kind || detail.mcp_path) && (
        <Section id="project-kb" title="Knowledge and its server">
          <ProjectKbLink project={detail} />
          <ProjectMcpInstall project={detail} />
        </Section>
      )}
    </>
  )
}

// /w/:workspace/projects/:handle — a project's ONE page, for teammates and editors alike, in
// tabs at their own addresses:
//
//   Overview         — what needs a decision, how it is going, what is next, and its facts
//   Tasks            — the workspace's Tasks list, pinned to it
//   Learning         — what Canopy Brain found about it, to take on or let go, and what it reads
//   Views, Ideas, Meetings, Files and tools — each only while it holds something (or is open)
//   Settings         — its words, people, sharing, publishing, and what kind it is
//
// A specialty (`kind="specialty"`) is the same page with its own overview: its skills and who
// uses them. This file is the frame: it reads the project once, and each tab takes it from the
// outlet (`useProject`). Controls a viewer may not use (`may_edit`) are not drawn.
import { useCallback, useEffect, useMemo, useRef, useState, type JSX } from 'react'
import { Link, Navigate, Outlet, useLocation, useMatch, useParams } from 'react-router-dom'
import { ArrowRight, MessageSquarePlus } from 'lucide-react'
import { Button, Clamp, buttonVariants, Loading } from 'canopy-ui/ui'

import { errorText } from '@/api/problem'
import { getProjectByAddress, updateProject, type ProjectPatch } from '@/api/work'
import { BackLink } from '@/components/BackLink'
import { ObjectPage } from '@/components/objectPage/ObjectPage'
import type { ObjectTab } from '@/components/objectPage/ObjectTabs'
import { useEngagementView } from '@/components/projects/useEngagementView'
import { PersonalBadge, ProjectStatusBadge, SpecialtyBadge } from '@/components/work/projectBits'
import { useLoad } from '@/hooks/useLoad'
import { useScrollToHash } from '@/hooks/useScrollToHash'
import { scopedPath } from '@/lib/scopedLinks'
import { useInlineLauncher } from '@/widget/assistant'
import { CanopyAIButton } from '@/widget/CanopyAIButton'
import { TASK_RESOURCE, useResource } from '@/widget/useResource'

import { MilestoneDialog } from './ProjectMilestones'
import { ProjectAdd } from './ProjectAdd'
import { ProjectOverviewTab } from './ProjectOverviewTab'
import { PostUpdateDialog } from './ProjectUpdates'
import { SuggestChange } from './SuggestChange'
import { primaryLink, projectPath, tabForLink, useProject, type ProjectContext, type ProjectTab } from './projectContext'
import { useProjectContents } from './useProjectContents'
import { useProjectFiles } from './useProjectFiles'
import { useProjectLearning } from './useProjectLearning'

/** How long a burst of task changes waits before the page's counts re-read. */
const REFRESH_DEBOUNCE_MS = 600

type OpenDialog = 'update' | 'milestone' | 'suggest' | null

interface PageDialogs {
  openDialog: (which: OpenDialog) => void
}

export function ProjectPage(): JSX.Element {
  const { workspace = '', handle = '' } = useParams()
  const { search, hash } = useLocation()
  const tab = (useMatch('/w/:workspace/projects/:handle/:tab')?.params.tab ?? null) as ProjectTab | null
  const [dialog, setDialog] = useState<OpenDialog>(null)
  useInlineLauncher()

  const { data: detail, error, reload: reloadDetail } = useLoad(() => getProjectByAddress(workspace, handle), [workspace, handle])
  const lead = detail?.agent_slug || detail?.steward_slug || ''
  const agentRef = detail?.ext_id || detail?.handle || ''
  const { contents, reload: reloadContents } = useProjectContents(detail, { workspace, handle, lead, agentRef })
  const files = useProjectFiles(workspace, handle)
  const learning = useProjectLearning(detail, workspace, handle)
  const reload = useCallback(() => {
    reloadDetail()
    reloadContents()
  }, [reloadDetail, reloadContents])
  // What a tab added or removed shows in the tab row once the viewer moves on.
  const lastTab = useRef(tab)
  useEffect(() => {
    if (lastTab.current !== tab) reloadContents()
    lastTab.current = tab
  }, [tab, reloadContents])

  // A task on this project moved: its progress, milestones and runs move too.
  const timer = useRef<ReturnType<typeof setTimeout> | null>(null)
  useResource(TASK_RESOURCE, () => {
    if (timer.current) clearTimeout(timer.current)
    timer.current = setTimeout(reloadDetail, REFRESH_DEBOUNCE_MS)
  })
  useEffect(() => () => {
    if (timer.current) clearTimeout(timer.current)
  }, [])
  useEngagementView(detail ? { project: detail.id, workspace: detail.workspace } : null)
  useScrollToHash(Boolean(detail))

  const save = useCallback(
    async (body: ProjectPatch) => {
      try {
        await updateProject(workspace, handle, body)
        return null
      } catch (err) {
        return errorText(err, 'Could not save')
      } finally {
        reload()
      }
    },
    [workspace, handle, reload],
  )

  const context = useMemo<(ProjectContext & PageDialogs) | null>(
    () => (detail ? { detail, workspace, handle, lead, agentRef, contents, files, learning, reload, save, openDialog: setDialog } : null),
    [detail, workspace, handle, lead, agentRef, contents, files, learning, reload, save],
  )

  const projects = scopedPath(workspace, '/projects')
  // A link to a section or a filtered task list of the page's bare address: its tab.
  const moved = tab === null ? tabForLink(search, hash) : null
  if (moved) return <Navigate to={`${projectPath(workspace, handle, moved)}${search}${hash}`} replace />

  if (!detail || !context) {
    return (
      <div className="max-w-6xl">
        <BackLink to={projects}>Projects</BackLink>
        {error ? (
          <p role="alert" className="mt-4 text-[13px] text-destructive">
            {(error as { status?: number }).status === 404 ? `No project ${workspace}/${handle}.` : errorText(error, 'Could not load the project')}
          </p>
        ) : (
          <Loading rows={5} />
        )}
      </div>
    )
  }

  const specialty = detail.kind === 'specialty'
  const primary = primaryLink(detail)
  const about = specialty ? detail.use_when : detail.outcome
  const subtitle = about && (
    <Clamp lines={3} className="max-w-3xl leading-relaxed">
      <span data-testid={specialty ? 'specialty-when' : 'project-outcome'}>{specialty ? `Use when ${about}` : about}</span>
    </Clamp>
  )
  return (
    // pb-28: room under the last section for the site-wide floating "Canopy AI" button
    // (on a phone the page carries its own button instead: `useInlineLauncher`).
    <div className="max-w-6xl pb-28" data-testid="project-page">
      <ObjectPage
        wide
        back={{ to: projects, label: 'Projects' }}
        title={detail.name}
        status={
          <>
            <SpecialtyBadge project={detail} />
            <PersonalBadge project={detail} />
            {detail.status !== 'active' && <ProjectStatusBadge status={detail.status} />}
          </>
        }
        subtitle={subtitle}
        actions={
          <div className="flex flex-wrap items-center gap-2" data-testid="project-actions">
            {specialty ? (
              lead && (
                <Button size="sm" variant="outline" onClick={() => setDialog('suggest')}>
                  <MessageSquarePlus aria-hidden="true" />
                  Suggest a change
                </Button>
              )
            ) : (
              <ProjectAdd project={context} onUpdate={() => setDialog('update')} onMilestone={() => setDialog('milestone')} />
            )}
            {primary && (
              <Link to={primary.url} data-testid="project-primary" className={buttonVariants({ size: 'sm' })}>
                Open {primary.label}
                <ArrowRight aria-hidden="true" />
              </Link>
            )}
            <span className="sm:hidden">
              <CanopyAIButton />
            </span>
          </div>
        }
        tabsLabel={specialty ? 'Specialty' : 'Project'}
        tabs={projectTabs(context, tab)}
      >
        <Outlet context={context} />
      </ObjectPage>
      <PostUpdateDialog
        open={dialog === 'update'}
        onOpenChange={(on) => setDialog(on ? 'update' : null)}
        workspace={workspace}
        handle={handle}
        onPosted={reload}
      />
      <MilestoneDialog
        open={dialog === 'milestone'}
        onOpenChange={(on) => setDialog(on ? 'milestone' : null)}
        workspace={workspace}
        handle={handle}
        onAdded={reload}
      />
      {specialty && lead && (
        <SuggestChange
          open={dialog === 'suggest'}
          onOpenChange={(on) => setDialog(on ? 'suggest' : null)}
          project={{ name: detail.name, address: detail.address }}
          agent={{ slug: lead, workspace: detail.workspace || workspace }}
        />
      )}
    </div>
  )
}

/** The index tab, given the page's own dialogs. */
export function ProjectOverviewRoute(): JSX.Element {
  const { openDialog } = useProject() as ProjectContext & PageDialogs
  return <ProjectOverviewTab onPostUpdate={() => openDialog('update')} onAddMilestone={() => openDialog('milestone')} />
}

/** The tabs this project gets: one for each thing it holds, and the one that is open. */
export function projectTabs(
  { detail, workspace, handle, contents, files, learning }: Pick<ProjectContext, 'detail' | 'workspace' | 'handle' | 'contents' | 'files' | 'learning'>,
  open: ProjectTab | null,
): ObjectTab[] {
  const to = (tab?: ProjectTab) => projectPath(workspace, handle, tab)
  const tabs: ObjectTab[] = [
    { to: to(), label: 'Overview', end: true },
    { to: to('tasks'), label: 'Tasks', count: detail.open_task_count },
  ]
  const some = (tab: ProjectTab, label: string, holds: boolean, count?: number) => {
    if (holds || open === tab) tabs.push({ to: to(tab), label, count: count || undefined })
  }
  some('learning', 'Learning', learning.offered, learning.open.length)
  some('views', 'Views', contents.views > 0, contents.views)
  some('ideas', 'Ideas', contents.ideas > 0 || contents.standing > 0, contents.ideas)
  some('meetings', 'Meetings', contents.meetings + contents.checkins > 0 || Boolean(detail.meeting_instructions), contents.meetings)
  some(
    'tools',
    'Files and tools',
    (detail.services ?? []).length > 0 || (detail.vaults ?? []).length > 0 || Boolean(detail.mcp_kind || detail.mcp_path) ||
      Boolean(files.data?.live || files.data?.draft),
  )
  if (detail.may_edit) tabs.push({ to: to('settings'), label: 'Settings' })
  else some('settings', 'People', contents.members > 0, contents.members)
  return tabs
}

// What every tab of a project's page is given by the page that frames it (`ProjectPage`).
import { useOutletContext } from 'react-router-dom'

import type { ProjectDetail, ProjectPatch } from '@/api/work'
import { scopedPath } from '@/lib/scopedLinks'

import type { ProjectContents } from './useProjectContents'
import type { ProjectFilesState } from './useProjectFiles'
import type { ProjectLearningState } from './useProjectLearning'

export interface ProjectContext {
  detail: ProjectDetail
  workspace: string
  handle: string
  /** Its lead agent's slug, or "". */
  lead: string
  /** What its lead agent's routes (ideas, check-ins) call it: the agent's own alias for it. */
  agentRef: string
  contents: ProjectContents
  files: ProjectFilesState
  learning: ProjectLearningState
  /** Read the project again. */
  reload: () => void
  /** Change fields of the project; resolves to what went wrong, or null. */
  save: (body: ProjectPatch) => Promise<string | null>
}

export const useProject = (): ProjectContext => useOutletContext<ProjectContext>()

export type ProjectTab = 'tasks' | 'views' | 'ideas' | 'learning' | 'meetings' | 'tools' | 'settings'

/** The address of a project's page, or of one of its tabs. */
export function projectPath(workspace: string, handle: string, tab?: ProjectTab): string {
  return scopedPath(workspace, `/projects/${encodeURIComponent(handle)}${tab ? `/${tab}` : ''}`)
}

export type ProjectLink = NonNullable<ProjectDetail['links']>[number]

/** The project's main screen: its one `primary` link, a page of its own workspace. */
export function primaryLink(detail: Pick<ProjectDetail, 'links'>): ProjectLink | null {
  return (detail.links ?? []).find((l) => l.kind === 'primary') ?? null
}

/** The agents working on it, its lead first. */
export function projectAgents(detail: Pick<ProjectDetail, 'member_agents'>, lead: string): string[] {
  return [...new Set([lead, ...(detail.member_agents ?? [])])].filter(Boolean)
}

/** "Hal", "Hal and Ada", "Hal, Ada and Eva". */
export function sayList(names: readonly string[]): string {
  if (names.length < 2) return names.join('')
  return `${names.slice(0, -1).join(', ')} and ${names[names.length - 1]}`
}

/** The tab each section of the page lives on, by the anchor links to it carry. */
const ANCHOR_TAB: Record<string, ProjectTab> = {
  'project-tasks': 'tasks',
  'project-views': 'views',
  'team-standing': 'ideas',
  'team-ideas': 'ideas',
  'team-people': 'ideas',
  'project-meetings': 'meetings',
  'project-checkins': 'meetings',
  'project-timeline': 'meetings',
  'project-services': 'tools',
  'project-files': 'tools',
  'project-members': 'settings',
  'project-shares': 'settings',
}

/** A task list's own parameters: on the page's bare address they mean its Tasks tab. */
const TASK_PARAMS = [
  'tab', 'category', 'assignee', 'label', 'priority', 'kind', 'due', 'q', 'group', 'sort', 'layout', 'month', 'saved',
  'batch', 'milestone', 'new',
]

/** Where a link to the page's bare address belongs: a section's anchor or a task filter names a tab. */
export function tabForLink(search: string, hash: string): ProjectTab | null {
  const params = new URLSearchParams(search)
  if (TASK_PARAMS.some((k) => params.has(k))) return 'tasks'
  return ANCHOR_TAB[hash.replace(/^#/, '')] ?? null
}

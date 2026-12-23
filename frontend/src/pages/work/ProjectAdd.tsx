// What an editor can add to a project, in one menu: each item opens the dialog that adds it,
// or the tab where it is added (the only way to a tab that holds nothing yet).
import type { JSX } from 'react'
import { useNavigate } from 'react-router-dom'
import { ChevronDown } from 'lucide-react'
import { Button, DropdownMenu, DropdownMenuContent, DropdownMenuItem, DropdownMenuSeparator, DropdownMenuTrigger } from 'canopy-ui/ui'

import { CreatePlus } from '@/components/CreateButton'
import { scopedPath } from '@/lib/scopedLinks'

import { projectPath, type ProjectContext } from './projectContext'

export function ProjectAdd({ project, onUpdate, onMilestone }: {
  project: ProjectContext
  onUpdate: () => void
  onMilestone: () => void
}): JSX.Element | null {
  const { detail, workspace, handle, lead, agentRef } = project
  const navigate = useNavigate()
  const hasLead = Boolean(lead && agentRef)
  const at = (tab: Parameters<typeof projectPath>[2], rest = '', add?: string) => () =>
    navigate(`${projectPath(workspace, handle, tab)}${rest}`, add ? { state: { add } } : undefined)

  if (!detail.may_edit) {
    // The one thing a reader may add: a menu of one would be a click for nothing.
    return hasLead ? (
      <Button size="sm" variant="outline" data-testid="project-add-idea" onClick={at('ideas')}>
        <CreatePlus />
        Add an idea
      </Button>
    ) : null
  }

  const item = (label: string, onClick: () => void) => (
    <DropdownMenuItem key={label} onClick={onClick}>
      {label}
    </DropdownMenuItem>
  )
  return (
    <DropdownMenu>
      <DropdownMenuTrigger
        render={
          <Button size="sm" variant="outline" data-testid="project-add">
            <CreatePlus />
            Add
            <ChevronDown aria-hidden="true" className="text-muted-foreground" />
          </Button>
        }
      />
      <DropdownMenuContent align="end" className="min-w-48" aria-label="Add to this project">
        {item('Task', at('tasks', '?new=1'))}
        {item('Update', onUpdate)}
        {item('Milestone', onMilestone)}
        {hasLead && item('Idea', at('ideas'))}
        <DropdownMenuSeparator />
        {item('Meeting', at('meetings', '', 'meeting'))}
        {hasLead && item('Check-in', at('meetings', '#project-checkins', 'checkin'))}
        {item('View', () => navigate(scopedPath(workspace, `/views?project=${encodeURIComponent(handle)}&new=1`)))}
        {item('File or tool', at('tools'))}
        {detail.visibility !== 'personal' && (
          <>
            <DropdownMenuSeparator />
            {item('Person', at('settings', '#project-members'))}
            {item('Workspace or team', at('settings', '#project-shares'))}
          </>
        )}
      </DropdownMenuContent>
    </DropdownMenu>
  )
}

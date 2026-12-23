// The few tasks to do next on a project's overview: the top of its Tasks tab, in the tab's own
// order and row, with the way to the rest.
import { useState, type JSX } from 'react'
import { Link } from 'react-router-dom'
import { buttonVariants } from 'canopy-ui/ui'

import { listTasks } from '@/api/work'
import { errorText } from '@/api/problem'
import { Section } from '@/components/objectPage/settingsLayout'
import { TaskPeek } from '@/components/work/TaskPeek'
import { TaskTable } from '@/components/work/TaskTable'
import { useDirectory } from '@/components/work/useDirectory'
import { usePeek } from '@/components/work/usePeek'
import { useTaskList } from '@/components/work/useTaskList'
import { OPEN_CATEGORIES } from '@/components/work/viewState'

import { projectPath, useProject } from './projectContext'

const SHOWN = 8

export function NextTasks(): JSX.Element {
  const { detail, workspace, handle, reload } = useProject()
  const directory = useDirectory(workspace)
  const { open } = usePeek()
  const [error, setError] = useState<string | null>(null)
  const list = useTaskList(
    () => listTasks({ project: `${workspace}/${handle}`, recurring: 'false', category: OPEN_CATEGORIES.join(','), limit: SHOWN }, workspace),
    [workspace, handle],
  )
  const all = projectPath(workspace, handle, 'tasks')
  const rows = list.tasks
  return (
    <Section
      id="project-next"
      title="Next tasks"
      action={
        <>
          {detail.open_task_count > 0 && (
            <Link to={all} className={buttonVariants({ size: 'sm', variant: 'ghost' })}>
              All {detail.open_task_count} open
            </Link>
          )}
          {detail.may_edit && (
            <Link to={`${all}?new=1`} className={buttonVariants({ size: 'sm', variant: 'outline' })}>New task</Link>
          )}
        </>
      }
    >
      {(error || list.error) && <p role="alert" className="mb-2 text-[12px] text-destructive">{error ?? list.error}</p>}
      {rows === null ? (
        !list.error && <div className="h-40 animate-pulse rounded-lg bg-muted" aria-label="Loading tasks" role="status" />
      ) : (
        <TaskTable
          tasks={rows.slice(0, SHOWN)}
          directory={directory}
          columns={['assignee', 'due']}
          onOpen={(t) => open(t.key)}
          onPatch={(key, body, optimistic) => {
            setError(null)
            list.patch(key, body, optimistic).then(reload).catch((e: unknown) => setError(`${key}: ${errorText(e, 'not changed')}`))
          }}
          empty={detail.task_count > 0 ? 'Nothing open right now. Repeating tasks are on the Tasks tab.' : 'No tasks yet.'}
        />
      )}
      <TaskPeek />
    </Section>
  )
}

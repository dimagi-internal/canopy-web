// /w/:workspace/tasks — every task in the workspace, people's and agents'
// alike: My tasks, Waiting on you, Created by me and All, as one dense list.
import type { JSX } from 'react'
import { useParams } from 'react-router-dom'

import { PageHeader } from '@/components/PageHeader'
import { TasksView } from '@/components/work/TasksView'

export function TasksPage(): JSX.Element {
  const { workspace = '' } = useParams()
  return (
    <div className="mx-auto max-w-6xl">
      <TasksView
        key={workspace}
        workspace={workspace}
        tabs
        storageKey={`canopy.tasks.${workspace}`}
        header={(create) => (
          <PageHeader title="Tasks" subtitle="Every task in this workspace, people's and agents' alike." actions={create} />
        )}
      />
    </div>
  )
}

import type { JSX, ReactNode } from 'react'
import { PageHeader } from '@/components/PageHeader'
import { useParams } from 'react-router-dom'
import { ObjectTabs } from '@/components/objectPage/ObjectTabs'
import { scopedPath } from '../../lib/scopedLinks'

/** One dashboard: is everything set up right, how is it used, and who works with whom. */
const VIEWS = [
  { to: 'pulse', label: 'Pulse' },
  { to: 'health', label: 'Health' },
  { to: 'machines', label: 'Machines' },
  { to: 'analytics', label: 'Analytics' },
  { to: 'usage', label: 'Usage' },
  { to: 'network', label: 'Network' },
  { to: 'brain', label: 'Learning' },
]

export function HealthViews({ title, more }: {
  title: string
  /** Links to what else this view has, on the line under its name: fewer rows before the view itself. */
  more?: ReactNode
}): JSX.Element {
  const { workspace = '' } = useParams()
  return (
    <>
      <PageHeader title={title} subtitle={
        <span className="flex flex-wrap items-center justify-between gap-x-6 gap-y-2">
          {`${workspace} and every workspace below it`}
          {more}
        </span>
      } />
      <ObjectTabs label="Dashboard views" className="mb-4"
        tabs={VIEWS.map((v) => ({ to: scopedPath(workspace, `/${v.to}`), label: v.label, end: v.to !== 'machines' }))} />
    </>
  )
}

/** Shown to a non-admin: every view is the admin tier, like the topology. */
export function AdminOnly({ what }: { what: string }): JSX.Element {
  return (
    <p className="text-[13px] text-muted-foreground" data-testid="health-forbidden">
      Only a workspace admin or owner can see {what}.
    </p>
  )
}

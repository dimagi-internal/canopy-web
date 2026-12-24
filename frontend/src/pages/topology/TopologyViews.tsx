import type { JSX } from 'react'
import { useParams } from 'react-router-dom'
import { ObjectTabs } from '@/components/objectPage/ObjectTabs'
import { scopedPath } from '../../lib/scopedLinks'

/** The map, the tables it is drawn from, and the cloud fleets whose machines come and go. */
const VIEWS = [
  { to: '', label: 'Map' },
  { to: '/runners', label: 'Runners' },
  { to: '/fleets', label: 'Fleets' },
  { to: '/agents', label: 'Agent access' },
]

export function TopologyViews(): JSX.Element {
  const { workspace = '' } = useParams()
  const base = scopedPath(workspace, '/settings/topology')
  return (
    <ObjectTabs label="Topology views" className="mb-4"
      tabs={VIEWS.map((v) => ({ to: `${base}${v.to}`, label: v.label, end: v.to !== '/fleets' }))} />
  )
}

import type { JSX } from 'react'
import { Link, useParams } from 'react-router-dom'
import { StatusBadge } from 'canopy-ui/ui'

import { listRunnerFleets, type RunnerFleetOut } from '@/api/runnerFleets'
import { Td, Th, Tr } from '@/components/DataTable'
import { EmptyState } from '@/components/EmptyState'
import { PageHeader } from '@/components/PageHeader'
import { usePolled } from '@/hooks/usePolled'
import { scopedPath } from '@/lib/scopedLinks'
import { TopologyViews } from '../TopologyViews'
import { count, hoursWords } from './fleetWords'

const STATUS = {
  pending: { label: 'Needs approval', tone: 'warning' },
  active: { label: 'Running', tone: 'success' },
  retired: { label: 'Retired', tone: 'neutral' },
} as const

/** The cloud fleets you own (`/settings/topology/fleets`). Only a fleet's owner can read or
 *  change it, whichever workspace they are in. */
export function RunnerFleetsPage(): JSX.Element {
  const { workspace = '' } = useParams()
  const { data: fleets, error } = usePolled(listRunnerFleets, { ms: 30_000 })
  return (
    <>
      <TopologyViews />
      <PageHeader title="Fleets" subtitle="Groups of cloud machines that canopy grows, shrinks and replaces for you. You see the ones you own." />
      {!fleets && error && <p className="text-[13px] text-destructive">{error.message}</p>}
      {!fleets && !error && <p className="text-[13px] text-muted-foreground">Loading…</p>}
      {fleets?.length === 0 && (
        <EmptyState title="You own no fleet.">
          One is made from a terminal with <code>runner/ec2/fleet.sh up</code>, and approved with your passkey.
        </EmptyState>
      )}
      {fleets && fleets.length > 0 && <FleetsTable fleets={fleets} workspace={workspace} />}
    </>
  )
}

function FleetsTable({ fleets, workspace }: { fleets: RunnerFleetOut[]; workspace: string }): JSX.Element {
  return (
    <div className="relative overflow-x-auto">
      <table className="w-full text-[13px]" data-testid="fleets-table">
        <thead className="text-left text-muted-foreground">
          <Tr rule="bottom">
            <Th density="roomy-gap">Fleet</Th>
            <Th density="roomy-gap">State</Th>
            <Th density="roomy-gap">Machines</Th>
            <Th density="roomy-gap" hideBelow="sm">Replaced</Th>
            <Th density="roomy-gap" hideBelow="md">Works for</Th>
          </Tr>
        </thead>
        <tbody>
          {fleets.map((f) => {
            const status = STATUS[f.status as keyof typeof STATUS] ?? STATUS.retired
            const running = new Set((f.members ?? []).filter((m) => m.power === 'on').map((m) => m.instance_id)).size
            return (
              <Tr rule="bottom" key={f.id}>
                <Td density="roomy-gap">
                  <Link to={scopedPath(workspace, `/settings/topology/fleets/${f.id}`)} className="font-medium text-primary hover:underline">
                    {f.name}
                  </Link>
                </Td>
                <Td density="roomy-gap"><StatusBadge tone={status.tone}>{status.label}</StatusBadge></Td>
                <Td density="roomy-gap">{running} running, {f.min_members} to {f.max_members}</Td>
                <Td density="roomy-gap" hideBelow="sm">
                  {f.rotate_after_hours ? `After ${hoursWords(f.rotate_after_hours)}` : 'When you ask'}
                </Td>
                <Td density="roomy-gap" hideBelow="md">
                  {[f.workspace, ...(f.trees ?? []).filter((t) => t.status === 'active').map((t) => t.workspace)].join(', ')}
                  {(f.trees ?? []).some((t) => t.status === 'pending') && (
                    <span className="text-muted-foreground"> · {count((f.trees ?? []).filter((t) => t.status === 'pending').length, 'approval')} waiting</span>
                  )}
                </Td>
              </Tr>
            )
          })}
        </tbody>
      </table>
    </div>
  )
}

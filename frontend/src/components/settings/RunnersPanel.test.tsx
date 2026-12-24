// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, screen, within } from '@testing-library/react'
import type { RunnerOut } from '@/api/harness'
import { makeRunner } from '@/testing/factories'
import { renderWithRouter } from '@/testing/render'
import { RunnersPanel, fleetSummary, groupRunners } from './RunnersPanel'
import type * as HarnessApi from '@/api/harness'

const listRunners = vi.fn<typeof HarnessApi.listRunners>()
vi.mock(import('@/api/harness'), () => ({ listRunners: (...a) => listRunners(...a) }))

const FLEET = 'f0000000-0000-0000-0000-000000000001'

function member(instance: string, tree: string, state: string, over: Partial<RunnerOut> = {}): RunnerOut {
  const short = instance.replace(/^i-/, '')
  return makeRunner({
    id: `${short}-${tree}`, name: tree === 'dimagi' ? `dimagi-fleet-1-${short}` : `dimagi-fleet-1-${short}-${tree}`,
    kind: 'cloud', workspace: tree, fleet_id: FLEET, fleet_name: tree === 'dimagi' ? 'dimagi-fleet-1' : 'marshellis-fleet-1',
    fleet_workspace: 'dimagi', fleet_tree: tree, instance_id: instance, machine_state: state,
    status: state === 'spare' ? 'stale' : 'online', ...over,
  })
}

// dimagi-fleet-1 as the Runners card receives it: three machines, two trees each — six rows.
const fleetRows = [
  member('i-03000f3c524bfe90d', 'dimagi', 'running'),
  member('i-0c9d141a4611fa2c5', 'dimagi', 'running'),
  member('i-03000f3c524bfe90d', 'marshellis', 'running'),
  member('i-0c9d141a4611fa2c5', 'marshellis', 'running'),
  member('i-085a1c1012d797016', 'dimagi', 'spare'),
  member('i-085a1c1012d797016', 'marshellis', 'spare'),
]

describe('groupRunners', () => {
  it('makes a fleet one item, each machine once with its trees', () => {
    const items = groupRunners([...fleetRows, makeRunner({ id: 'z', name: 'cloud-zdr-1', kind: 'cloud' })])
    expect(items).toHaveLength(2)
    const fleet = items[0]
    if (fleet.kind !== 'fleet') throw new Error('expected a fleet')
    expect(fleet.name).toBe('dimagi-fleet-1')
    expect(fleet.machines.map((m) => [m.instanceId, m.state, m.runners.map((r) => r.fleet_tree)])).toEqual([
      ['i-03000f3c524bfe90d', 'running', ['dimagi', 'marshellis']],
      ['i-0c9d141a4611fa2c5', 'running', ['dimagi', 'marshellis']],
      ['i-085a1c1012d797016', 'spare', ['dimagi', 'marshellis']],
    ])
    expect(fleetSummary(fleet.machines)).toBe('fleet · 2 live machines, 1 spare')
  })
})

describe('RunnersPanel', () => {
  beforeEach(() => listRunners.mockReset())
  afterEach(cleanup)

  it('shows a fleet as one row, its machines folded under it, and a spare as a spare', async () => {
    listRunners.mockResolvedValue([...fleetRows, makeRunner({ id: 'z', name: 'cloud-zdr-1', kind: 'cloud' })])
    renderWithRouter(<RunnersPanel />)
    const fleet = await screen.findByTestId(`fleet-${FLEET}`)
    expect(fleet.textContent).toContain('dimagi-fleet-1')
    expect(fleet.textContent).toContain('fleet · 2 live machines, 1 spare')
    expect(within(fleet).getByRole('link', { name: 'Fleet →' }).getAttribute('href')).toBe(`/w/dimagi/settings/topology/fleets/${FLEET}`)
    expect(screen.queryByText('dimagi-fleet-1-03000f3c524bfe90d')).toBeNull()
    expect(screen.getByText('cloud-zdr-1')).toBeTruthy()

    expect(screen.queryByTestId(/^machine-/)).toBeNull()
    fireEvent.click(within(fleet).getByRole('button', { name: /dimagi-fleet-1/ }))
    const spare = await screen.findByTestId('machine-i-085a1c1012d797016')
    expect(spare.textContent).toContain('machine 085a1c')
    expect(spare.textContent).toContain('spare · stopped, never used')
    expect(spare.textContent).not.toContain('stale')
    expect(within(spare).getByRole('link', { name: 'marshellis' }).getAttribute('href')).toBe('/w/marshellis/runners/085a1c1012d797016-marshellis')
    expect(screen.getAllByTestId(/^machine-/)).toHaveLength(3)
    expect(screen.getByTestId('machine-i-03000f3c524bfe90d').textContent).toContain('running')
  })

  it('says a laptop that is off is offline, not stale', async () => {
    listRunners.mockResolvedValue([
      makeRunner({ id: 'l', name: 'jj-mbp', kind: 'emdash', status: 'stale' }),
      makeRunner({ id: 'c', name: 'cloud-ec2-live', kind: 'cloud', status: 'stale' }),
    ])
    renderWithRouter(<RunnersPanel />)
    expect(await screen.findByText('offline')).toBeTruthy()
    expect(screen.getByText('stale')).toBeTruthy()
    expect(screen.getByText('A laptop shows online while canopy is running on that machine.')).toBeTruthy()
  })
})

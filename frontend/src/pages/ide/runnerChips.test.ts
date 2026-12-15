import { describe, expect, it } from 'vitest'
import type { RunnerOut } from '@/api/harness'
import { fleetChipLabel, runnerChips, runnerFilterRows } from './runnerChips'

const runner = (id: string, extra: Partial<RunnerOut> = {}) =>
  ({ id, name: id, status: 'online', host: '', fleet_id: null, fleet_name: '', instance_id: '', fleet_tree: '',
     power: 'on', leaving: false, ...extra }) as RunnerOut

const member = (id: string, instance: string, tree: string, extra: Partial<RunnerOut> = {}) =>
  runner(id, {
    name: `dimagi-fleet-1-${instance}${tree === 'marshellis' ? '-marshellis' : ''}`,
    fleet_id: 'f1', fleet_name: 'dimagi-fleet-1', instance_id: `i-${instance}`, fleet_tree: tree, ...extra,
  })

const on = (runnerId: string) => ({ status: 'active', runner_id: runnerId, runner_name: runnerId, runner_status: 'online', runner_host: '' })

describe('the /ide runner filter groups a fleet', () => {
  it("is one fleet row with its sessions summed, each runner named by machine and tree", () => {
    const runners = [
      member('a', '0728ee16060fbf524', 'dimagi'),
      member('b', '0728ee16060fbf524', 'marshellis'),
      member('c', '064104f5fb1d50fe9', 'dimagi'),
      runner('jj-mbp'),
    ]
    const rows = runnerFilterRows(runnerChips(runners, [on('a'), on('a'), on('b'), on('jj-mbp')], false))
    expect(rows.map((r) => (r.kind === 'fleet' ? `${r.name}:${r.count}` : r.chip.name))).toEqual(
      ['dimagi-fleet-1:3', 'jj-mbp'])
    const fleet = rows[0]
    expect(fleet.kind === 'fleet' && fleet.chips.map(fleetChipLabel)).toEqual(
      ['on 064104 · dimagi', 'on 0728ee · dimagi', 'on 0728ee · marshellis'])
  })

  it('leaves out the runners of a machine no longer in service, unless a session is on one', () => {
    const runners = [
      member('a', '0728ee16060fbf524', 'dimagi'),
      member('spare', '022d62f0457d97855', 'dimagi', { power: 'stopped' }),
      member('going', '00233a15530ba0da9', 'dimagi', { leaving: true }),
      member('gone', '045459acadd351330', 'dimagi', { power: 'stopped' }),
    ]
    const chips = runnerChips(runners, [on('gone')], false)
    expect(chips.map((c) => c.key).sort()).toEqual(['a', 'gone'])
  })

  it('groups a session on a fleet runner the list does not hold by the session’s own fleet', () => {
    const s = { ...on('x'), runner_fleet: { id: 'f1', name: 'dimagi-fleet-1', workspace: 'dimagi', instance_id: 'i-0728ee16060fbf524', tree: 'marshellis' } }
    const rows = runnerFilterRows(runnerChips([], [s], false))
    expect(rows).toHaveLength(1)
    expect(rows[0].kind === 'fleet' && fleetChipLabel(rows[0].chips[0])).toBe('on 0728ee · marshellis')
  })
})

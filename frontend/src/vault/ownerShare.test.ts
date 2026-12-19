import { describe, expect, it } from 'vitest'
import type { ShareStateOut } from '@/api/connections'
import { autoChoice, nextShare } from './ownerShare'

const T1 = 'A'.repeat(43)
const EVA = { id: '12', slug: 'eva', name: 'Eva' }
const HAL = { id: '40', slug: 'hal', name: 'Hal' }
const lent = (a: typeof EVA, via_team = '') => ({ ...a, via_team, tool_classes: ['read'], may_remove: true })
const BOARD = { slug: 'board', name: 'Board', shared: true, tool_classes: ['read'], waiting: [], left: [],
  agents: [{ id: '50', slug: 'adv', name: 'Advisor' }] }
const state = (over: Record<string, unknown> = {}) => ({
  id: 'c1', state: 'active', owner_agent: null, agents: [EVA, HAL], teams: [], granted: [], removed: [],
  candidates: [{ kind: 'device', target: T1, agent_id: '', runner_name: 'jj-laptop', mine: true, public_jwk: {} }],
  server: { available: true, on: false, statements_enabled: true, provider_calls: true }, ...over,
}) as unknown as ShareStateOut
const signed = (agents: string[], extra: Record<string, unknown> = {}) => ({ agents, my_computers: [], ...extra })

describe('nextShare', () => {
  it('keeps what is shared now: the verified statement, cut down to what the server still lends', () => {
    const s = state({ granted: [lent(HAL)], removed: ['12'] })
    expect(nextShare(s, signed(['12', '40'])).choice).toEqual({ agents: ['40'], myComputers: [], canopyWeb: false })
  })

  it('never widens the statement with an agent the server reports', () => {
    const s = state({ granted: [lent(EVA), lent(HAL)] })
    expect(nextShare(s, signed(['40'])).choice.agents).toEqual(['40'])
  })

  it('adds what is picked, and says it is added', () => {
    const s = state({ granted: [lent(HAL)] })
    expect(nextShare(s, signed(['40']), { addAgents: ['12'] })).toMatchObject({ choice: { agents: ['12', '40'] }, add: ['12'] })
  })

  it('a team brings all its agents, and an agent that left it is dropped', () => {
    const s = state({ teams: [{ ...BOARD, left: ['40'] }], granted: [lent(HAL, 'board')] })
    expect(nextShare(s, signed(['40', '50']))).toMatchObject({ choice: { agents: ['50'] }, teams: ['board'], add: [] })
  })

  it('adding a team adds its agents', () => {
    const s = state({ teams: [{ ...BOARD, shared: false }] })
    expect(nextShare(s, null, { addTeam: 'board' })).toMatchObject({ choice: { agents: ['50'] }, teams: ['board'], add: ['50'] })
  })

  it('an agent that no longer can be chosen is dropped and named', () => {
    const s = state({ agents: [HAL], granted: [lent(EVA), lent(HAL)] })
    const out = nextShare(s, signed(['12', '40']))
    expect(out.choice.agents).toEqual(['40'])
    expect(out.dropped).toEqual(['agent 12 (you no longer administer it)'])
  })

  it('computers and canopy-web come from the verified statement, or the change', () => {
    const s = state()
    expect(nextShare(s, signed([], { my_computers: [T1], canopy_web: 'k' })).choice).toEqual({ agents: [], myComputers: [T1], canopyWeb: true })
    expect(nextShare(s, signed([], { my_computers: [T1] }), { computers: [], canopyWeb: true }).choice)
      .toEqual({ agents: [], myComputers: [], canopyWeb: true })
  })
})

describe('autoChoice', () => {
  it('a reconnect never gives back an agent taken off it', () => {
    const s = state({ owner_agent: EVA, agents: [EVA, HAL], removed: ['40'], server: { provider_calls: false } })
    expect(autoChoice(s, signed(['12', '40']))).toEqual({ kind: 'ready', choice: { agents: ['12'], myComputers: [], canopyWeb: false } })
  })
})

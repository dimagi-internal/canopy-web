import { describe, expect, it } from 'vitest'

import { applyFrame, EMPTY_SUPERVISOR_STATE } from './useLiveSupervisor'
import type { SupervisorRunnerLive } from '@/api/types.ws'

const runner = (id: string, status = 'online'): SupervisorRunnerLive => ({
  id,
  name: `r-${id}`,
  kind: 'cloud',
  status,
  last_heartbeat_at: null,
})

describe('applyFrame', () => {
  it('seeds state from a snapshot', () => {
    const s = applyFrame(EMPTY_SUPERVISOR_STATE, {
      type: 'supervisor.snapshot',
      runners: [runner('a')],
      waiting: { echo: 2 },
      total_waiting: 2,
    })
    expect(Object.keys(s.runners)).toEqual(['a'])
    expect(s.waiting).toEqual({ echo: 2 })
    expect(s.totalWaiting).toBe(2)
  })

  it('upserts a runner by id on a runner delta', () => {
    const seeded = applyFrame(EMPTY_SUPERVISOR_STATE, {
      type: 'supervisor.snapshot',
      runners: [runner('a', 'online')],
      waiting: {},
      total_waiting: 0,
    })
    const next = applyFrame(seeded, { type: 'supervisor.runner', runner: runner('a', 'stale') })
    expect(next.runners['a'].status).toBe('stale')
  })

  it('keeps the snapshot total, which is not the sum of its per-agent counts', () => {
    // An unrouted ask waits on you but is on no agent's board.
    const s = applyFrame(EMPTY_SUPERVISOR_STATE, {
      type: 'supervisor.snapshot',
      runners: [],
      waiting: { echo: 1 },
      total_waiting: 2,
    })
    expect(s.totalWaiting).toBe(2)
  })

  it('treats a waiting delta as a signal to re-read, never as a count', () => {
    const seeded = applyFrame(EMPTY_SUPERVISOR_STATE, {
      type: 'supervisor.snapshot',
      runners: [],
      waiting: { echo: 1, ada: 1 },
      total_waiting: 2,
    })
    expect(seeded.waitingRev).toBe(0)
    // Waiting on ANYONE at echo, the same frame for every member: not yours.
    const next = applyFrame(seeded, { type: 'supervisor.waiting', agent: 'echo', waiting_count: 4 })
    expect(next.waiting).toEqual({ echo: 1, ada: 1 })
    expect(next.totalWaiting).toBe(2)
    expect(next.waitingRev).toBe(1)
  })

  it('asks for a re-read on a reconnect snapshot, not on the first', () => {
    const frame = { type: 'supervisor.snapshot' as const, runners: [], waiting: {}, total_waiting: 0 }
    const first = applyFrame(EMPTY_SUPERVISOR_STATE, frame)
    expect(first.waitingRev).toBe(0)
    expect(applyFrame(first, frame).waitingRev).toBe(1)
  })
})

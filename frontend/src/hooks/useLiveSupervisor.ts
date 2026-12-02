import { useState } from 'react'

import type { SupervisorFrame, SupervisorRunnerLive } from '@/api/types.ws'
import { wsUrl } from '@/lib/wsUrl'

import { useReconnectingSocket } from './useReconnectingSocket'

export interface SupervisorState {
  runners: Record<string, SupervisorRunnerLive>
  /** Per agent slug, the tasks waiting on YOU — as of the last snapshot. */
  waiting: Record<string, number>
  /** All the tasks waiting on you (the Waiting tab's list), as of the last
   *  snapshot. Not a sum of `waiting`: an unrouted ask is on no agent's board. */
  totalWaiting: number
  /** Bumped whenever the waiting set may have moved since the list was read:
   *  a `supervisor.waiting` delta, or a fresh snapshot after a reconnect. */
  waitingRev: number
  seeded: boolean
}

export const EMPTY_SUPERVISOR_STATE: SupervisorState = {
  runners: {},
  waiting: {},
  totalWaiting: 0,
  waitingRev: 0,
  seeded: false,
}

// Pure reducer: a snapshot seeds state; runner deltas patch it. Exported so it
// unit-tests without a socket.
//
// A `supervisor.waiting` delta is NOT patched in: it is one agent's count of
// tasks waiting on ANYONE, the same frame for every member of its workspace, so
// it cannot say what waits on you. It only says "something moved" — the page
// re-reads its list (`waitingRev`), and the list is the number.
export function applyFrame(state: SupervisorState, frame: SupervisorFrame): SupervisorState {
  switch (frame.type) {
    case 'supervisor.snapshot': {
      const runners: Record<string, SupervisorRunnerLive> = {}
      for (const r of frame.runners) runners[r.id] = r
      return {
        runners,
        waiting: { ...frame.waiting },
        totalWaiting: frame.total_waiting,
        // The first snapshot agrees with the mount fetch; a later one follows a
        // reconnect, across which deltas may have been missed.
        waitingRev: state.seeded ? state.waitingRev + 1 : state.waitingRev,
        seeded: true,
      }
    }
    case 'supervisor.runner':
      return { ...state, runners: { ...state.runners, [frame.runner.id]: frame.runner } }
    case 'supervisor.waiting':
      return { ...state, waitingRev: state.waitingRev + 1 }
    default:
      return state
  }
}

export interface LiveSupervisor {
  runners: SupervisorRunnerLive[]
  /** The snapshot's per-agent waiting-on-you counts; a stand-in until the list loads. */
  waiting: Record<string, number>
  /** The snapshot's waiting-on-you total; a stand-in until the list loads. */
  totalWaiting: number
  /** Changes when the waiting list should be re-read. */
  waitingRev: number
  connected: boolean
  hasSnapshot: boolean
}

// Live /supervisor: snapshot on connect, then runner/waiting deltas, over one WS
// with backoff reconnect. SupervisorPage layers this over its mount fetch.
export function useLiveSupervisor(): LiveSupervisor {
  const [state, setState] = useState<SupervisorState>(EMPTY_SUPERVISOR_STATE)
  const [hasSnapshot, setHasSnapshot] = useState(false)
  const { connected } = useReconnectingSocket(wsUrl('ws/supervisor/'), (raw) => {
    const frame = raw as SupervisorFrame
    if (frame.type === 'supervisor.snapshot') setHasSnapshot(true)
    setState((prev) => applyFrame(prev, frame))
  })

  return {
    runners: Object.values(state.runners),
    waiting: state.waiting,
    totalWaiting: state.totalWaiting,
    waitingRev: state.waitingRev,
    connected,
    hasSnapshot,
  }
}

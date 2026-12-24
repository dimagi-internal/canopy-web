// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, renderHook } from '@testing-library/react'

import { currentSpecs, runPageAction } from '@/widget/pageActions'
import type * as AlertsApi from '@/api/alerts'
import type * as AgentsApi from '@/api/agents'
import { partial } from '@/testing/partial'

const loadAlerts = vi.fn<typeof AlertsApi.loadAlerts>()
vi.mock(import('@/api/alerts'), async (orig) => ({
  ...(await orig()),
  loadAlerts: (...a) => loadAlerts(...a),
}))
const listMyTasks = vi.fn<typeof AgentsApi.listMyTasks>()
vi.mock(import('@/api/agents'), async (orig) => ({
  ...(await orig()),
  listMyTasks: (...a) => listMyTasks(...a),
}))

const { TEXT_MAX, useSupervisorReads } = await import('./useSupervisorReads')

afterEach(() => {
  cleanup()
  loadAlerts.mockReset()
  listMyTasks.mockReset()
})

describe('the person’s alerts and waiting tasks, read by the agent in the panel', () => {
  it('offers both reads while the page is mounted, and withdraws them after', () => {
    const { unmount } = renderHook(() => useSupervisorReads())
    expect(currentSpecs().map((s) => s.name)).toEqual(['reviewFleetAlerts', 'reviewWaitingTasks'])
    unmount()
    expect(currentSpecs()).toEqual([])
  })

  it('answers with every open alert the person sees, and who has each', async () => {
    loadAlerts.mockResolvedValue(partial([
      { id: 7, kind: 'turn_failure', severity: 'action', title: 'A failure', body: 'x'.repeat(TEXT_MAX + 50),
        handler_agent: 'ada', handler_email: '', needs_you: 'no', actions: [{ id: 'dismiss', label: 'Dismiss', closes: true, href: '' }] },
    ]))
    renderHook(() => useSupervisorReads())
    const out = (await runPageAction('reviewFleetAlerts', {})) as { count: number; alerts: Record<string, unknown>[] }
    expect(loadAlerts).toHaveBeenCalledWith(undefined, 'open')
    expect(out.count).toBe(1)
    expect(out.alerts[0]).toMatchObject({ id: 7, handler_agent: 'ada', needs_you: 'no', actions: [{ id: 'dismiss', label: 'Dismiss' }] })
    expect(String(out.alerts[0].body)).toHaveLength(TEXT_MAX + 1)
  })

  it('answers with the same waiting list the page counts, and drops an ask that is closed', async () => {
    listMyTasks.mockResolvedValue(partial([
      { key: 'CON-1', title: 'Open', agent_slug: 'ace', ask_open: true, ask_kind: 'review', ask_body: 'Go?', links: [] },
      { key: 'CON-2', title: 'Parked', agent_slug: null, created_by_agent_slug: 'hal', ask_open: false,
        ask_kind: 'review', ask_body: 'Old ask', next_action: 'Your move', links: [] },
    ]))
    renderHook(() => useSupervisorReads())
    const out = (await runPageAction('reviewWaitingTasks', {})) as { count: number; tasks: Record<string, unknown>[] }
    expect(listMyTasks).toHaveBeenCalledWith({ waiting: 'me' })
    expect(out.count).toBe(2)
    expect(out.tasks[0]).toMatchObject({ key: 'CON-1', ask_kind: 'review', ask: 'Go?' })
    expect(out.tasks[1]).toMatchObject({ key: 'CON-2', agent: 'hal', ask: '', next_action: 'Your move' })
  })

  it('refuses, rather than answering an empty list, when the read fails', async () => {
    loadAlerts.mockRejectedValue(new Error('offline'))
    renderHook(() => useSupervisorReads())
    await expect(runPageAction('reviewFleetAlerts', {})).rejects.toThrow('offline')
  })
})

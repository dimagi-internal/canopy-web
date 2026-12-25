// @vitest-environment jsdom
import { cleanup, screen, waitFor } from '@testing-library/react'
import { renderWithRouter } from '@/testing/render'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type * as HandoffsApi from '@/api/handoffs'

const handoffReport = vi.fn<typeof HandoffsApi.handoffReport>()
vi.mock(import('@/api/handoffs'), () => ({ handoffReport }))

const { RunnerTransfers, transfersLine } = await import('./RunnerTransfers')

afterEach(() => {
  cleanup()
  handoffReport.mockReset()
})

const report = (over = {}) => ({
  since: '', until: '', source_runner: 'r1', target_runner: '', total: 4,
  capture: { packed: 3, packing: 0, no_snapshot: 1, superseded: 0 },
  no_snapshot_reasons: { unreachable: 1 },
  restore: { verified: 2, mismatch: 1, failed: 0, pending: 0, none: 1 },
  close: { closed: 2, pending: 1, failed: 0, kept: 1, none: 0 },
  time_to_settle: { count: 4, median_seconds: 30, p90_seconds: 60 },
  time_to_restore: { count: 2, median_seconds: 90, p90_seconds: 120 },
  stopped: { total: 1, whole: 1, whole_in_a_row: 1, trusted_after: 50 },
  problem_total: 2, problem_counts: {},
  problems: [{
    handoff_id: 'h1', session_id: 's1234567890', workspace: 'w1', session_title: 'Export audit',
    source_runner: 'box', target_runner: 'cloud-b', created_at: '', problems: ['restore_mismatch', 'kept_open'],
    capture_status: 'captured', restore_status: 'mismatch', close_status: 'kept', reason: 'restore: HEAD differs',
  }],
  problems_truncated: true,
  ...over,
})

describe('RunnerTransfers', () => {
  it('says the week in one line', () => {
    expect(transfersLine(report() as never)).toBe(
      'Last 7 days: 4 moved off, 2 verified, 1 with no snapshot, 2 problems')
  })

  it('asks for this runner as the source and lists its problems', async () => {
    handoffReport.mockResolvedValue(report())
    renderWithRouter(<RunnerTransfers runnerId="r1" />)
    await waitFor(() => expect(screen.getByTestId('runner-transfers')).toBeTruthy())
    expect(handoffReport.mock.calls[0][0]).toMatchObject({ sourceRunner: 'r1' })
    expect(screen.getByText('Export audit').getAttribute('href')).toBe('/w/w1/sessions/s1234567890')
    expect(screen.getByText('restore mismatch, left open')).toBeTruthy()
    expect(screen.getByText('1 more not shown.')).toBeTruthy()
  })

  it('shows nothing when no session moved off', async () => {
    handoffReport.mockResolvedValue(report({ total: 0, problems: [], problem_total: 0 }))
    const { container } = renderWithRouter(<RunnerTransfers runnerId="r1" />)
    await waitFor(() => expect(handoffReport).toHaveBeenCalled())
    expect(container.textContent).toBe('')
  })
})

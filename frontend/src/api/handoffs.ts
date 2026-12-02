// Transfer report client — how session transfers (moving a live session between
// runners, apps/canopy_sessions/handoff.py) went across many sessions, counted over
// the sessions the caller may read (apps/canopy_sessions/handoff_report.py).
import { apiV2 } from './client.v2'
import type { components } from './generated'
import { unwrap } from './problem'

export type HandoffReportOut = components['schemas']['HandoffReportOut']
export type HandoffProblemOut = components['schemas']['HandoffProblemOut']

export interface HandoffReportParams {
  since?: string
  until?: string
  /** A runner's id or name. */
  sourceRunner?: string
  targetRunner?: string
  problemLimit?: number
}

export async function handoffReport(p: HandoffReportParams = {}): Promise<HandoffReportOut> {
  const res = await apiV2.GET('/api/canopy-sessions/handoff-report', {
    params: {
      query: {
        since: p.since,
        until: p.until,
        source_runner: p.sourceRunner,
        target_runner: p.targetRunner,
        problem_limit: p.problemLimit,
      },
    },
  })
  return unwrap(res, 'handoffReport') as HandoffReportOut
}

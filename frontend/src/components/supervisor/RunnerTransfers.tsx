import { useEffect, useState, type JSX } from 'react'
import { Link } from 'react-router-dom'
import { handoffReport, type HandoffReportOut } from '@/api/handoffs'
import { Td, Th, Tr } from '@/components/DataTable'
import { Section } from '@/components/objectPage/settingsLayout'
import { scopedPath } from '@/lib/scopedLinks'

// The last week of sessions moved OFF one runner, on the runner's overview page
// (pages/runner/RunnerOverview.tsx): how many moved, how many arrived with their
// work restored and verified, and the ones that lost or risked it. Counted over
// the sessions the viewer may read (GET /api/canopy-sessions/handoff-report);
// nothing renders when none moved.

const WEEK_MS = 7 * 24 * 60 * 60 * 1000
const SHOWN = 5

const PROBLEM_LABEL: Record<string, string> = {
  no_snapshot: 'no snapshot',
  restore_mismatch: 'restore mismatch',
  restore_failed: 'restore failed',
  restore_stuck: 'restore stuck',
  close_failed: 'close failed',
  kept_open: 'left open',
}

export function transfersLine(r: HandoffReportOut): string {
  const parts = [`${r.total} moved off`, `${r.restore.verified ?? 0} verified`]
  const none = r.capture.no_snapshot ?? 0
  if (none) parts.push(`${none} with no snapshot`)
  parts.push(`${r.problem_total} ${r.problem_total === 1 ? 'problem' : 'problems'}`)
  return `Last 7 days: ${parts.join(', ')}`
}

export function RunnerTransfers({ runnerId }: { runnerId: string }): JSX.Element | null {
  const [report, setReport] = useState<HandoffReportOut | null>(null)

  useEffect(() => {
    let live = true
    handoffReport({
      sourceRunner: runnerId,
      since: new Date(Date.now() - WEEK_MS).toISOString(),
      problemLimit: SHOWN,
    })
      .then((r) => live && setReport(r))
      // A summary beside the page's real content: a failed read shows nothing.
      .catch(() => live && setReport(null))
    return () => {
      live = false
    }
  }, [runnerId])

  if (!report || report.total === 0) return null
  return (
    <Section id="transfers" title="Transfers">
    <div data-testid="runner-transfers">
      <p className="mb-2 text-[13px] text-foreground" data-testid="runner-transfers-line">
        {transfersLine(report)}
      </p>
      {report.problems.length > 0 && (
        <div className="overflow-x-auto">
          <table className="w-full text-[12px]">
            <thead>
              <Tr rule="bottom" head="plain" className="bg-muted text-[10px] uppercase tracking-wide">
                <Th density="tight">Session</Th>
                <Th density="tight">To</Th>
                <Th density="tight">Problem</Th>
                <Th density="tight">Why</Th>
              </Tr>
            </thead>
            <tbody>
              {report.problems.map((p) => (
                <Tr rule="bottom-last" key={p.handoff_id}>
                  <Td density="tight" tone="foreground" className="max-w-48 truncate">
                    <Link className="underline" to={scopedPath(p.workspace, `/sessions/${p.session_id}`)}>
                      {p.session_title || p.session_id.slice(0, 8)}
                    </Link>
                  </Td>
                  <Td density="tight" tone="muted">{p.target_runner || '—'}</Td>
                  <Td density="tight">{p.problems.map((k) => PROBLEM_LABEL[k] ?? k).join(', ')}</Td>
                  <Td density="tight" tone="muted" className="max-w-96 truncate" title={p.reason}>
                    {p.reason || '—'}
                  </Td>
                </Tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {report.problems_truncated && (
        <p className="mt-1 text-[11px] text-muted-foreground">
          {report.problem_total - report.problems.length} more not shown.
        </p>
      )}
    </div>
    </Section>
  )
}

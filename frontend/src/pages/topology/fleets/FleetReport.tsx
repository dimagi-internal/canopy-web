import type { JSX } from 'react'

import { getFleetReport, type RunnerFleetReportOut } from '@/api/runnerFleets'
import { Td, Th, Tr } from '@/components/DataTable'
import { usePolled } from '@/hooks/usePolled'
import { relativeAge } from '@/lib/relativeAge'

const pct = (v: number | null | undefined) => (v == null ? 'not recorded yet' : `${Math.round(v * 100)}% of the time`)
const secs = (v: number | null | undefined) => (v == null ? 'not recorded yet' : v < 120 ? `${v} s` : `${Math.round(v / 60)} min`)

/** The report asks for a week; a fleet recorded for less says so. */
function recorded(since: string, first: string | null | undefined): string {
  const late = first ? new Date(first).getTime() - new Date(since).getTime() : 0
  return late > 3_600_000 ? `Since ${new Date(first as string).toLocaleDateString()}, when this began to be recorded` : 'The last 7 days'
}

const WAITED = {
  own_chat_busy: 'behind an earlier message in the same chat', no_machine: 'no machine was free', other: 'another reason',
}

/** Whether the fleet has the right number and size of machines, over the last week. */
export function FleetReport({ fleetId }: { fleetId: string }): JSX.Element | null {
  const { data, error } = usePolled<RunnerFleetReportOut>(() => getFleetReport(fleetId), { ms: 60_000, deps: [fleetId] })
  if (!data) {
    return error ? <p role="alert" className="text-[13px] text-destructive">Could not read how the fleet was used.</p> : null
  }
  const { late_starts: late, added, disk } = data
  const facts = [
    ['No machine had room for a heavy run', pct(data.no_room)],
    ['Same, with the fleet at its maximum', pct(data.at_most_and_no_room)],
    ['One machine could have been done without', pct(data.spare)],
    ['Wait before a run starts', `${secs(data.wait_seconds.median)} usually, ${secs(data.wait_seconds.p99)} for the slowest 1 in 100`],
    ['Runs that started over a minute late', late.runs === 0 ? 'none' :
      `${late.runs}: ${late.own_chat_busy} behind an earlier message in the same chat, ${late.no_machine} with no machine free${late.no_machine ? ` (${secs(late.longest_no_machine_s)} at most)` : ''}, ${late.other} for another reason`],
    ['Extra machines removed again', added.removed === 0 ? 'none' : `${added.removed}, of which ${added.never_used} never ran anything`],
    ['Fullest disk', disk.fullest == null ? 'not recorded yet' :
      `${Math.round(disk.fullest * 100)}%. ${disk.nearly_full} of ${disk.machines} machines went over 80%`],
    ['Runs ended for lack of memory', data.oom_kills === 0 ? 'none' :
      `${data.oom_kills} programs stopped${data.last_oom_at ? `, the last ${relativeAge(data.last_oom_at)}` : ''}`],
  ]
  const changes = [...(data.changes ?? [])].reverse().slice(0, 8)
  return (
    <section data-testid="fleet-report">
      <h3 className="text-[15px] font-semibold text-foreground">Number and size of machines</h3>
      <p className="mb-2 mt-0.5 text-[12px] text-muted-foreground">
        {recorded(data.since, data.recorded_since)}, measured each minute. A machine has room when it has memory for one heavy run and work is not waiting for its processor.
      </p>
      <dl className="grid max-w-2xl grid-cols-[auto_1fr] gap-x-6 gap-y-1 text-[13px]">
        {facts.map(([k, v]) => [<dt key={k} className="text-muted-foreground">{k}</dt>, <dd key={`${k}-v`}>{v}</dd>])}
      </dl>
      {(late.longest ?? []).length > 0 && (
        <ul className="mt-4 flex flex-col gap-1 text-[13px]" aria-label="The longest waits">
          {(late.longest ?? []).map((w, i) => (
            <li key={w.turn_id ?? `withheld-${i}`}>
              <span className="text-muted-foreground">Waited {secs(w.waited_s)}{w.sent_at ? `, ${relativeAge(w.sent_at)}` : ''}:</span>{' '}
              {w.said || WAITED[w.why]}{' '}
              <span className="text-muted-foreground">{w.withheld ? '(a run you cannot open)' : `(run ${w.turn_id})`}</span>
            </li>
          ))}
        </ul>
      )}
      {(data.shapes ?? []).length > 0 && (
        <div className="mt-4 overflow-x-auto">
          <table className="w-full min-w-[560px] text-[13px]" data-testid="fleet-shapes">
            <caption className="mb-1 text-left text-[12px] text-muted-foreground">
              The same work on machines of other sizes (an estimate). Compare processor hours with what each size costs.
            </caption>
            <thead className="text-left text-[12px] text-muted-foreground">
              <Tr rule="bottom">
                <Th density="roomy-gap">Size</Th><Th density="roomy-gap" align="right">Machines, usually</Th>
                <Th density="roomy-gap" align="right">At the busiest</Th><Th density="roomy-gap" align="right">Processor hours</Th>
              </Tr>
            </thead>
            <tbody>
              {(data.shapes ?? []).map((s) => (
                <Tr rule="bottom" key={s.shape}>
                  <Td density="roomy-gap">{s.shape}</Td>
                  <Td density="roomy-gap" numeric align="right">{s.machines.median}</Td>
                  <Td density="roomy-gap" numeric align="right">{s.machines.most}</Td>
                  <Td density="roomy-gap" numeric align="right">{Math.round(s.processor_hours)}</Td>
                </Tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {(data.holds ?? []).length > 0 && (
        <ul className="mt-4 flex flex-col gap-1 text-[13px]" aria-label="Why the number of machines stayed the same">
          {(data.holds ?? []).slice(0, 4).map((h) => (
            <li key={h.why}><span className="text-muted-foreground">No change, {pct(h.share)}:</span> {h.why}</li>
          ))}
        </ul>
      )}
      {changes.length > 0 && (
        <ul className="mt-4 flex flex-col gap-1 text-[13px]" aria-label="Latest changes">
          {changes.map((c) => (
            <li key={c.at}><span className="text-muted-foreground">{relativeAge(c.at)}:</span> {c.why}</li>
          ))}
        </ul>
      )}
    </section>
  )
}

import { useMemo, useState, type JSX, type ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { Button } from 'canopy-ui/ui'

import type { MachineDiskOut } from '@/api/machines'
import { Td, Th, Tr } from '@/components/DataTable'
import { TimeChart } from '@/components/timeChart/TimeChart'
import { momentLabel } from '@/components/timeChart/timeScale'
import { relativeAge } from '@/lib/relativeAge'
import { scopedPath } from '@/lib/scopedLinks'
import { most, size } from './machineWords'

const STROKES = ['stroke-info', 'stroke-primary', 'stroke-special', 'stroke-warning', 'stroke-muted-foreground']
const AGENTS_SHOWN = 8
const SESSIONS_SHOWN = 10

/** Growth is what someone looks for here, so it alone is set in the text's own colour. */
function Change({ mb }: { mb: number | null | undefined }): JSX.Element {
  if (mb == null) return <span className="text-muted-foreground">—</span>
  if (Math.abs(mb) < 50) return <span className="text-muted-foreground">none</span>
  return <span className={mb > 0 ? 'text-foreground' : 'text-muted-foreground'}>{mb > 0 ? '+' : '−'}{size(Math.abs(mb))}</span>
}

/** Where the machine's disk goes: which agents and sessions hold it, and which of them grew. */
export function MachineDisk({ disk: d, frame }: {
  disk: MachineDiskOut | null
  frame: Pick<Parameters<typeof TimeChart>[0], 'startMs' | 'endMs' | 'sync' | 'onSelect'>
}): JSX.Element {
  const [allAgents, setAllAgents] = useState(false)
  const [allSessions, setAllSessions] = useState(false)
  const points = useMemo(() => (d?.points ?? []).map((p) => ({
    t: Date.parse(p.at), v: Object.fromEntries(p.mb.map((mb, i) => [String(i), mb])),
  })), [d?.points])
  const title = <h3 className="text-[13px] font-semibold text-foreground">What fills the disk</h3>
  if (!d) {
    return (
      <section aria-label="Disk" className="text-[12px]">
        {title}
        <p className="text-muted-foreground">Not measured in this range. A running machine measures it about every half hour.</p>
      </section>
    )
  }
  const agents = allAgents ? d.agents : d.agents.slice(0, AGENTS_SHOWN)
  const sessions = allSessions ? d.sessions : d.sessions.slice(0, SESSIONS_SHOWN)
  const rest: [string, number][] = [
    ['Shared by every agent', d.shared_mb], ...d.folders.map((f): [string, number] => [f.name, f.mb]),
    ...(d.other_runners_mb ? [['Other runners on this machine', d.other_runners_mb] as [string, number]] : []),
    ['Everything else', d.rest_mb],
  ]
  const since = d.compared_to ? `since ${momentLabel(Date.parse(d.compared_to))}` : null
  const more = (all: boolean, n: number, what: string, set: (v: boolean) => void): ReactNode => (
    <Button size="sm" variant="ghost" className="mt-1" onClick={() => set(!all)}>{all ? 'Show fewer' : `Show all ${n} ${what}`}</Button>
  )
  return (
    <section aria-label="Disk" className="space-y-3 text-[12px]">
      <div>
        {title}
        <p className="text-muted-foreground">
          Measured {relativeAge(d.measured_at, new Date(), { words: true })}{since && `; growth is ${since}`}.
          {d.partial && ' Not finished yet, so some folders are missing or too small; the next passes add them.'}
        </p>
      </div>
      {points.length > 1 && (
        <TimeChart {...frame} title="Disk, by agent" points={points} stepMs={d.step_seconds * 1000} height={130} format={size}
                   max={Math.max(1024, Math.ceil(most(d.points.flatMap((p) => p.mb)) * 1.1))}
                   series={d.lines.map((agent, i) => ({ key: String(i), label: agent, stroke: STROKES[i % STROKES.length] }))} />
      )}
      <div className="grid gap-x-8 gap-y-4 xl:grid-cols-2">
        <div className="min-w-0 overflow-x-auto">
          <table className="w-full min-w-[540px]" data-testid="disk-agents">
            <thead><Tr head="plain">
              <Th density="compact-gap">Agent</Th><Th density="compact-gap" align="right">Holds</Th>
              <Th density="compact-gap" align="right">Growth</Th><Th density="compact-gap" align="right">Sessions</Th><Th density="compact-gap" align="right">Tools and caches</Th>
              <Th density="compact-gap" align="right">Temporary files</Th>
              <Th density="compact" align="right">Other files</Th>
            </Tr></thead>
            <tbody>
              {agents.map((a) => (
                <Tr key={a.agent} rule="bottom">
                  <Td density="compact-gap">{a.agent || 'Agents you can’t see'}</Td>
                  <Td density="compact-gap" align="right" numeric nowrap>{size(a.mb)}</Td>
                  <Td density="compact-gap" align="right" numeric nowrap><Change mb={a.change_mb} /></Td>
                  <Td density="compact-gap" align="right" numeric nowrap>{size(a.sessions_mb)}</Td>
                  <Td density="compact-gap" align="right" numeric nowrap>{size(a.caches_mb)}</Td>
                  <Td density="compact-gap" align="right" numeric nowrap>{size(a.temp_mb ?? 0)}</Td>
                  <Td density="compact" align="right" numeric nowrap>{size(a.other_mb)}</Td>
                </Tr>
              ))}
              {rest.map(([name, mb]) => (
                <Tr key={name} rule="bottom">
                  <Td density="compact-gap" tone="secondary">{name}</Td>
                  <Td density="compact-gap" align="right" numeric nowrap>{size(mb)}</Td>
                  <Td density="compact" colSpan={5} />
                </Tr>
              ))}
              <Tr>
                <Td density="compact-gap" className="font-medium">In use</Td>
                <Td density="compact-gap" align="right" numeric nowrap className="font-medium">{size(d.used_mb)}</Td>
                <Td density="compact" colSpan={5} />
              </Tr>
            </tbody>
          </table>
          {d.agents.length > AGENTS_SHOWN && more(allAgents, d.agents.length, 'agents', setAllAgents)}
        </div>
        <div className="min-w-0 overflow-x-auto">
          <table className="w-full min-w-[340px]" data-testid="disk-sessions">
            <thead><Tr head="plain">
              <Th density="compact-gap">Largest sessions, of {d.session_count}</Th><Th density="compact-gap">Agent</Th>
              <Th density="compact-gap" align="right">Holds</Th><Th density="compact" align="right">Growth</Th>
            </Tr></thead>
            <tbody>
              {sessions.map((s, i) => (
                <Tr key={s.session_id ?? `private-${i}`} rule="bottom-last">
                  <Td density="compact-gap" className="max-w-36 truncate sm:max-w-72">
                    {s.session_id
                      ? <Link to={scopedPath(s.workspace ?? '', `/sessions/${s.session_id}`)} className="text-primary hover:underline">{s.title || 'Untitled session'}</Link>
                      : <span className="text-muted-foreground">Private</span>}
                  </Td>
                  <Td density="compact-gap">{s.agent || '—'}</Td>
                  <Td density="compact-gap" align="right" numeric nowrap>{size(s.mb)}</Td>
                  <Td density="compact" align="right" numeric nowrap><Change mb={s.change_mb} /></Td>
                </Tr>
              ))}
            </tbody>
          </table>
          {d.sessions.length > SESSIONS_SHOWN && more(allSessions, d.sessions.length, 'of these', setAllSessions)}
        </div>
      </div>
    </section>
  )
}

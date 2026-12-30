import { useEffect, useMemo, useRef, useState, type JSX, type ReactNode } from 'react'
import { Link, useParams } from 'react-router-dom'
import { StatusBadge, Loading } from 'canopy-ui/ui'

import { BackLink } from '@/components/BackLink'
import { getSoleHoldings, type SoleHoldings } from '@/api/harness'
import { getMachine, type MachineDetailOut, type MachineTurnOut } from '@/api/machines'
import { ApiError } from '@/api/problem'
import { Td, Th, Tr } from '@/components/DataTable'
import { SoleHoldingsList } from '@/components/supervisor/SoleHoldingsList'
import { TimeChart } from '@/components/timeChart/TimeChart'
import { createChartSync, type TimeSelection } from '@/components/timeChart/timeRangeSelection'
import { momentLabel } from '@/components/timeChart/timeScale'
import { usePolled } from '@/hooks/usePolled'
import { runnerHref, scopedPath } from '@/lib/scopedLinks'
import { statusWord } from '@/lib/statusWords'
import { HealthViews } from '../HealthViews'
import { MachineDisk } from './MachineDisk'
import { MachineRangeBar, useMachineRange } from './MachineRangeBar'
import { TurnLanes } from './TurnLanes'
import { chartPoints, DISK_FLOOR_MB, machineState, memoryTop, memoryUse, MEMORY_FLOOR_MB, MEMORY_LINES, most, peakOf, percent, recorded, size } from './machineWords'

/** One cloud machine over time, and under the same clock the turns that ran on it: choose
 *  one to see what it held and open its session. */
export function MachinePage(): JSX.Element {
  const { workspace = '', key = '' } = useParams()
  const { range, key: rangeKey, zoom, search } = useMachineRange()
  const { data, error } = usePolled(() => getMachine(workspace, key, range),
    { ms: range.until ? null : 60_000, deps: [workspace, key, rangeKey] })
  return (
    <div>
      <HealthViews title="Machines" />
      <p className="mb-3 text-[12px]">
        <BackLink to={`${scopedPath(workspace, '/machines')}${search}`}>All machines</BackLink>
      </p>
      <MachineRangeBar />
      {data ? <Machine d={data} onZoom={zoom} />
        : error ? (
          <p className="text-[13px] text-destructive">
            {error instanceof ApiError && error.status === 404 ? 'No machine you can see has this name.' : error.message}
          </p>
        ) : <Loading />}
    </div>
  )
}

function Machine({ d, onZoom }: { d: MachineDetailOut; onZoom: (s: TimeSelection) => void }): JSX.Element {
  const m = d.machine
  const [sync] = useState(createChartSync)
  const [chosen, setChosen] = useState<string | null>(null)
  const points = useMemo(() => chartPoints(m.points), [m.points])
  const state = machineState(m)
  const total = most(m.points.map((p) => p.mem_total_mb))
  const disk = most(m.points.map((p) => p.disk_total_mb))
  const cap = most(m.points.map((p) => p.turn_cap))
  const waits = most(m.points.flatMap((p) => [p.cpu_wait_pct, p.memory_wait_pct, p.io_wait_pct]))
  const blocked = m.points.reduce((n, p) => n + p.blocked_minutes, 0)
  const frame = {
    points, startMs: Date.parse(d.since), endMs: Date.parse(d.until), stepMs: d.step_seconds * 1000, sync, onSelect: onZoom,
  }
  const turn = d.turns.find((t) => t.id === chosen)
  return (
    <div className="space-y-5">
      <header>
        <h2 className="flex flex-wrap items-center gap-2 text-base font-semibold text-foreground">
          {m.name} <StatusBadge tone={state.tone} dot>{state.text}</StatusBadge>
        </h2>
        <ul className="mt-1 space-y-0.5 text-[12px] text-muted-foreground">
          {m.runners.map((r) => (
            <li key={r.id}>
              <Link to={runnerHref(r)} className="text-primary hover:underline">{r.name}</Link>
              {r.workspace && ` in ${r.workspace}`}
            </li>
          ))}
          <li>Recorded {recorded(m)}{blocked > 0 && `; not asking for new work in ${blocked} of those minutes`}.</li>
        </ul>
      </header>

      <OnlyHere runnerIds={m.runners.filter((r) => r.status !== 'retired').map((r) => r.id)} />

      {points.length === 0
        ? <p className="text-[13px] text-muted-foreground">Nothing was recorded on this machine in this range.</p>
        : (
          <div className="space-y-3">
            <TimeChart {...frame} title="Memory" height={170} max={memoryTop(m.points)} format={size}
                       summary={`least free ${size(m.lowest_available_mb)}`}
                       limit={{ value: total - MEMORY_FLOOR_MB, label: 'no new runs above this' }}
                       marks={m.points.filter((p) => p.oom_kills).map((p) => ({ t: Date.parse(p.at), label: `${p.oom_kills} killed` }))}
                       series={MEMORY_LINES} />
            <TimeChart {...frame} title="Processor" height={100} max={100} format={percent}
                       series={[{ key: 'cpu_pct', label: 'busy', stroke: 'stroke-info', fill: 'fill-info' }]} />
            <TimeChart {...frame} title="Waiting for" height={100} max={Math.max(10, Math.ceil(waits / 10) * 10)} format={percent}
                       summary="share of time something had to wait"
                       series={[
                         { key: 'cpu_wait', label: 'processor', stroke: 'stroke-info' },
                         { key: 'memory_wait', label: 'memory', stroke: 'stroke-primary' },
                         { key: 'io_wait', label: 'disk', stroke: 'stroke-special' },
                       ]} />
            <TimeChart {...frame} title="Disk" height={90} max={disk} format={size}
                       limit={{ value: disk - DISK_FLOOR_MB, label: 'no new runs above this' }}
                       series={[{ key: 'disk_used_mb', label: 'used', stroke: 'stroke-info', fill: 'fill-info' }]} />
            <TimeChart {...frame} title="Runs at once" height={90} max={Math.max(cap, most(m.points.map((p) => p.turns)), 1)}
                       format={(n) => String(Math.round(n * 10) / 10)}
                       series={[{ key: 'turns', label: 'running', stroke: 'stroke-info', fill: 'fill-info' }]} />
          </div>
        )}

      <MachineDisk disk={d.disk ?? null} frame={frame} />

      <section aria-label="Runs">
        <h3 className="text-[13px] font-semibold text-foreground">What ran</h3>
        <p className="mb-2 text-[12px] text-muted-foreground">
          One bar per run, stronger in colour the more memory it took. Choose one to see it and open its session.
          {d.turns_cut && ` Only the newest ${d.turns.length} of ${m.turns} runs are listed.`}
        </p>
        <TurnLanes turns={d.turns} startMs={frame.startMs} endMs={frame.endMs} sync={sync} chosen={chosen} onChoose={setChosen} />
        {turn && <TurnFacts turn={turn} frame={frame} />}
        <TurnsTable turns={d.turns} chosen={chosen} onChoose={setChosen} />
      </section>

      {d.outside_turns.length > 0 && (
        <section aria-label="Outside runs" className="text-[12px]">
          <h3 className="text-[13px] font-semibold text-foreground">Running now, outside any run</h3>
          <p className="text-muted-foreground">The runner itself, and anything a finished run left behind.</p>
          <p className="mt-1 tabular-nums text-foreground">{d.outside_turns.map((p) => `${p.name} ${size(p.mb)}`).join(' · ')}</p>
        </section>
      )}
    </div>
  )
}

/** What nobody could open once this machine is gone, for whoever administers one of its
 *  runners. Says nothing when that is nothing, or the reader may not ask. */
function OnlyHere({ runnerIds }: { runnerIds: readonly string[] }): JSX.Element | null {
  const [lost, setLost] = useState<SoleHoldings | null>(null)
  const ids = runnerIds.join(' ')
  useEffect(() => {
    let live = true
    setLost(null)
    void (async () => {
      // One answer covers the whole machine; the first runner the reader administers gives it.
      for (const id of ids.split(' ').filter(Boolean)) {
        const said = await getSoleHoldings(id).catch(() => null)
        if (!live) return
        if (said) return setLost(said)
      }
    })()
    return () => { live = false }
  }, [ids])
  if (!lost || (!lost.holdings?.length && !lost.hidden)) return null
  return (
    <section aria-label="Only this machine can open">
      <h3 className="text-[13px] font-semibold text-foreground">Only this machine can open</h3>
      <p className="mb-1 text-[12px] text-muted-foreground">
        These are lost if it is retired or deleted: no other running machine and no person has a copy that can be passed on.
      </p>
      <SoleHoldingsList lost={lost} />
    </section>
  )
}

/** Node names its main thread, and so its process, "MainThread"; runners before December 2026 sent that. */
const programs = (t: MachineTurnOut) => (memoryUse(t).top ?? []).map((p) => (p.name === 'MainThread' ? { ...p, name: 'node' } : p))

/** The turn's name, linking to its session when the viewer may read it. */
function TurnName({ turn }: { turn: MachineTurnOut }): JSX.Element {
  if (!turn.session_id) return <span className="text-muted-foreground">{turn.content_hidden ? 'Private' : 'No session'}</span>
  return (
    <Link to={scopedPath(turn.session_workspace, `/sessions/${turn.session_id}`)} className="text-primary hover:underline">
      {turn.title || 'Untitled session'}
    </Link>
  )
}

function lasted(t: MachineTurnOut): string {
  const min = Math.round(((t.finished_at ? Date.parse(t.finished_at) : Date.now()) - Date.parse(t.started_at)) / 60_000)
  return min < 1 ? 'under 1 min' : min < 120 ? `${min} min` : `${(min / 60).toFixed(1)} h`
}

function TurnFacts({ turn, frame }: {
  turn: MachineTurnOut
  frame: Pick<Parameters<typeof TimeChart>[0], 'startMs' | 'endMs' | 'stepMs' | 'sync' | 'onSelect'>
}): JSX.Element {
  const points = turn.memory.map(([t, mb]) => ({ t: t * 1000, v: { mb } }))
  const top = programs(turn)
  const servers = memoryUse(turn).servers ?? []
  const unused = servers.filter((s) => !s.calls)
  const used = servers.filter((s) => s.calls)
  // The row that was chosen can be far below this.
  const box = useRef<HTMLDivElement>(null)
  useEffect(() => { box.current?.scrollIntoView?.({ block: 'nearest', behavior: 'smooth' }) }, [turn.id])
  // Its own time, not the page's: a few minutes in a day would be a sliver.
  const startMs = Math.max(frame.startMs, Date.parse(turn.started_at))
  const endMs = Math.max(startMs + frame.stepMs, Math.min(frame.endMs, turn.finished_at ? Date.parse(turn.finished_at) : frame.endMs))
  const fact = (label: string, value: ReactNode) => (
    <div><dt className="text-[11px] text-muted-foreground">{label}</dt><dd className="tabular-nums text-foreground">{value}</dd></div>
  )
  return (
    <div ref={box} className="my-3 scroll-my-4 rounded-lg border border-border bg-card p-3 text-[12px]" data-testid="turn-facts">
      <div className="mb-2 flex flex-wrap items-baseline justify-between gap-2">
        <span className="font-medium text-foreground">{turn.agent || 'No agent'}: <TurnName turn={turn} /></span>
        <span className="text-muted-foreground">{momentLabel(Date.parse(turn.started_at))}, {lasted(turn)}, {statusWord('run', turn.status).label.toLowerCase()}</span>
      </div>
      <dl className="mb-2 flex flex-wrap gap-x-6 gap-y-1">
        {fact('Highest', size(peakOf(turn) || null))}
        {fact('Average', size(memoryUse(turn).average_mb))}
        {fact('Processes then', memoryUse(turn).processes_at_peak ?? '—')}
        {fact('Largest programs then', top.length ? top.map((p) => `${p.name} ${size(p.mb)}`).join(' · ')
          : turn.finished_at ? 'not measured' : 'known when it ends')}
        {used.length > 0 && fact('Plugin servers it used', used.map((s) => `${s.name} ${size(s.mb)}`).join(' · '))}
        {unused.length > 0 && fact('Started but never used',
          <span title={unused.map((s) => `${s.plugin}: ${s.name} ${size(s.mb)}`).join('\n')}>
            {unused.length} plugin {unused.length === 1 ? 'server' : 'servers'}, {size(unused.reduce((n, s) => n + s.mb, 0))}
          </span>)}
      </dl>
      {points.length > 0
        ? <TimeChart {...frame} startMs={startMs} endMs={endMs} title="This run’s memory" points={points} height={100} format={size}
                     max={Math.ceil(most(points.map((p) => p.v.mb)) / 512) * 512}
                     series={[{ key: 'mb', label: 'held', stroke: 'stroke-info', fill: 'fill-info' }]} />
        : <p className="text-muted-foreground">
            {frame.endMs - frame.startMs > 2 * 86_400_000 ? 'Choose a range of two days or less to see its memory over time.'
              : 'It has no minute-by-minute record: it was shorter than a minute, or ran before this was recorded.'}
          </p>}
    </div>
  )
}

function TurnsTable({ turns, chosen, onChoose }: {
  turns: readonly MachineTurnOut[]
  chosen: string | null
  onChoose: (id: string | null) => void
}): JSX.Element {
  const [byMemory, setByMemory] = useState(true)
  const rows = byMemory ? [...turns].sort((a, b) => peakOf(b) - peakOf(a)) : turns
  if (!turns.length) return <p className="mt-2 text-[12px] text-muted-foreground">Nothing ran here in this range.</p>
  const head = (label: string, on: boolean, set: () => void) => (
    <button type="button" onClick={set} aria-pressed={on} className={on ? 'text-foreground underline' : 'hover:underline'}>{label}</button>
  )
  return (
    <div className="mt-3 max-h-[28rem] overflow-auto">
      <table className="w-full min-w-[720px] text-[12px]" data-testid="machine-turns">
        <thead><Tr head="plain">
          <Th density="compact-gap">{head('Started', !byMemory, () => setByMemory(false))}</Th>
          <Th density="compact-gap">Agent</Th><Th density="compact-gap">Session</Th>
          <Th density="compact-gap" align="right">Lasted</Th>
          <Th density="compact-gap" align="right">{head('Highest memory', byMemory, () => setByMemory(true))}</Th>
          <Th density="compact-gap">Largest program</Th><Th density="compact">Ended</Th>
        </Tr></thead>
        <tbody>
          {rows.map((t) => (
            <Tr key={t.id} rule="bottom-last" className={`cursor-pointer ${t.id === chosen ? 'bg-muted' : 'hover:bg-muted/50'}`}
                onClick={(e) => { if (!(e.target as Element).closest('a, button')) onChoose(t.id === chosen ? null : t.id) }}>
              <Td density="compact-gap" numeric nowrap>
                <button type="button" className="hover:underline" onClick={() => onChoose(t.id === chosen ? null : t.id)}>
                  {momentLabel(Date.parse(t.started_at))}
                </button>
              </Td>
              <Td density="compact-gap">{t.agent || '—'}</Td>
              <Td density="compact-gap" className="max-w-80 truncate"><TurnName turn={t} /></Td>
              <Td density="compact-gap" align="right" numeric nowrap>{lasted(t)}</Td>
              <Td density="compact-gap" align="right" numeric nowrap>{size(peakOf(t) || null)}</Td>
              <Td density="compact-gap" nowrap>{programs(t)[0] ? `${programs(t)[0].name} ${size(programs(t)[0].mb)}` : '—'}</Td>
              <Td density="compact">{t.finished_at ? statusWord('run', t.status).label : 'Still running'}</Td>
            </Tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

import { useMemo, useState, type JSX } from 'react'
import { Link, useParams, useSearchParams } from 'react-router-dom'
import { Button, Segmented, StatusBadge, Loading } from 'canopy-ui/ui'

import { listMachines, type MachineFleetOut, type MachineOut } from '@/api/machines'
import { listInstalledApps } from '@/api/workspaceApps'
import { Td, Th, Tr } from '@/components/DataTable'
import { TimeChart, type ChartSeries } from '@/components/timeChart/TimeChart'
import { createChartSync, type TimeSelection } from '@/components/timeChart/timeRangeSelection'
import { usePolled } from '@/hooks/usePolled'
import { relativeAge } from '@/lib/relativeAge'
import { scopedPath } from '@/lib/scopedLinks'
import { HealthViews } from '../HealthViews'
import { MachineRangeBar, useMachineRange } from './MachineRangeBar'
import { chartPoints, isGone, machineState, MEMORY_LINES, memoryTop, most, percent, PROCESSOR_LINES, recorded, size } from './machineWords'

// THE CLOUD MACHINES: each one now, and over time, on the same axes so they compare.
// Drawn from the minute samples every cloud runner sends (`GET /api/harness/machines/`).
// People's own computers are not measured.

export function MachinesPage(): JSX.Element {
  const { workspace = '' } = useParams()
  const { range, key, zoom, search } = useMachineRange()
  const { data, error } = usePolled(() => listMachines(workspace, range),
    { ms: range.until ? null : 60_000, deps: [workspace, key] })
  return (
    <div>
      <HealthViews title="Machines" />
      <MachineRangeBar />
      <CostLink workspace={workspace} />
      {data ? <Fleet fleet={data} workspace={workspace} search={search} onZoom={zoom} />
        : error ? <p className="text-[13px] text-destructive">{error.message}</p>
          : <Loading />}
    </div>
  )
}

/** The workspace app with the AWS bill, the machines in it. */
const COST_APP = 'aws-billing'

/** To the AWS bill, in a workspace that has that app and for a reader who is shown it. */
function CostLink({ workspace }: { workspace: string }): JSX.Element | null {
  const { data } = usePolled(() => listInstalledApps(workspace), { ms: null, deps: [workspace] })
  if (!data?.some((a) => a.key === COST_APP && a.enabled)) return null
  return (
    <p className="mb-4 text-[13px]">
      <Link to={scopedPath(workspace, `/apps/${COST_APP}`)} className="text-primary hover:underline">See the AWS bill</Link>
    </p>
  )
}

type Metric = 'memory' | 'cpu' | 'turns' | 'disk'
const METRICS: { value: Metric; label: string }[] = [
  { value: 'memory', label: 'Memory' }, { value: 'cpu', label: 'Processor' },
  { value: 'turns', label: 'Runs' }, { value: 'disk', label: 'Disk' },
]
const LINES: Record<Metric, { series: ChartSeries[]; format: (n: number) => string }> = {
  memory: { format: size, series: MEMORY_LINES },
  cpu: { format: percent, series: PROCESSOR_LINES },
  turns: { format: (n) => String(Math.round(n * 10) / 10), series: [{ key: 'turns', label: 'at once', stroke: 'stroke-info', fill: 'fill-info' }] },
  disk: { format: size, series: [{ key: 'disk_used_mb', label: 'used', stroke: 'stroke-info', fill: 'fill-info' }] },
}

/** One scale for every machine, so a taller line is a busier machine. */
function axisTop(metric: Metric, machines: readonly MachineOut[]): number {
  if (metric === 'cpu') return 100
  const points = machines.flatMap((m) => m.points)
  if (metric === 'memory') return memoryTop(points)
  if (metric === 'disk') return most(points.map((p) => p.disk_total_mb))
  return most(points.map((p) => p.turn_cap ?? p.turns))
}

function Fleet({ fleet, workspace, search, onZoom }: {
  fleet: MachineFleetOut
  workspace: string
  search: string
  onZoom: (s: TimeSelection) => void
}): JSX.Element {
  const [metric, setMetric] = useState<Metric>('memory')
  const [sync] = useState(createChartSync)
  // Kept in the address, like the range, so a view can be sent to someone.
  const [params, setParams] = useSearchParams()
  const showGone = params.has('gone')
  const gone = fleet.machines.filter(isGone).length
  const machines = useMemo(() => (showGone ? fleet.machines : fleet.machines.filter((m) => !isGone(m))), [fleet.machines, showGone])
  const drawn = useMemo(() => machines.filter((m) => m.points.length)
    .map((m) => ({ m, points: chartPoints(m.points) })), [machines])
  if (!fleet.machines.length) return <p className="text-[13px] text-muted-foreground">No cloud machine serves this workspace.</p>
  const to = (m: MachineOut) => `${scopedPath(workspace, `/machines/${m.key}`)}${search}`
  const start = Date.parse(fleet.since), end = Date.parse(fleet.until)
  return (
    <div className="space-y-6">
      <section aria-label="Now" className="overflow-x-auto">
        <table className="w-full min-w-[860px] text-[12px]" data-testid="machines">
          <thead><Tr head="plain">
            <Th density="cozy-gap">Machine</Th><Th density="cozy-gap">Now</Th>
            <Th density="cozy-gap" align="right">Memory used</Th><Th density="cozy-gap" align="right">Least free</Th>
            <Th density="cozy-gap" align="right">Processor</Th><Th density="cozy-gap" align="right">Runs now</Th>
            <Th density="cozy-gap" align="right">Disk free</Th><Th density="cozy-gap" align="right">Runs in range</Th>
            <Th density="cozy-gap" align="right">Killed, out of memory</Th><Th density="cozy">Recorded</Th>
          </Tr></thead>
          <tbody>
            {machines.map((m) => {
              const state = machineState(m)
              return (
                <Tr key={m.key} rule="bottom-last">
                  <Td density="cozy-gap" nowrap>
                    <Link to={to(m)} className="font-medium text-primary hover:underline">{m.name}</Link>
                    <span className="block text-[11px] text-muted-foreground">
                      {m.runners.map((r) => r.workspace).filter((w, i, all) => w && all.indexOf(w) === i).join(', ')}
                      {m.cpus ? ` · ${m.cpus} cores` : ''}
                    </span>
                  </Td>
                  <Td density="cozy-gap"><StatusBadge tone={state.tone} dot>{state.text}</StatusBadge></Td>
                  <Td density="cozy-gap" align="right" numeric nowrap>{m.now ? `${size(m.now.mem_used_mb)} of ${size(m.now.mem_total_mb)}` : '—'}</Td>
                  <Td density="cozy-gap" align="right" numeric nowrap>{size(m.lowest_available_mb)}</Td>
                  <Td density="cozy-gap" align="right" numeric nowrap>
                    {percent(m.now?.cpu_pct)}
                    {(m.now?.cpu_wait_pct ?? 0) >= 10 && <span className="block text-[11px] text-warning">work waited {percent(m.now?.cpu_wait_pct)}</span>}
                  </Td>
                  <Td density="cozy-gap" align="right" numeric nowrap>{m.now ? `${m.now.turns} of ${m.now.turn_cap ?? '—'}` : '—'}</Td>
                  <Td density="cozy-gap" align="right" numeric nowrap>
                    {size(m.now?.disk_free_mb)}
                    {(m.disk_largest ?? []).length > 0 && (
                      <span className="block text-[11px] text-muted-foreground" title="The agents that hold the most of it">
                        most: {m.disk_largest!.slice(0, 2).map((a) => `${a.name} ${size(a.mb)}`).join(', ')}
                      </span>
                    )}
                  </Td>
                  <Td density="cozy-gap" align="right" numeric>{m.turns}</Td>
                  <Td density="cozy-gap" align="right" numeric>{m.first_sample_at ? m.oom_kills : '—'}</Td>
                  <Td density="cozy" tone="secondary" nowrap>{recorded(m)}</Td>
                </Tr>
              )
            })}
          </tbody>
        </table>
        {!machines.length && <p className="mt-2 text-[12px] text-muted-foreground">No machine is here now.</p>}
        {gone > 0 && (
          <Button size="sm" variant="ghost" className="mt-2"
                  onClick={() => setParams((p) => { if (showGone) p.delete('gone'); else p.set('gone', '1'); return p }, { replace: true })}>
            {showGone ? 'Hide' : 'Show'} {gone} deleted {gone === 1 ? 'machine' : 'machines'}
          </Button>
        )}
      </section>

      <section aria-label="Over time">
        <div className="mb-2 flex flex-wrap items-center justify-between gap-2">
          <h2 className="text-[13px] font-semibold text-foreground">Over time</h2>
          <Segmented label="What to draw" value={metric} options={METRICS} onChange={setMetric} />
        </div>
        {!drawn.length && <p className="text-[12px] text-muted-foreground">No machine has recorded anything in this range.</p>}
        <div className="grid gap-x-6 gap-y-4 lg:grid-cols-2">
          {drawn.map(({ m, points }) => (
            <TimeChart key={m.key} title={m.name} points={points} startMs={start} endMs={end} stepMs={fleet.step_seconds * 1000}
                       max={axisTop(metric, machines)} sync={sync} onSelect={onZoom} height={110}
                       marks={m.points.filter((p) => p.oom_kills).map((p) => ({ t: Date.parse(p.at), label: 'killed' }))}
                       {...LINES[metric]} />
          ))}
        </div>
      </section>

      <Agents fleet={fleet} />
      <PluginServers servers={fleet.servers} />
      <p className="text-[12px] text-muted-foreground">
        Each cloud machine records itself once a minute; a line stops where a machine was off or sent nothing.
        History is kept {fleet.keep_days} days. {firstWords(fleet.machines)}
      </p>
    </div>
  )
}

function firstWords(machines: readonly MachineOut[]): string {
  const first = machines.map((m) => m.first_sample_at).filter((a): a is string => !!a).sort()[0]
  return first ? `The oldest sample here is from ${relativeAge(first, new Date(), { words: true })}.` : ''
}

/** What each agent's turns really hold, which is what a limit per turn should be set from. */
function Agents({ fleet }: { fleet: MachineFleetOut }): JSX.Element {
  return (
    <section aria-label="Memory by agent" className="overflow-x-auto">
      <h2 className="text-[13px] font-semibold text-foreground">Memory a run takes, by agent</h2>
      <p className="mb-2 text-[12px] text-muted-foreground">
        Each run’s highest moment, counting everything it started. “Measured” is how many of the runs reported it.
      </p>
      {fleet.agents.length === 0 ? <p className="text-[12px] text-muted-foreground">Nothing ran in this range.</p> : (
        <div className="overflow-x-auto">
          <table className="w-full max-w-3xl text-[12px]" data-testid="machine-agents">
            <thead><Tr head="plain">
              <Th density="compact-gap">Agent</Th><Th density="compact-gap" align="right">Runs</Th>
              <Th density="compact-gap" align="right">Measured</Th><Th density="compact-gap" align="right">Half stay under</Th>
              <Th density="compact-gap" align="right">9 in 10 stay under</Th><Th density="compact" align="right">Largest</Th>
            </Tr></thead>
            <tbody>
              {fleet.agents.map((a) => (
                <Tr key={a.agent} rule="bottom-last">
                  <Td density="compact-gap">{a.agent || 'No agent'}</Td>
                  <Td density="compact-gap" align="right" numeric>{a.turns}</Td>
                  <Td density="compact-gap" align="right" numeric>{a.measured}</Td>
                  <Td density="compact-gap" align="right" numeric>{size(a.median_peak_mb)}</Td>
                  <Td density="compact-gap" align="right" numeric>{size(a.p90_peak_mb)}</Td>
                  <Td density="compact" align="right" numeric>{size(a.max_peak_mb)}</Td>
                </Tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  )
}

/** What plugins start with every run, against how many of the runs called it. */
function PluginServers({ servers: s }: { servers: MachineFleetOut['servers'] }): JSX.Element | null {
  if (!s.turns) return null
  return (
    <section aria-label="Plugin servers" className="overflow-x-auto">
      <h2 className="text-[13px] font-semibold text-foreground">Servers that plugins start with a run</h2>
      <p className="mb-2 text-[12px] text-muted-foreground">
        Over {s.turns} runs that recorded it. A typical run holds {size(s.median_unused_mb)} for servers it never calls.
      </p>
      {s.servers.length > 0 && (
        <div className="overflow-x-auto">
          <table className="w-full max-w-3xl text-[12px]" data-testid="plugin-servers">
            <thead><Tr head="plain">
              <Th density="compact-gap">Plugin</Th><Th density="compact-gap">Server</Th>
              <Th density="compact-gap" align="right">Runs that started it</Th>
              <Th density="compact-gap" align="right">Runs that used it</Th>
              <Th density="compact" align="right">Typical memory</Th>
            </Tr></thead>
            <tbody>
              {s.servers.map((v) => (
                <Tr key={`${v.plugin}/${v.name}`} rule="bottom-last">
                  <Td density="compact-gap">{v.plugin}</Td><Td density="compact-gap">{v.name}</Td>
                  <Td density="compact-gap" align="right" numeric>{v.started}</Td>
                  <Td density="compact-gap" align="right" numeric>{v.used}</Td>
                  <Td density="compact" align="right" numeric>{size(v.median_mb)}</Td>
                </Tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
    </section>
  )
}

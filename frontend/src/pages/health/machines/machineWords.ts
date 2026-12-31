import type { MachineOut, MachinePointOut, MachineRange, MachineTurnOut } from '@/api/machines'
import type { ChartPoint, ChartSeries } from '@/components/timeChart/TimeChart'

/** What the box itself wants free before it takes a turn (`cloud_runner.claim_gate`): for memory,
 *  the turn's own 1 GB and 1 GB beside it. */
export const MEMORY_FLOOR_MB = 2048
export const DISK_FLOOR_MB = 2048

export const RANGES = [
  { value: '1', label: '1 hour' }, { value: '6', label: '6 hours' }, { value: '24', label: '24 hours' },
  { value: '168', label: '7 days' }, { value: '720', label: '30 days' },
] as const

/** The range in the address: `?hours=6&until=<iso>`; nothing is the last 24 hours. */
export function rangeOf(params: URLSearchParams): MachineRange {
  const hours = Number(params.get('hours'))
  const until = params.get('until')
  return {
    hours: hours > 0 && hours <= 720 ? hours : 24,
    until: until && !Number.isNaN(Date.parse(until)) ? until : null,
  }
}

export function size(mb: number | null | undefined): string {
  if (mb == null) return '—'
  return mb < 1000 ? `${Math.round(mb)} MB` : `${(mb / 1024).toFixed(mb < 100 * 1024 ? 1 : 0)} GB`
}

export const percent = (n: number | null | undefined): string => (n == null ? '—' : `${Math.round(n)}%`)

const WHY: Record<string, string> = {
  setup: 'setting up', turn_cap: 'at its limit of runs', memory: 'low on memory', disk: 'low on disk',
  token_refused: 'its login was refused', data_mode: 'its data mode is not known',
}

/** A fleet's machine with under 10% of its disk free (`capacity.LOW_DISK`). */
const LOW_DISK: Record<string, string> = {
  held: 'disk nearly full: new chats go to other machines', only: 'disk nearly full: takes new chats, no other machine can',
}

/** Deleted: it only has a history now. */
export const isGone = (m: MachineOut): boolean => m.runners.every((r) => r.status === 'retired')

/** What the machine is doing now, in a few words. */
export function machineState(m: MachineOut): { text: string; tone: 'success' | 'warning' | 'destructive' | 'neutral' } {
  const states = m.runners.map((r) => r.status)
  if (isGone(m)) return { text: 'gone', tone: 'neutral' }
  if (m.state === 'spare') return { text: 'spare, stopped', tone: 'neutral' }
  if (m.state === 'starting') return { text: 'starting', tone: 'neutral' }
  if (!states.some((s) => s === 'online' || s === 'paused' || s === 'degraded')) return { text: 'not answering', tone: 'destructive' }
  if (m.not_claiming.length) return { text: `full: ${m.not_claiming.map((r) => WHY[r] ?? r).join(', ')}`, tone: 'warning' }
  if (m.low_disk) return { text: LOW_DISK[m.low_disk] ?? LOW_DISK.held, tone: 'warning' }
  if (states.includes('degraded')) return { text: 'degraded', tone: 'warning' }
  if (states.every((s) => s === 'paused' || s === 'retired')) return { text: 'paused', tone: 'neutral' }
  return { text: 'taking work', tone: 'success' }
}

/** How much of the range was recorded, e.g. "98% of 24 h". */
export function recorded(m: MachineOut): string {
  if (!m.first_sample_at) return 'nothing yet'
  if (!m.expected_minutes) return `${m.recorded_minutes} min`
  const share = Math.floor(100 * m.recorded_minutes / m.expected_minutes)
  const span = m.expected_minutes < 120 ? `${m.expected_minutes} min` : `${Math.round(m.expected_minutes / 60)} h`
  return `${share}% of ${span}`
}

/**
 * The memory lines. Not a stack: what the runs hold counts their swapped-out part, which the
 * machine's own "in use" does not, so the runs can hold more than is in use.
 */
export const MEMORY_LINES: ChartSeries[] = [
  { key: 'mem_used_mb', label: 'in use', stroke: 'stroke-muted-foreground', fill: 'fill-muted-foreground' },
  { key: 'turns_mb', label: 'held by runs, swap included', stroke: 'stroke-info' },
  { key: 'swap_used_mb', label: 'swapped out', stroke: 'stroke-special' },
]

/** The top of a memory chart: the machine's memory, or more when the runs hold more. */
export const memoryTop = (points: readonly MachinePointOut[]): number =>
  Math.max(most(points.map((p) => p.mem_total_mb)), most(points.map((p) => p.turns_mb)), most(points.map((p) => p.swap_used_mb)))

/** A machine's history as chart points. */
export function chartPoints(points: readonly MachinePointOut[]): ChartPoint[] {
  return points.map((p) => ({
    t: Date.parse(p.at),
    v: {
      turns_mb: p.turns_mb,
      mem_used_mb: p.mem_used_mb, swap_used_mb: p.swap_used_mb, cpu_pct: p.cpu_pct, turns: p.turns,
      cpu_wait: p.cpu_wait_pct, memory_wait: p.memory_wait_pct, io_wait: p.io_wait_pct,
      disk_used_mb: p.disk_total_mb == null || p.disk_free_mb == null ? null : p.disk_total_mb - p.disk_free_mb,
    },
  }))
}

export const most = (values: readonly (number | null | undefined)[]): number =>
  values.reduce<number>((m, v) => Math.max(m, v ?? 0), 0)

/** Bars in as few rows as hold them without overlap, first come first placed. */
export function lanes<T extends { from: number; to: number }>(bars: readonly T[]): T[][] {
  const rows: T[][] = []
  for (const b of [...bars].sort((a, z) => a.from - z.from)) {
    const row = rows.find((r) => r[r.length - 1].to <= b.from)
    if (row) row.push(b)
    else rows.push([b])
  }
  return rows
}

/** How busy the processor was, and the most of the time something had to wait for it. A machine
 *  near 100% with nothing waiting is well used; one where work waits is too small for its runs. */
export const PROCESSOR_LINES: ChartSeries[] = [
  { key: 'cpu_pct', label: 'busy', stroke: 'stroke-info', fill: 'fill-info' },
  { key: 'cpu_wait', label: 'time work waited for it', stroke: 'stroke-special' },
]

/** What a runner reports of a turn at its end (`harness/memory_use.py`), typed. */
export const memoryUse = (t: MachineTurnOut) => t.memory_use as {
  peak_mb?: number; average_mb?: number; processes_at_peak?: number; top?: { name: string; mb: number }[]
  servers?: { plugin: string; name: string; mb: number; calls: number }[]
}

/** The most a turn held: as reported at its end, else (still running) as sampled so far. */
export const peakOf = (t: MachineTurnOut): number => memoryUse(t).peak_mb || most(t.memory.map(([, mb]) => mb))

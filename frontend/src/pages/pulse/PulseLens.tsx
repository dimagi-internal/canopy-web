import type { JSX, ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { toneText } from 'canopy-ui/lib'

import type { PulseLensOut, PulseMeasureOut, PulseWeekOut } from '@/api/pulse'
import { Td, Th } from '@/components/DataTable'
import { scopedPath } from '@/lib/scopedLinks'
import { changeTone, formatChange, formatValue, headline, headlineIndex, weekLabel } from './pulseMath'

/** How many headline cards a lens shows at most; the server marks which measures they are. */
const HEADLINES = 3
/** On a phone the table keeps the newest weeks only; the rest come back from `md` up. */
const WEEKS_ON_A_PHONE = 3

/** One lens: its question, its headline measures as cards, then every measure week by week. */
export function PulseLens({ lens, weeks, workspace }: {
  lens: PulseLensOut; weeks: readonly PulseWeekOut[]
  /** Where a measure's `href` points (`/w/<workspace>/<href>`); unset on a page that spans workspaces. */
  workspace?: string
}): JSX.Element {
  const at = headlineIndex(weeks)
  const marked = lens.measures.filter((m) => m.headline)
  const heads = (marked.length ? marked : lens.measures).slice(0, HEADLINES)
  return (
    <section aria-label={lens.label} className="space-y-3" data-testid={`pulse-lens-${lens.key}`}>
      <header>
        <h2 className="text-[14px] font-semibold text-foreground">{lens.label}</h2>
        <p className="text-[12px] text-muted-foreground">{lens.question}</p>
      </header>
      <div className="grid gap-2 sm:grid-cols-3">
        {heads.map((m) => <Headline key={m.key} m={m} at={at} week={weeks[at]} workspace={workspace} />)}
      </div>
      <MeasureTable measures={lens.measures} weeks={weeks} at={at} workspace={workspace} />
    </section>
  )
}

/** A measure's name, linked to where to look into it when there is such a page. */
export function MeasureName({ m, workspace, children }: {
  m: PulseMeasureOut; workspace?: string; children?: ReactNode
}): JSX.Element {
  const text = children ?? m.label
  if (!workspace || !m.href) return <span title={m.help}>{text}</span>
  return <Link to={scopedPath(workspace, `/${m.href}`)} title={m.help} className="hover:underline">{text}</Link>
}

function Headline({ m, at, week, workspace }: {
  m: PulseMeasureOut; at: number; week?: PulseWeekOut; workspace?: string
}): JSX.Element {
  const { value, delta } = headline(m.values, at)
  const tone = changeTone(delta, m.better)
  return (
    <div className="rounded-lg border border-border bg-card px-3 py-2" title={m.help}>
      <div className="text-[11px] text-muted-foreground"><MeasureName m={m} workspace={workspace} /></div>
      <div className="flex items-end justify-between gap-2">
        <div className="text-xl font-semibold tabular-nums text-foreground">{formatValue(value, m.unit)}</div>
        <Sparkline values={m.values} label={m.label} />
      </div>
      <div className="text-[11px] text-muted-foreground">
        {week ? weekLabel(week) : ''}
        {delta !== null && <span className={`ml-1.5 tabular-nums ${toneText(tone)}`}>{formatChange(delta, m.unit)} vs the week before</span>}
      </div>
    </div>
  )
}

function MeasureTable({ measures, weeks, at, workspace }: {
  measures: readonly PulseMeasureOut[]; weeks: readonly PulseWeekOut[]; at: number; workspace?: string
}): JSX.Element {
  const older = (i: number) => (i < weeks.length - WEEKS_ON_A_PHONE ? 'md' as const : undefined)
  return (
    <div className="overflow-x-auto">
      <table className="w-full text-[12px] md:min-w-[720px] [&_td]:pr-3 [&_th]:pr-3">
        <thead className="text-left text-muted-foreground">
          <tr>
            <Th>Measure</Th>
            {weeks.map((w, i) => (
              <Th key={w.start} density="none" align="right" hideBelow={older(i)}>
                {weekLabel(w)}{w.partial && <span className="block font-normal text-foreground-subtle">so far</span>}
              </Th>
            ))}
            <Th density="none" align="right">Change</Th>
            <Th density="none" hideBelow="sm">Trend</Th>
          </tr>
        </thead>
        <tbody className="divide-y divide-border">
          {measures.map((m) => {
            const { delta } = headline(m.values, at)
            return (
              <tr key={m.key} data-testid={`pulse-measure-${m.key}`}>
                <Td density="cozy" tone="foreground">
                  <MeasureName m={m} workspace={workspace} />
                  <span className="hidden text-[11px] text-muted-foreground sm:block">{m.help}</span>
                </Td>
                {m.values.map((v, i) => (
                  <Td key={weeks[i]?.start ?? i} density="none" numeric align="right" hideBelow={older(i)}
                      className={weeks[i]?.partial ? 'text-muted-foreground' : ''}>
                    {formatValue(v, m.unit)}
                  </Td>
                ))}
                <Td density="none" numeric align="right" className={toneText(changeTone(delta, m.better))}>
                  {formatChange(delta, m.unit) || '—'}
                </Td>
                <Td density="none" hideBelow="sm"><Sparkline values={m.values} label={m.label} /></Td>
              </tr>
            )
          })}
        </tbody>
      </table>
    </div>
  )
}

const SIZES = { sm: { SW: 96, SH: 28, cls: 'h-7 w-24' }, lg: { SW: 240, SH: 44, cls: 'h-11 w-full max-w-sm' } } as const

/** A measure's weeks as a line, oldest left. A week with nothing to show (null) breaks the line;
 *  the newest point, still growing, is drawn hollow. `lg` is the Trends view's, wide enough to read. */
export function Sparkline({ values, label, size = 'sm' }: {
  values: readonly (number | null)[]; label: string; size?: keyof typeof SIZES
}): JSX.Element {
  const { SW, SH, cls } = SIZES[size]
  const nums = values.filter((v): v is number => v !== null)
  const max = Math.max(...nums, 0)
  const min = Math.min(...nums, 0)
  const span = max - min || 1
  const x = (i: number) => (values.length > 1 ? (i / (values.length - 1)) * (SW - 4) + 2 : SW / 2)
  const y = (v: number) => SH - 3 - ((v - min) / span) * (SH - 6)
  const runs: string[] = []
  let run: string[] = []
  values.forEach((v, i) => {
    if (v === null) {
      if (run.length) runs.push(run.join(' '))
      run = []
    } else run.push(`${x(i).toFixed(1)},${y(v).toFixed(1)}`)
  })
  if (run.length) runs.push(run.join(' '))
  const last = values.length - 1
  const tail = values[last]
  return (
    <svg viewBox={`0 0 ${SW} ${SH}`} className={`${cls} shrink-0`} role="img"
         aria-label={`${label}, ${values.length} weeks`}>
      {runs.map((pts) => <polyline key={pts} points={pts} fill="none" className="stroke-primary" strokeWidth={1.5} />)}
      {tail !== null && tail !== undefined && (
        <circle cx={x(last)} cy={y(tail)} r={2.2} className="fill-card stroke-primary" strokeWidth={1.5} />
      )}
    </svg>
  )
}

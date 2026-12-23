import type { CSSProperties, JSX, ReactNode } from 'react'
import { Link } from 'react-router-dom'
import { toneText } from 'canopy-ui/lib'

import type { PulseLensOut, PulseMeasureOut, PulseWeekOut } from '@/api/pulse'
import { Td, Th } from '@/components/DataTable'
import { scopedPath } from '@/lib/scopedLinks'
import { formatChange, formatValue, headlineIndex, trendDelta, trendTone, weekLabel, weekStart } from './pulseMath'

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
  const has = (m: PulseMeasureOut) => m.values.some((v) => v !== null)
  const counted = lens.measures.filter(has)
  const empty = lens.measures.filter((m) => !has(m))
  const marked = counted.filter((m) => m.headline)
  const heads = (marked.length ? marked : counted).slice(0, HEADLINES)
  return (
    <section aria-label={lens.label} className="space-y-3" data-testid={`pulse-lens-${lens.key}`}>
      <header>
        <h2 className="text-[14px] font-semibold text-foreground">{lens.label}</h2>
        <p className="text-[12px] text-muted-foreground">{lens.question}</p>
      </header>
      <div className="grid gap-2 sm:grid-cols-3">
        {heads.map((m) => <Headline key={m.key} m={m} at={at} week={weeks[at]} workspace={workspace} />)}
      </div>
      {counted.length > 0 && <MeasureTable measures={counted} weeks={weeks} workspace={workspace} />}
      {empty.length > 0 && (
        <p className="text-[12px] text-muted-foreground" data-testid={`pulse-empty-${lens.key}`}>
          Nothing counted yet for {empty.map((m, i) => (
            <span key={m.key}>{i > 0 && ', '}<span title={m.help}>{m.label}</span></span>
          ))}.
        </p>
      )}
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
  return (
    <div className="rounded-lg border border-border bg-card px-3 py-2" title={m.help}>
      <div className="text-[11px] text-muted-foreground"><MeasureName m={m} workspace={workspace} /></div>
      <div className="flex items-end justify-between gap-2">
        <div className="text-xl font-semibold tabular-nums text-foreground">{formatValue(m.values[at], m.unit)}</div>
        <Sparkline values={m.values.slice(0, at + 1)} label={m.label} />
      </div>
      <div className="text-[11px] text-muted-foreground">
        {week ? weekLabel(week) : ''}
        {m.trend && <span className="ml-1.5"><Change m={m} /></span>}
      </div>
    </div>
  )
}

/** Which way a measure is heading, in its own numbers: the change between the averages the server compared. */
function Change({ m }: { m: PulseMeasureOut }): JSX.Element {
  const t = m.trend
  if (!t) return <>—</>
  return (
    <span className={`tabular-nums ${toneText(trendTone(t))}`}
          title={`${formatValue(t.recent, m.unit)} on average, against ${formatValue(t.before, m.unit)} before`}>
      {t.verdict === 'steady' ? 'steady' : formatChange(trendDelta(t), m.unit)}
    </span>
  )
}

// One set of column widths for every lens, so the same week is in the same place all the way down the page.
const WEEK_PX = 60
const REST_PX = 480

function MeasureTable({ measures, weeks, workspace }: {
  measures: readonly PulseMeasureOut[]; weeks: readonly PulseWeekOut[]; workspace?: string
}): JSX.Element {
  const older = (i: number) => (i < weeks.length - WEEKS_ON_A_PHONE ? 'md' as const : undefined)
  return (
    <div className="overflow-x-auto">
      <table className="w-full table-fixed text-[12px] md:min-w-(--least) [&_td]:pr-3 [&_th]:pr-3"
             style={{ '--least': `${weeks.length * WEEK_PX + REST_PX}px` } as CSSProperties}>
        <thead className="text-left align-bottom text-muted-foreground">
          <tr>
            <Th density="none">Measure</Th>
            {weeks.map((w, i) => (
              <Th key={w.start} density="none" align="right" hideBelow={older(i)} className="w-[60px]" title={weekLabel(w)}>
                {w.partial ? 'So far' : weekStart(w)}
              </Th>
            ))}
            <Th density="none" align="right" className="w-[76px]">Change</Th>
            <Th density="none" hideBelow="sm" className="w-[108px]"><span className="sr-only">Week by week</span></Th>
          </tr>
        </thead>
        <tbody className="divide-y divide-border">
          {measures.map((m) => (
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
              <Td density="none" align="right"><Change m={m} /></Td>
              <Td density="none" hideBelow="sm"><Sparkline values={m.values.slice(0, headlineIndex(weeks) + 1)} label={m.label} /></Td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

const SW = 96
const SH = 28

/** A measure's weeks as a line, oldest left. A week with nothing to show (null) breaks the line;
 *  the newest is marked. Send whole weeks only: one still growing would read as a fall. */
export function Sparkline({ values, label, unit = 'weeks' }: {
  values: readonly (number | null)[]; label: string; unit?: 'weeks' | 'days'
}): JSX.Element {
  const nums = values.filter((v): v is number => v !== null)
  const max = Math.max(...nums, 0)
  const min = Math.min(...nums, 0)
  const span = max - min || 1
  const x = (i: number) => (values.length > 1 ? (i / (values.length - 1)) * (SW - 8) + 4 : SW / 2)
  const y = (v: number) => SH - 3 - ((v - min) / span) * (SH - 6)
  const runs: string[] = []
  let run: string[] = []
  // A point on its own is drawn as a line to itself: its round ends make it a dot.
  const end = () => {
    if (run.length) runs.push((run.length === 1 ? [...run, ...run] : run).join(' '))
    run = []
  }
  values.forEach((v, i) => {
    if (v === null) end()
    else run.push(`${x(i).toFixed(1)},${y(v).toFixed(1)}`)
  })
  end()
  const last = values.length - 1
  const tail = values[last]
  return (
    <svg viewBox={`0 0 ${SW} ${SH}`} className="h-7 w-24 shrink-0" role="img"
         aria-label={`${label}, ${values.length} ${unit}`}>
      {runs.map((pts) => <polyline key={pts} points={pts} fill="none" className="stroke-primary" strokeWidth={1.5} strokeLinecap="round" />)}
      {tail !== null && tail !== undefined && (
        <circle cx={x(last)} cy={y(tail)} r={2.5} className="fill-primary" />
      )}
    </svg>
  )
}

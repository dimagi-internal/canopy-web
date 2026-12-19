import type { JSX } from 'react'
import { toneText } from 'canopy-ui/lib'

import type { PulseLensOut, PulseMeasureOut, PulseWeekOut } from '@/api/pulse'
import { Td, Th } from '@/components/DataTable'
import { changeTone, formatChange, formatValue, headline, headlineIndex, weekLabel } from './pulseMath'

/** How many of a lens's measures lead it as cards; the rest are only in its table. */
const HEADLINES = 3

/** One lens: its question, its first measures as headline cards, then every measure week by week. */
export function PulseLens({ lens, weeks }: { lens: PulseLensOut; weeks: readonly PulseWeekOut[] }): JSX.Element {
  const at = headlineIndex(weeks)
  return (
    <section aria-label={lens.label} className="space-y-3" data-testid={`pulse-lens-${lens.key}`}>
      <header>
        <h2 className="text-[14px] font-semibold text-foreground">{lens.label}</h2>
        <p className="text-[12px] text-muted-foreground">{lens.question}</p>
      </header>
      <div className="grid gap-2 sm:grid-cols-3">
        {lens.measures.slice(0, HEADLINES).map((m) => <Headline key={m.key} m={m} at={at} week={weeks[at]} />)}
      </div>
      <MeasureTable measures={lens.measures} weeks={weeks} at={at} />
    </section>
  )
}

function Headline({ m, at, week }: { m: PulseMeasureOut; at: number; week?: PulseWeekOut }): JSX.Element {
  const { value, delta } = headline(m.values, at)
  const tone = changeTone(delta, m.better)
  return (
    <div className="rounded-lg border border-border bg-card px-3 py-2" title={m.help}>
      <div className="text-[11px] text-muted-foreground">{m.label}</div>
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

function MeasureTable({ measures, weeks, at }: {
  measures: readonly PulseMeasureOut[]; weeks: readonly PulseWeekOut[]; at: number
}): JSX.Element {
  return (
    <div className="overflow-x-auto">
      <table className="w-full min-w-[720px] text-[12px] [&_td]:pr-3 [&_th]:pr-3">
        <thead className="text-left text-muted-foreground">
          <tr>
            <Th>Measure</Th>
            {weeks.map((w) => (
              <Th key={w.start} density="none" align="right">
                {weekLabel(w)}{w.partial && <span className="block font-normal text-foreground-subtle">so far</span>}
              </Th>
            ))}
            <Th density="none" align="right">Change</Th>
            <Th density="none">Trend</Th>
          </tr>
        </thead>
        <tbody className="divide-y divide-border">
          {measures.map((m) => {
            const { delta } = headline(m.values, at)
            return (
              <tr key={m.key} data-testid={`pulse-measure-${m.key}`}>
                <Td density="cozy" tone="foreground">
                  <span title={m.help}>{m.label}</span>
                  <span className="block text-[11px] text-muted-foreground">{m.help}</span>
                </Td>
                {m.values.map((v, i) => (
                  <Td key={weeks[i]?.start ?? i} density="none" numeric align="right"
                      className={weeks[i]?.partial ? 'text-muted-foreground' : ''}>
                    {formatValue(v, m.unit)}
                  </Td>
                ))}
                <Td density="none" numeric align="right" className={toneText(changeTone(delta, m.better))}>
                  {formatChange(delta, m.unit) || '—'}
                </Td>
                <Td density="none"><Sparkline values={m.values} label={m.label} /></Td>
              </tr>
            )
          })}
        </tbody>
      </table>
    </div>
  )
}

const SW = 96, SH = 28

/** A measure's weeks as a line, oldest left. A week with nothing to show (null) breaks the line;
 *  the newest point, still growing, is drawn hollow. */
export function Sparkline({ values, label }: { values: readonly (number | null)[]; label: string }): JSX.Element {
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
    <svg viewBox={`0 0 ${SW} ${SH}`} className="h-7 w-24 shrink-0" role="img"
         aria-label={`${label}, ${values.length} weeks`}>
      {runs.map((pts) => <polyline key={pts} points={pts} fill="none" className="stroke-primary" strokeWidth={1.5} />)}
      {tail !== null && tail !== undefined && (
        <circle cx={x(last)} cy={y(tail)} r={2.2} className="fill-card stroke-primary" strokeWidth={1.5} />
      )}
    </svg>
  )
}

import { useLayoutEffect, useState, type JSX, type KeyboardEvent } from 'react'
import { Link } from 'react-router-dom'
import { toneText } from 'canopy-ui/lib'

import { Button } from 'canopy-ui/ui'
import type { PulseLensOut, PulseMeasureOut, PulseTrendOut, PulseWeekOut, WorkspacePulseOut } from '@/api/pulse'
import { MeasureName } from './PulseLens'
import { NEXT, Opportunities } from './Opportunities'
import { formatValue, headlineIndex, trendTone, weekLabel, weekStart } from './pulseMath'

// THE OVERVIEW Pulse opens on: how things are going, then what to do about it. One card per lens (the measure the
// server says to open with, or any other the person picks), and under them the findings worth deciding next. The word
// for a trend, whether it is good and which agents are behind it all come from the server (`apps/pulse/trends.py`).

const SAID = { rising: 'Rising', falling: 'Falling', steady: 'Steady' } as const

export function PulseOverview({ p, picked, onPick, repo, onRepo }: {
  p: WorkspacePulseOut
  /** The measure picked for each lens, by lens key; a lens not in it shows its lead. */
  picked: Readonly<Record<string, string>>
  onPick: (lens: string, measure: string) => void
  /** The repository the opportunities are narrowed to; null for all of them. */
  repo: string | null
  onRepo: (repo: string | null) => void
}): JSX.Element {
  const [next, setNext] = useState(false)        // is anything worth doing next, so the summary may point at it
  return (
    <>
      <Summary lenses={p.lenses} next={next} />
      <div className="grid gap-3 lg:grid-cols-2" data-testid="pulse-trends">
        {p.lenses.map((lens) => {
          const m = lens.measures.find((x) => x.key === picked[lens.key])
            ?? lens.measures.find((x) => x.key === lens.lead) ?? lens.measures[0]
          return m && (
            <TrendCard key={lens.key} lens={lens} m={m} weeks={p.weeks} workspace={p.workspace}
                       onPick={(key) => onPick(lens.key, key)} />
          )
        })}
      </div>
      <Opportunities ws={p.workspace} repo={repo} onRepo={onRepo} onAny={setNext} />
    </>
  )
}

/** The whole page in two lines: which of the measures the lenses lead with are getting better, and which worse. */
function Summary({ lenses, next }: { lenses: readonly PulseLensOut[]; next: boolean }): JSX.Element | null {
  const heads = lenses.flatMap((l) => l.measures.filter((m) => m.headline))
  const said = (tone: PulseTrendOut['tone']) => heads.filter((m) => m.trend?.tone === tone).map((m) => m.label)
  const lines = [['Getting better', said('good'), 'text-success'], ['Getting worse', said('bad'), 'text-destructive']] as const
  if (lines.every(([, list]) => list.length === 0)) return null
  return (
    <div className="space-y-1 text-[13px]" data-testid="pulse-summary">
      <dl className="space-y-1">
        {lines.map(([title, list, tone]) => list.length > 0 && (
          <div key={title} className="sm:flex sm:gap-x-2">
            <dt className={`shrink-0 font-medium sm:w-28 ${tone}`}>{title}</dt>
            <dd className="text-foreground">{list.join(', ')}</dd>
          </div>
        ))}
      </dl>
      {next && <Button variant="link" size="inline" className="lg:hidden"
              onClick={() => document.getElementById(NEXT)?.scrollIntoView({ behavior: 'smooth' })}>
        What to do next
      </Button>}
    </div>
  )
}

function TrendCard({ lens, m, weeks, workspace, onPick }: {
  lens: PulseLensOut; m: PulseMeasureOut; weeks: readonly PulseWeekOut[]; workspace: string
  onPick: (key: string) => void
}): JSX.Element {
  const last = headlineIndex(weeks)
  const [at, setAt] = useState<number | null>(null)     // the week being looked at; null reads the last whole one
  const shown = at !== null && at < weeks.length ? at : last
  const week = weeks[shown]
  const t = m.trend
  const growing = weeks.findIndex((w) => w.partial)
  return (
    <section aria-label={lens.label} className="space-y-2 rounded-lg border border-border bg-card p-4"
             data-testid={`pulse-trend-${lens.key}`}>
      <div className="flex items-center justify-between gap-3">
        <h2 className="sr-only">{lens.label}</h2>
        <select aria-label={`${lens.label} measure`} value={m.key} onChange={(e) => { setAt(null); onPick(e.target.value) }}
                className="-ml-2.5 min-w-0 border-transparent bg-transparent text-[13px] font-semibold hover:border-input">
          {lens.measures.map((x) => <option key={x.key} value={x.key}>{x.label}</option>)}
        </select>
        {t && <span className={`text-[13px] font-medium ${toneText(trendTone(t))}`}>{SAID[t.verdict]}</span>}
      </div>
      <div className="flex items-baseline gap-2" aria-live="polite">
        <span className="text-2xl font-semibold tabular-nums text-foreground">{formatValue(m.values[shown], m.unit)}</span>
        {week && <span className="text-[12px] text-muted-foreground">{weekLabel(week)}{week.partial ? ', so far' : ''}</span>}
      </div>
      <TrendChart m={m} weeks={weeks} at={shown} onAt={setAt} />
      <p className="text-[12px] text-muted-foreground">
        {t ? <>
          Last {t.span === 1 ? 'week' : `${t.span} weeks`}: {formatValue(t.recent, m.unit)}{t.span > 1 ? ' on average' : ''},
          against {formatValue(t.before, m.unit)} the {t.span === 1 ? 'week' : `${t.span} weeks`} before.
        </> : 'Not enough whole weeks yet to say which way it is heading.'}
        {growing >= 0 && m.values[growing] != null && <> This week so far: {formatValue(m.values[growing], m.unit)}.</>}
      </p>
      {(m.agents ?? []).length > 0 && (
        <p className="text-[12px] text-foreground" data-testid={`pulse-behind-${lens.key}`}>
          <span className="text-muted-foreground">Mostly </span>
          {(m.agents ?? []).map((a, i) => (
            <span key={a.agent}>
              {i > 0 && ', '}
              {a.href ? <Link to={a.href} className="underline">{a.name}</Link> : a.name}
              <span className="tabular-nums text-muted-foreground"> {a.recent} a week (was {a.before})</span>
            </span>
          ))}
        </p>
      )}
      <details className="text-[12px] text-muted-foreground">
        <summary className="cursor-pointer">What this counts</summary>
        <p className="mt-1">{m.help} {m.href && <MeasureName m={m} workspace={workspace}><span className="underline">See where it comes from</span></MeasureName>}</p>
      </details>
    </section>
  )
}

const H = 88
const TOP = 16        // room for the scale's own label
const PAD = 5         // half the largest dot, so none is clipped

/** The width an element is drawn at, so a chart is drawn in real pixels: its dots and text are the size they say. */
function useWidth(): [(el: HTMLElement | null) => void, number] {
  const [el, setEl] = useState<HTMLElement | null>(null)
  const [width, setWidth] = useState(480)
  useLayoutEffect(() => {
    if (!el || typeof ResizeObserver === 'undefined') return
    const watch = new ResizeObserver(() => setWidth(el.clientWidth || 480))
    watch.observe(el)
    return () => watch.disconnect()
  }, [el])
  return [setEl, width]
}

/** A measure's whole weeks as a line, against zero and its highest week. Point at, tap or arrow to a week to read it; a
 *  week with nothing to show breaks the line. The week still growing is not drawn: it is not a fall. */
function TrendChart({ m, weeks, at, onAt }: {
  m: PulseMeasureOut; weeks: readonly PulseWeekOut[]; at: number; onAt: (i: number | null) => void
}): JSX.Element {
  const [ref, width] = useWidth()
  const values = m.values.slice(0, headlineIndex(weeks) + 1)
  const n = values.length
  const top = Math.max(...values.map((v) => v ?? 0), 0)
  const step = n > 1 ? (width - 2 * PAD) / (n - 1) : 0
  const x = (i: number) => (step ? PAD + i * step : width / 2)
  const y = (v: number) => H - PAD - (v / (top || 1)) * (H - PAD - TOP)
  const strokes = values.flatMap((v, i) => {
    const from = i > 0 ? values[i - 1] : null
    return v === null || from == null ? [] : [{ i, x1: x(i - 1), y1: y(from), x2: x(i), y2: y(v) }]
  })
  const onKeyDown = (e: KeyboardEvent) => {
    const to = e.key === 'ArrowLeft' ? at - 1 : e.key === 'ArrowRight' ? at + 1 : null
    if (to === null) return
    e.preventDefault()
    onAt(Math.max(0, Math.min(n - 1, to)))
  }
  const week = weeks[at]
  return (
    <div ref={ref} className="text-[11px] tabular-nums text-muted-foreground">
      <svg width={width} height={H} className="block max-w-full touch-pan-y rounded-sm" tabIndex={0} role="slider"
           aria-label={`${m.label}, week by week`} aria-valuemin={1} aria-valuemax={n} aria-valuenow={at + 1}
           aria-valuetext={week ? `${weekLabel(week)}: ${formatValue(values[at] ?? null, m.unit)}` : undefined}
           onKeyDown={onKeyDown} onPointerLeave={(e) => { if (e.pointerType === 'mouse') onAt(null) }}>
        {top > 0 && <>
          <text x={0} y={TOP - 5} className="fill-muted-foreground" aria-hidden>{formatValue(top, m.unit)}</text>
          <line x1={0} x2={width} y1={y(top)} y2={y(top)} className="stroke-border" strokeWidth={1} strokeDasharray="2 4" />
        </>}
        <line x1={0} x2={width} y1={y(0)} y2={y(0)} className="stroke-border" strokeWidth={1} />
        <line x1={x(at)} x2={x(at)} y1={TOP} y2={y(0)} className="stroke-border" strokeWidth={1} />
        {strokes.map(({ i, ...line }) => (
          <line key={i} {...line} className="stroke-primary" strokeWidth={2} strokeLinecap="round" />
        ))}
        {values.map((v, i) => v !== null && (
          <circle key={weeks[i]?.start ?? i} cx={x(i)} cy={y(v)} r={i === at ? 4.5 : 2.5} className="fill-primary" />
        ))}
        {values.map((_, i) => (
          <rect key={weeks[i]?.start ?? i} data-testid={`pulse-week-${m.key}-${i}`} x={step ? x(i) - step / 2 : 0} y={0}
                width={step || width} height={H} fill="transparent"
                onPointerEnter={() => onAt(i)} onClick={() => onAt(i)} />
        ))}
      </svg>
      {n > 1 && weeks[0] && weeks[n - 1] && (
        <div className="mt-1 flex justify-between" aria-hidden>
          <span>{weekStart(weeks[0])}</span><span>{weekStart(weeks[n - 1]!)}</span>
        </div>
      )}
    </div>
  )
}

import { useState, type JSX, type KeyboardEvent } from 'react'
import { Link } from 'react-router-dom'
import { toneText } from 'canopy-ui/lib'

import type { PulseLensOut, PulseMeasureOut, PulseTrendOut, PulseWeekOut, WorkspacePulseOut } from '@/api/pulse'
import { MeasureName } from './PulseLens'
import { NEXT, Opportunities } from './Opportunities'
import { formatValue, headlineIndex, trendTone, weekLabel } from './pulseMath'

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
  return (
    <>
      <Summary lenses={p.lenses} />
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
      <Opportunities ws={p.workspace} repo={repo} onRepo={onRepo} />
    </>
  )
}

/** The whole page in two lines: which of the measures the lenses lead with are getting better, and which worse. */
function Summary({ lenses }: { lenses: readonly PulseLensOut[] }): JSX.Element | null {
  const heads = lenses.flatMap((l) => l.measures.filter((m) => m.headline))
  const said = (tone: PulseTrendOut['tone']) => heads.filter((m) => m.trend?.tone === tone).map((m) => m.label)
  const lines = [['Getting better', said('good'), 'text-success'], ['Getting worse', said('bad'), 'text-destructive']] as const
  if (lines.every(([, list]) => list.length === 0)) return null
  return (
    <div className="space-y-1 text-[13px]" data-testid="pulse-summary">
      <dl className="space-y-1">
      {lines.map(([title, list, tone]) => list.length > 0 && (
        <div key={title} className="flex flex-wrap gap-x-2">
          <dt className={`font-medium ${tone}`}>{title}</dt>
          <dd className="text-foreground">{list.join(', ')}</dd>
        </div>
      ))}
      </dl>
      <button type="button" className="underline lg:hidden"
              onClick={() => document.getElementById(NEXT)?.scrollIntoView({ behavior: 'smooth' })}>
        What to do next
      </button>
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
  return (
    <section aria-label={lens.label} className="space-y-2 rounded-lg border border-border bg-card p-4"
             data-testid={`pulse-trend-${lens.key}`}>
      <div className="flex items-baseline justify-between gap-3">
        <h2 className="text-[13px] font-semibold text-foreground">{lens.label}</h2>
        {t && <span className={`text-[13px] font-medium ${toneText(trendTone(t))}`}>{SAID[t.verdict]}</span>}
      </div>
      <select aria-label={`${lens.label} measure`} value={m.key} onChange={(e) => { setAt(null); onPick(e.target.value) }}
              className="w-full rounded-md border border-input bg-background px-2 py-1.5 text-[13px] text-foreground">
        {lens.measures.map((x) => <option key={x.key} value={x.key}>{x.label}</option>)}
      </select>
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

const W = 320
const H = 72
const PAD = 6

/** A measure's weeks as a line. Point at, tap or arrow to a week to read it; the week still growing is hollow and
 *  dashed, and a week with nothing to show breaks the line. */
function TrendChart({ m, weeks, at, onAt }: {
  m: PulseMeasureOut; weeks: readonly PulseWeekOut[]; at: number; onAt: (i: number | null) => void
}): JSX.Element {
  const nums = m.values.filter((v): v is number => v !== null)
  const max = Math.max(...nums, 0) || 1
  const step = m.values.length > 1 ? (W - 2 * PAD) / (m.values.length - 1) : 0
  const x = (i: number) => (step ? PAD + i * step : W / 2)
  const y = (v: number) => H - PAD - (v / max) * (H - 2 * PAD)
  // One stroke per pair of neighbouring weeks: the one into the growing week is dashed, since it is not a fall yet.
  const strokes = m.values.flatMap((v, i) => {
    const from = i > 0 ? m.values[i - 1] : null
    return v === null || from === null ? []
      : [{ i, x1: x(i - 1), y1: y(from), x2: x(i), y2: y(v), growing: weeks[i]?.partial }]
  })
  const onKeyDown = (e: KeyboardEvent) => {
    const to = e.key === 'ArrowLeft' ? at - 1 : e.key === 'ArrowRight' ? at + 1 : null
    if (to === null) return
    e.preventDefault()
    onAt(Math.max(0, Math.min(m.values.length - 1, to)))
  }
  const week = weeks[at]
  return (
    <svg viewBox={`0 0 ${W} ${H}`} className="w-full touch-pan-y rounded-sm" tabIndex={0} role="slider"
         aria-label={`${m.label}, week by week`} aria-valuemin={1} aria-valuemax={m.values.length} aria-valuenow={at + 1}
         aria-valuetext={week ? `${weekLabel(week)}: ${formatValue(m.values[at], m.unit)}` : undefined}
         onKeyDown={onKeyDown} onPointerLeave={(e) => { if (e.pointerType === 'mouse') onAt(null) }}>
      <line x1={PAD} x2={W - PAD} y1={H - PAD} y2={H - PAD} className="stroke-border" strokeWidth={1} />
      <line x1={x(at)} x2={x(at)} y1={0} y2={H - PAD} className="stroke-border" strokeWidth={1} />
      {strokes.map(({ i, growing, ...at }) => (
        <line key={i} {...at} className="stroke-primary" strokeWidth={2} strokeLinecap="round"
              strokeDasharray={growing ? '3 5' : undefined} />
      ))}
      {m.values.map((v, i) => v !== null && (
        <circle key={weeks[i]?.start ?? i} cx={x(i)} cy={y(v)} r={i === at ? 4.5 : 2.5} strokeWidth={2}
                className={`stroke-primary ${weeks[i]?.partial ? 'fill-card' : 'fill-primary'}`} />
      ))}
      {m.values.map((_, i) => (
        <rect key={weeks[i]?.start ?? i} data-testid={`pulse-week-${m.key}-${i}`} x={step ? x(i) - step / 2 : 0} y={0}
              width={step || W} height={H} fill="transparent"
              onPointerEnter={() => onAt(i)} onClick={() => onAt(i)} />
      ))}
    </svg>
  )
}

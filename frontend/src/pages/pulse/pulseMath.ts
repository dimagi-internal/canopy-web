/**
 * Pulse's arithmetic on the client, kept out of the components so it is tested on its own:
 * how a value reads in its unit, which week a headline reads, and whether a change is good news.
 *
 * The server sends every value and which way is better (`better`); nothing here decides what a
 * measure means. A headline reads the newest week that is OVER, because the current week's
 * numbers are still growing: comparing a Thursday with a whole week always looks like a fall.
 */
import type { StatusTone } from 'canopy-ui/lib'

import type { PulseMeasureOut, PulseWeekOut } from '@/api/pulse'

type Unit = PulseMeasureOut['unit']
type Better = PulseMeasureOut['better']

export function formatValue(v: number | null | undefined, unit: Unit): string {
  if (v === null || v === undefined) return '—'
  const n = Number.isInteger(v) ? v.toLocaleString() : v.toLocaleString(undefined, { maximumFractionDigits: 1 })
  if (unit === 'percent') return `${n}%`
  if (unit === 'days') return `${n} d`
  if (unit === 'ratio') return `${n}×`
  return n
}

/** The change as it is said: "+3", "−1.5 pts" (a share changes by points, not by percent). */
export function formatChange(delta: number | null, unit: Unit): string {
  if (delta === null) return ''
  if (delta === 0) return 'no change'
  const size = Math.abs(delta).toLocaleString(undefined, { maximumFractionDigits: 1 })
  const sign = delta > 0 ? '+' : '−'
  return unit === 'percent' ? `${sign}${size} pts` : unit === 'days' ? `${sign}${size} d` : `${sign}${size}`
}

/** Good news, bad news or neither, from the measure's own `better`. */
export function changeTone(delta: number | null, better: Better): StatusTone {
  if (delta === null || delta === 0 || better === '') return 'neutral'
  return (delta > 0) === (better === 'up') ? 'success' : 'destructive'
}

/** The index of the week a headline reads: the newest one that is over, else the only one. */
export function headlineIndex(weeks: readonly PulseWeekOut[]): number {
  for (let i = weeks.length - 1; i >= 0; i--) if (!weeks[i].partial) return i
  return weeks.length - 1
}

/** The headline of one measure: its value at `at`, the week before's, and the change between them. */
export function headline(values: readonly (number | null)[], at: number): {
  value: number | null
  previous: number | null
  delta: number | null
} {
  const value = values[at] ?? null
  const previous = at > 0 ? values[at - 1] ?? null : null
  const delta = value !== null && previous !== null ? Math.round((value - previous) * 10) / 10 : null
  return { value, previous, delta }
}

/** "8–14 Dec": a week by its Monday and its Sunday. */
export function weekLabel(w: PulseWeekOut): string {
  const start = new Date(`${w.start}T00:00:00Z`)
  const sunday = new Date(start.getTime() + 6 * 86_400_000)
  const fmt = (d: Date, month: boolean) =>
    d.toLocaleDateString(undefined, { day: 'numeric', ...(month ? { month: 'short' } : {}), timeZone: 'UTC' })
  const sameMonth = start.getUTCMonth() === sunday.getUTCMonth()
  return `${fmt(start, !sameMonth)}–${fmt(sunday, true)}`
}

/** A measure that moved between the last two whole weeks, and how. */
export interface Mover {
  lens: string
  key: string
  label: string
  unit: Unit
  href: string
  value: number
  delta: number
  tone: 'success' | 'destructive'
  /** The size of the move relative to where it was: what the list is ranked by. */
  weight: number
}

/** The smallest move worth naming, by unit: below it a change is noise, not news. */
const FLOOR: Record<Unit, number> = { count: 2, percent: 1, days: 2, ratio: 0.5 }

/** What moved most between the last two whole weeks, good news and bad apart, biggest first.
 *  Activity (`better: ''`) never moves anything: it is neither. A count must move by a fifth as well
 *  as by the floor, so 2 → 4 counts and 200 → 202 does not. */
export function movers(lenses: readonly { key: string; measures: readonly PulseMeasureOut[] }[],
  weeks: readonly PulseWeekOut[], limit = 3): { better: Mover[]; worse: Mover[] } {
  const at = headlineIndex(weeks)
  const all: Mover[] = []
  for (const lens of lenses) {
    for (const m of lens.measures) {
      if (m.better === '') continue
      const { value, previous, delta } = headline(m.values, at)
      if (value === null || previous === null || delta === null || Math.abs(delta) < FLOOR[m.unit]) continue
      const relative = previous === 0 ? 1 : Math.abs(delta) / Math.abs(previous)
      if (m.unit !== 'percent' && relative < 0.2) continue
      const tone = changeTone(delta, m.better)
      if (tone !== 'success' && tone !== 'destructive') continue
      all.push({ lens: lens.key, key: m.key, label: m.label, unit: m.unit, href: m.href ?? '', value, delta,
        tone, weight: m.unit === 'percent' ? Math.abs(delta) / 10 : relative })
    }
  }
  const pick = (tone: Mover['tone']) => all.filter((x) => x.tone === tone)
    .sort((a, b) => b.weight - a.weight).slice(0, limit)
  return { better: pick('success'), worse: pick('destructive') }
}

/** Which way a measure is heading over several whole weeks, said in one word. */
export interface Trend {
  verdict: 'rising' | 'falling' | 'steady'
  /** Good news, bad news or neither, from the measure's own `better`; `steady` is always neutral. */
  tone: StatusTone
  /** The average of the newest `span` whole weeks, and of the `span` weeks before them. */
  recent: number
  before: number
  span: number
}

/** A trend, not a week: the average of the newest whole weeks (up to three) against the same number of
 *  weeks before them, so one odd week does not read as a turn. The week still growing never counts.
 *  It is `steady` unless the move clears the same floor `movers` uses and, for a count, a tenth of
 *  where it was. `null` when there are fewer than two whole weeks with a value. */
export function trend(values: readonly (number | null)[], weeks: readonly PulseWeekOut[],
  unit: Unit, better: Better, maxSpan = 3): Trend | null {
  const whole = values.filter((v, i): v is number => v !== null && !weeks[i]?.partial)
  const span = Math.min(maxSpan, Math.floor(whole.length / 2))
  if (span < 1) return null
  const mean = (xs: number[]) => Math.round((xs.reduce((a, b) => a + b, 0) / xs.length) * 10) / 10
  const recent = mean(whole.slice(-span))
  const before = mean(whole.slice(-2 * span, -span))
  const delta = Math.round((recent - before) * 10) / 10
  const relative = before === 0 ? (delta === 0 ? 0 : 1) : Math.abs(delta) / Math.abs(before)
  const moved = Math.abs(delta) >= FLOOR[unit] && (unit === 'percent' || relative >= 0.1)
  if (!moved) return { verdict: 'steady', tone: 'neutral', recent, before, span }
  return { verdict: delta > 0 ? 'rising' : 'falling', tone: changeTone(delta, better), recent, before, span }
}

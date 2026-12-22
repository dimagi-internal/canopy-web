/**
 * Pulse's arithmetic on the client, kept out of the components so it is tested on its own:
 * how a value reads in its unit, which week a headline reads, and whether a change is good news.
 *
 * The server sends every value and which way is better (`better`); nothing here decides what a
 * measure means. A headline reads the newest week that is OVER, because the current week's
 * numbers are still growing: comparing a Thursday with a whole week always looks like a fall.
 */
import type { StatusTone } from 'canopy-ui/lib'

import type { PulseMeasureOut, PulseTrendOut, PulseWeekOut } from '@/api/pulse'

type Unit = PulseMeasureOut['unit']
type Better = PulseMeasureOut['better']

/** Decimals shown, by unit: a `number` (an error, an average) is told apart by its hundredths. */
const DIGITS: Record<Unit, number> = { count: 1, percent: 1, days: 1, ratio: 1, number: 3 }

export function formatValue(v: number | null | undefined, unit: Unit): string {
  if (v === null || v === undefined) return '—'
  const n = v.toLocaleString(undefined, { maximumFractionDigits: DIGITS[unit] })
  if (unit === 'percent') return `${n}%`
  if (unit === 'days') return `${n} d`
  if (unit === 'ratio') return `${n}×`
  return n
}

/** The change as it is said: "+3", "−1.5 pts" (a share changes by points, not by percent). */
export function formatChange(delta: number | null, unit: Unit): string {
  if (delta === null) return ''
  if (delta === 0) return 'no change'
  const size = Math.abs(delta).toLocaleString(undefined, { maximumFractionDigits: DIGITS[unit] })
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
  const delta = value !== null && previous !== null ? Math.round((value - previous) * 1000) / 1000 : null
  return { value, previous, delta }
}

/** "Dec 8 – 14", as the reader's language writes it: a week by its Monday and its Sunday. */
export function weekLabel(w: PulseWeekOut): string {
  const start = new Date(`${w.start}T00:00:00Z`)
  const sunday = new Date(start.getTime() + 6 * 86_400_000)
  return new Intl.DateTimeFormat(undefined, { day: 'numeric', month: 'short', timeZone: 'UTC' }).formatRange(start, sunday)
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
const FLOOR: Record<Unit, number> = { count: 2, percent: 1, days: 2, ratio: 0.5, number: 0.01 }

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

/** The colour of a trend, from whether the server says it is good news. */
export function trendTone(t: PulseTrendOut): StatusTone {
  return t.tone === 'good' ? 'success' : t.tone === 'bad' ? 'destructive' : 'neutral'
}

/**
 * Pulse's arithmetic on the client, kept out of the components so it is tested on its own:
 * how a value reads in its unit, which week a headline reads, and how a trend's change is said.
 *
 * The server sends every value, which way it is heading and whether that is good (`trend`), so every
 * view of the page says the same thing about it; nothing here decides what a measure means. A headline reads the newest week that is OVER, because the current week's
 * numbers are still growing: comparing a Thursday with a whole week always looks like a fall.
 */
import type { StatusTone } from 'canopy-ui/lib'

import type { PulseMeasureOut, PulseTrendOut, PulseWeekOut } from '@/api/pulse'

type Unit = PulseMeasureOut['unit']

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

/** The index of the week a headline reads: the newest one that is over, else the only one. */
export function headlineIndex(weeks: readonly PulseWeekOut[]): number {
  for (let i = weeks.length - 1; i >= 0; i--) if (!weeks[i].partial) return i
  return weeks.length - 1
}

/** "Dec 8 – 14", as the reader's language writes it: a week by its Monday and its Sunday. */
export function weekLabel(w: PulseWeekOut): string {
  const start = new Date(`${w.start}T00:00:00Z`)
  const sunday = new Date(start.getTime() + 6 * 86_400_000)
  return new Intl.DateTimeFormat(undefined, { day: 'numeric', month: 'short', timeZone: 'UTC' }).formatRange(start, sunday)
}

/** The change a trend is about: the average of its newest whole weeks less that of as many before them. */
export function trendDelta(t: PulseTrendOut): number {
  return Math.round((t.recent - t.before) * 1000) / 1000
}

/** A week by the day it starts, "Dec 8": short enough to head a column. */
export function weekStart(w: PulseWeekOut): string {
  return new Intl.DateTimeFormat(undefined, { day: 'numeric', month: 'short', timeZone: 'UTC' }).format(new Date(`${w.start}T00:00:00Z`))
}

/** The colour of a trend, from whether the server says it is good news. */
export function trendTone(t: PulseTrendOut): StatusTone {
  return t.tone === 'good' ? 'success' : t.tone === 'bad' ? 'destructive' : 'neutral'
}

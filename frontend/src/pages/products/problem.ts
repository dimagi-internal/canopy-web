import type { ProductProblemOut } from '@/api/products'
import { partName } from './reporting'

// One problem in words and numbers, kept out of the table so it is tested on its own.

export const TREND_DAYS = 14
const DAY_MS = 86_400_000

/** How often it happened on each of the last `n` whole days (UTC), oldest first. Today is left out: a day still going
 *  would always look like a fall. A day the product was silent for part of is null, not a low count. */
export function trend(
  days: Readonly<Record<string, number>>, quietDays: readonly string[], now: Date, n = TREND_DAYS,
): (number | null)[] {
  return Array.from({ length: n }, (_, i) => {
    const day = new Date(now.getTime() - (n - i) * DAY_MS).toISOString().slice(0, 10)
    return quietDays.includes(day) ? null : days[day] ?? 0
  })
}

/** `anthropic.AuthenticationError` → `AuthenticationError`; the module stays in the details. */
export function shortType(type: string): string {
  return type.split('.').pop() ?? type
}

export function problemName(p: ProductProblemOut): string {
  if (p.kind !== 'silence') return shortType(p.type)
  return p.source ? `The ${partName(p.source)} stopped reporting` : 'Stopped reporting'
}

/** Its name in a button's label, where two problems of one class must be told apart. */
export function fullName(p: ProductProblemOut): string {
  return p.function ? `${problemName(p)} in ${p.function}` : problemName(p)
}

/** Where it happens; for a silence, what that means while it lasts and once it is over. */
export function problemPlace(p: ProductProblemOut): string {
  if (p.kind === 'silence') {
    return p.status === 'open' ? 'No report has arrived for half an hour or more'
      : 'No report had arrived for half an hour or more'
  }
  return [`${p.file}, ${p.function}`, p.area, p.source && partName(p.source)].filter(Boolean).join(' · ')
}

/**
 * Calendar days for a page's code (`dates.*`). A `date` field is a day, "2026-03-05", with no time and no
 * time zone; `new Date("2026-03-05")` is midnight in London, so it shows as 4 March in New York. These
 * work on the day itself. A date and time (`created_at`) is a moment, and is shown in the viewer's own zone.
 */
type Style = 'short' | 'medium' | 'long' | 'full' | 'month' | 'day' | 'time' | 'datetime'
const DAY = /^(\d{4})-(\d{2})-(\d{2})$/
const pad = (n: number, width = 2) => String(n).padStart(width, '0')

function utc(day: string): Date {
  const m = DAY.exec(String(day ?? ''))
  const d = m && new Date(Date.UTC(Number(m[1]), Number(m[2]) - 1, Number(m[3])))
  if (!m || !d || d.getUTCMonth() !== Number(m[2]) - 1 || d.getUTCDate() !== Number(m[3])) throw new Error(`"${String(day)}" is not a day: write it as 2026-03-05`)
  return d
}
const write = (d: Date) => `${pad(d.getUTCFullYear(), 4)}-${pad(d.getUTCMonth() + 1)}-${pad(d.getUTCDate())}`
const lastDay = (year: number, month: number) => new Date(Date.UTC(year, month + 1, 0)).getUTCDate()

const STYLES: Record<Style, Intl.DateTimeFormatOptions> = {
  short: { dateStyle: 'short' }, medium: { dateStyle: 'medium' }, long: { dateStyle: 'long' }, full: { dateStyle: 'full' },
  month: { month: 'long', year: 'numeric' }, day: { month: 'short', day: 'numeric' },
  time: { timeStyle: 'short' }, datetime: { dateStyle: 'medium', timeStyle: 'short' },
}

export const dates = {
  /** Whether `value` is a real day written "2026-03-05". */
  isDay(value: unknown): value is string {
    try { utc(value as string); return true } catch { return false }
  },
  /** The viewer's own today. */
  today: (): string => dates.dayOf(new Date()),
  /** The day a moment (`created_at`) falls on for the viewer. */
  dayOf(moment: string | number | Date): string {
    const d = new Date(moment)
    if (Number.isNaN(d.getTime())) throw new Error(`"${String(moment)}" is not a date`)
    return `${pad(d.getFullYear(), 4)}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`
  },
  /** `dates.add("2026-01-31", {months: 1})` is "2026-02-28": a month never runs over into the next. */
  add(day: string, by: { days?: number; weeks?: number; months?: number; years?: number }): string {
    const d = utc(day)
    const month = d.getUTCMonth() + (by.months ?? 0) + 12 * (by.years ?? 0)
    const first = new Date(Date.UTC(d.getUTCFullYear(), month, 1))
    const keep = Math.min(d.getUTCDate(), lastDay(first.getUTCFullYear(), first.getUTCMonth()))
    return write(new Date(Date.UTC(first.getUTCFullYear(), first.getUTCMonth(), keep + (by.days ?? 0) + 7 * (by.weeks ?? 0))))
  },
  /** Days from `from` to `to`: 1 for tomorrow, -1 for yesterday. */
  daysBetween: (from: string, to: string): number => Math.round((utc(to).getTime() - utc(from).getTime()) / 86_400_000),
  startOfMonth: (day: string): string => `${write(utc(day)).slice(0, 8)}01`,
  endOfMonth(day: string): string {
    const d = utc(day)
    return `${day.slice(0, 8)}${pad(lastDay(d.getUTCFullYear(), d.getUTCMonth()))}`
  },
  /** For a person, in their own language: a day as that day everywhere, a moment in their time zone. '' when blank. */
  format(value: string | number | Date | null | undefined, style: Style = 'medium'): string {
    if (value == null || value === '') return ''
    const options = STYLES[style] ?? STYLES.medium
    if (typeof value === 'string' && DAY.test(value)) return new Intl.DateTimeFormat(undefined, { ...options, timeZone: 'UTC' }).format(utc(value))
    const d = new Date(value)
    if (Number.isNaN(d.getTime())) throw new Error(`"${String(value)}" is not a date`)
    return new Intl.DateTimeFormat(undefined, options).format(d)
  },
}

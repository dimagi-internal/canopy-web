/**
 * Exact money for a page's code (`money.*`). Amounts are decimal text ("12.30"), worked on as whole
 * numbers of the smallest unit in use, so 0.1 + 0.2 is 0.3 and a column adds up to the cent. A number
 * is accepted (a `number` field holds one) and read as the decimal a person would write for it.
 */
type Amount = string | number | null | undefined
interface Decimal { n: bigint; scale: number }

const PLAIN = /^(\d+(?:\.\d*)?|\.\d+|\d{1,3}(?:,\d{3})+(?:\.\d*)?)$/
const MAX_PLACES = 12

function notAnAmount(v: unknown): never {
  throw new Error(`"${String(v)}" is not an amount: write it like 1234.50 or 1,234.50`)
}

function numberText(v: number): string {
  if (!Number.isFinite(v)) notAnAmount(v)
  if (Number.isInteger(v)) return Number.isSafeInteger(v) ? String(v) : notAnAmount(v)
  // 15 digits is what a double holds exactly, so 0.30000000000000004 reads as the 0.3 it stands for.
  return Number(v.toPrecision(15)).toFixed(MAX_PLACES).replace(/0+$/, '')
}

/** "-1,234.50", "1,234.50-", "(1,234.50)" and "$1,234.50", as statements and people write them. */
function read(v: Amount): Decimal | null {
  if (v == null) return null
  let s = (typeof v === 'number' ? numberText(v) : String(v)).trim().replace(/\u2212/g, '-')
  if (!s) return null
  let negative = false
  if (/^\(.*\)$/.test(s)) { negative = true; s = s.slice(1, -1).trim() }
  const signs = () => {
    const m = s.match(/^([-+])\s*|\s*([-+])$/)
    if (!m) return false
    if (negative) notAnAmount(v)
    negative = (m[1] ?? m[2]) === '-'
    s = s.replace(m[0], '')
    return true
  }
  const signed = signs()
  s = s.replace(/^\p{Sc}\s*|\s*\p{Sc}$/u, '')
  if (!signed) signs()
  if (!PLAIN.test(s)) notAnAmount(v)
  const [whole, places = ''] = s.replace(/,/g, '').split('.')
  if (places.length > MAX_PLACES) notAnAmount(v)
  const n = BigInt(`${whole}${places}` || '0')
  return { n: negative ? -n : n, scale: places.length }
}

const zero: Decimal = { n: 0n, scale: 0 }
const dec = (v: Amount) => read(v) ?? zero
const upTo = (d: Decimal, scale: number) => d.n * 10n ** BigInt(scale - d.scale)

function text({ n, scale }: Decimal): string {
  const digits = (n < 0n ? -n : n).toString().padStart(scale + 1, '0')
  const cut = digits.length - scale
  return `${n < 0n ? '-' : ''}${digits.slice(0, cut)}${scale ? `.${digits.slice(cut)}` : ''}`
}

function plus(a: Decimal, b: Decimal): Decimal {
  const scale = Math.max(a.scale, b.scale)
  return { n: upTo(a, scale) + upTo(b, scale), scale }
}

/** a / b to the nearest whole number, a half away from zero (as money is rounded by hand). */
function nearest(a: bigint, b: bigint): bigint {
  const negative = a < 0n !== b < 0n
  const x = a < 0n ? -a : a
  const y = b < 0n ? -b : b
  const q = (x * 2n + y) / (y * 2n)
  return negative ? -q : q
}

function toPlaces(d: Decimal, places: number): Decimal {
  if (!Number.isInteger(places) || places < 0 || places > MAX_PLACES) throw new Error(`places must be 0 to ${MAX_PLACES}`)
  return places >= d.scale ? { n: upTo(d, places), scale: places } : { n: nearest(d.n, 10n ** BigInt(d.scale - places)), scale: places }
}

export const money = {
  /** An amount as plain decimal text ("1,234.50" -> "1234.50"); null when blank; throws when it is not one. */
  parse(value: Amount): string | null {
    const d = read(value)
    return d && text(d)
  },
  /** The exact total of the amounts given. A blank one counts as nothing. */
  add: (...amounts: Amount[]): string => text(amounts.map(dec).reduce(plus, zero)),
  /** The exact total of a list: of amounts, or of `pick(row)` over rows. */
  sum<Row>(rows: Row[] | null | undefined, pick?: (row: Row) => Amount): string {
    return text((rows ?? []).map((r) => dec(pick ? pick(r) : (r as Amount))).reduce(plus, zero))
  },
  subtract: (a: Amount, b: Amount): string => text(plus(dec(a), { n: -dec(b).n, scale: dec(b).scale })),
  /** The exact product, not rounded: `money.round(money.times(price, "0.0825"))`. */
  times(a: Amount, factor: Amount): string {
    const x = dec(a)
    const y = dec(factor)
    return text({ n: x.n * y.n, scale: x.scale + y.scale })
  },
  /** a / b, rounded to `places` (2). */
  divide(a: Amount, b: Amount, places = 2): string {
    const x = dec(a)
    const y = dec(b)
    if (y.n === 0n) throw new Error('cannot divide an amount by zero')
    const scale = Math.max(x.scale, y.scale)
    return text({ n: nearest(upTo(x, scale) * 10n ** BigInt(places), upTo(y, scale)), scale: places })
  },
  /** To `places` (2), a half away from zero. */
  round: (a: Amount, places = 2): string => text(toPlaces(dec(a), places)),
  /** `parts` shares that add up to exactly `total`: the first ones carry the odd cents. */
  split(total: Amount, parts: number, places = 2): string[] {
    if (!Number.isInteger(parts) || parts < 1) throw new Error('split needs a whole number of parts, 1 or more')
    const d = toPlaces(dec(total), Math.max(places, dec(total).scale))
    const each = d.n / BigInt(parts)
    const left = Number(d.n - each * BigInt(parts))
    return Array.from({ length: parts }, (_, i) =>
      text({ n: each + (i < Math.abs(left) ? BigInt(Math.sign(left)) : 0n), scale: d.scale }))
  },
  /** -1, 0 or 1. */
  compare(a: Amount, b: Amount): -1 | 0 | 1 {
    const d = plus(dec(a), { n: -dec(b).n, scale: dec(b).scale }).n
    return d < 0n ? -1 : d > 0n ? 1 : 0
  },
  /** For a `number` field. Throws when a number could not hold the amount exactly. */
  number(a: Amount): number | null {
    const d = read(a)
    if (!d) return null
    const n = Number(text(d))
    const back = Math.abs(n) <= Number.MAX_SAFE_INTEGER ? read(n) : null
    if (!back || plus(back, { n: -d.n, scale: d.scale }).n !== 0n) throw new Error(`${text(d)} has more digits than a number field keeps: store it as text`)
    return n
  },
  /** For a person: grouped as they are used to, "$1,234.50" with a `currency`, 2 places otherwise. */
  format(a: Amount, options: { currency?: string; places?: number } = {}): string {
    const d = read(a)
    if (!d) return ''
    const places = options.places ?? (options.currency
      ? new Intl.NumberFormat(undefined, { style: 'currency', currency: options.currency }).resolvedOptions().maximumFractionDigits ?? 2
      : 2)
    const shown = toPlaces(d, places)
    const whole = (shown.n < 0n ? -shown.n : shown.n) / 10n ** BigInt(places)
    const fraction = places ? text(shown).split('.')[1] : ''
    // Intl lays out a stand-in with the same sign; the digits are ours, so none passes through a float.
    const parts = new Intl.NumberFormat(undefined, {
      ...(options.currency ? { style: 'currency', currency: options.currency } : {}),
      minimumFractionDigits: places, maximumFractionDigits: places,
    }).formatToParts(shown.n < 0n ? -1 : 1)
    const grouped = new Intl.NumberFormat().format(whole)
    return parts.map((p) => (p.type === 'integer' ? grouped : p.type === 'fraction' ? fraction : p.value)).join('')
  },
}

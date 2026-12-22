const MIN = 60_000, HOUR = 60 * MIN, DAY = 24 * HOUR
const STEPS = [MIN, 5 * MIN, 10 * MIN, 15 * MIN, 30 * MIN, HOUR, 2 * HOUR, 3 * HOUR, 6 * HOUR, 12 * HOUR, DAY, 2 * DAY, 7 * DAY]

/** Round moments of the viewer's own clock across a range, at most `most` of them. */
export function timeTicks(startMs: number, endMs: number, most: number): number[] {
  const step = STEPS.find((s) => (endMs - startMs) / s <= most) ?? STEPS[STEPS.length - 1]
  const offset = new Date(startMs).getTimezoneOffset() * MIN
  const out: number[] = []
  for (let t = Math.ceil((startMs - offset) / step) * step + offset; t <= endMs; t += step) out.push(t)
  return out
}

/** A tick's words: the clock within two days, the day beyond. */
export function tickLabel(ms: number, spanMs: number): string {
  const d = new Date(ms)
  return spanMs > 2 * DAY
    ? d.toLocaleDateString(undefined, { month: 'short', day: 'numeric' })
    : d.toLocaleTimeString(undefined, { hour: '2-digit', minute: '2-digit' })
}

export function momentLabel(ms: number): string {
  return new Date(ms).toLocaleString(undefined, { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' })
}

/** Runs of points with no hole between them: a line is never drawn across missing time. */
export function unbroken<P extends { t: number }>(points: readonly P[], stepMs: number): P[][] {
  const out: P[][] = []
  for (const p of points) {
    const run = out[out.length - 1]
    if (run && p.t - run[run.length - 1].t <= stepMs * 1.5) run.push(p)
    else out.push([p])
  }
  return out
}

/** The stretches between the first point and `endMs` in which nothing was recorded. */
export function gaps(points: readonly { t: number }[], stepMs: number, endMs: number): { from: number; to: number }[] {
  const out: { from: number; to: number }[] = []
  points.forEach((p, i) => {
    const next = points[i + 1]?.t ?? endMs
    // The newest step may still be filling, and the box sends once a minute.
    if (next - p.t > stepMs * (i + 1 < points.length ? 1.5 : 3)) out.push({ from: p.t + stepMs, to: next })
  })
  return out
}

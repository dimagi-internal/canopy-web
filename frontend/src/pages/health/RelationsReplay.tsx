import { useEffect, useMemo, useState, type JSX } from 'react'

import { countsAt, NODE_STYLE, NODE_TYPES, type NodeType, type Timeline, type View } from './relationGraph'

// REPLAY: the relations graph as it grew over the window. Play runs the whole window in a few seconds whatever its
// length; the slider goes to any day. The graph itself is loaded and laid out once: this only says what time it is.

const STEPS = 90
const STEP_MS = 130

export function RelationsReplay({ view, time, at, onAt }: {
  view: View
  time: Timeline
  /** The moment shown; null is now, the whole graph. */
  at: number | null
  onAt: (at: number | null) => void
}): JSX.Element {
  const [playing, setPlaying] = useState(false)
  const step = Math.max(1, (time.end - time.start) / STEPS)
  const now = at ?? time.end
  const counts = useMemo(() => countsAt(view, time, now), [view, time, now])

  useEffect(() => {
    if (!playing) return
    const id = setTimeout(() => {
      const next = (at ?? time.start) + step
      if (next >= time.end) { setPlaying(false); onAt(null) } else onAt(next)
    }, STEP_MS)
    return () => clearTimeout(id)
  }, [playing, at, step, time, onAt])

  const toggle = () => {
    if (!playing && at === null) onAt(time.start)
    setPlaying(!playing)
  }
  return (
    <div className="flex flex-wrap items-center gap-x-3 gap-y-1 rounded-lg border border-border bg-card px-3 py-2 text-[12px]" data-testid="graph-replay">
      <button type="button" onClick={toggle}
              className="min-h-8 rounded-md border border-border bg-card px-3 font-medium text-foreground hover:bg-muted">
        {playing ? 'Pause' : at === null ? 'Replay' : 'Play'}
      </button>
      <input type="range" aria-label="Show the graph as it was" min={0} max={STEPS} step={1}
             value={Math.round((now - time.start) / step)}
             aria-valuetext={at === null ? 'Now' : day(at)}
             onChange={(e) => {
               setPlaying(false)
               const n = Number(e.target.value)
               onAt(n >= STEPS ? null : time.start + n * step)
             }}
             className="min-w-32 flex-1 accent-primary" />
      <b className="w-16 tabular-nums text-foreground">{at === null ? 'Now' : day(at)}</b>
      <span className="w-full text-muted-foreground sm:w-auto">
        {NODE_TYPES.filter((t) => t !== 'workspace' && counts[t]).map((t) => counted(counts[t]!, t)).join(' · ') || 'Nothing yet'}
      </span>
    </div>
  )
}

const counted = (n: number, t: NodeType) =>
  `${n} ${n !== 1 ? NODE_STYLE[t].label.toLowerCase() : t === 'output' ? 'learning output' : t}`

const day = (ms: number) => new Date(ms).toLocaleDateString(undefined, { month: 'short', day: 'numeric' })

import { useMemo, useSyncExternalStore, type JSX } from 'react'

import type { MachineTurnOut } from '@/api/machines'
import { PLOT_LEFT, PLOT_RIGHT, useWidth } from '@/components/timeChart/TimeChart'
import type { ChartSync } from '@/components/timeChart/timeRangeSelection'
import { lanes, most, peakOf, size } from './machineWords'

const ROW = 16

/** The turns under the charts' clock, each a bar from its start to its end. */
export function TurnLanes({ turns, startMs, endMs, sync, chosen, onChoose }: {
  turns: readonly MachineTurnOut[]
  startMs: number
  endMs: number
  sync: ChartSync
  chosen: string | null
  onChoose: (id: string | null) => void
}): JSX.Element | null {
  const [box, width] = useWidth()
  const { hover } = useSyncExternalStore(sync.subscribe, sync.get, sync.get)
  const plot = width - PLOT_LEFT - PLOT_RIGHT
  const x = (t: number) => PLOT_LEFT + (Math.min(endMs, Math.max(startMs, t)) - startMs) / Math.max(1, endMs - startMs) * plot
  // A turn shorter than three pixels is drawn three wide, so it takes its row for that long.
  const least = 4 * (endMs - startMs) / Math.max(1, plot)
  const rows = useMemo(() => lanes(turns.map((turn) => {
    const from = Date.parse(turn.started_at)
    return { turn, from, to: Math.max(from + least, turn.finished_at ? Date.parse(turn.finished_at) : endMs) }
  })), [turns, endMs, least])
  const top = most(turns.map(peakOf))
  if (!turns.length) return null
  return (
    <div ref={box} className="relative" style={{ height: rows.length * ROW }} data-testid="turn-lanes">
      {rows.flatMap((row, i) => row.map(({ turn, from, to }) => {
        const w = Math.max(3, x(to) - x(from) - 1)
        const mb = peakOf(turn)
        const said = `${turn.agent || 'No agent'}, ${mb ? size(mb) : 'not measured'}${turn.title ? `: ${turn.title}` : ''}`
        return (
          <button key={turn.id} type="button" title={said} aria-label={said} aria-pressed={turn.id === chosen}
                  onClick={() => onChoose(turn.id === chosen ? null : turn.id)}
                  className={`absolute overflow-hidden rounded-[3px] text-left ${turn.id === chosen ? 'ring-2 ring-foreground' : 'hover:ring-1 hover:ring-foreground-secondary'}`}
                  style={{ left: x(from), width: w, top: i * ROW, height: ROW - 2 }}>
            {/* Not measured is an outline: it must not read as "held little". */}
            <span aria-hidden="true" className={`absolute inset-0 rounded-[3px] ${mb ? 'bg-info' : 'border border-border'}`}
                  style={mb ? { opacity: 0.2 + 0.6 * (mb / (top || 1)) } : undefined} />
            {w > 60 && <span className="relative block truncate px-1 text-[10px] leading-[14px] text-foreground">{turn.agent}{mb ? ` ${size(mb)}` : ''}</span>}
          </button>
        )
      }))}
      {hover !== null && <span aria-hidden="true" className="pointer-events-none absolute inset-y-0 w-px bg-foreground-secondary" style={{ left: x(hover) }} />}
    </div>
  )
}

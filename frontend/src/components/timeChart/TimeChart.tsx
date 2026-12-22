import { useEffect, useRef, useState, useSyncExternalStore, type JSX, type KeyboardEvent } from 'react'

import { useTimeRangeSelect, type ChartSync, type TimeSelection } from './timeRangeSelection'
import { gaps, momentLabel, tickLabel, timeTicks, unbroken } from './timeScale'

/** Where the plot sits inside the chart's box; what is drawn under a chart lines up by these. */
export const PLOT_LEFT = 52
export const PLOT_RIGHT = 10

export interface ChartPoint { t: number; v: Record<string, number | null | undefined> }

/** One line. `stroke` and `fill` are token classes (`stroke-info`), never raw colours. */
export interface ChartSeries { key: string; label: string; stroke: string; fill?: string }

interface Props {
  title: string
  points: readonly ChartPoint[]
  series: readonly ChartSeries[]
  startMs: number
  endMs: number
  stepMs: number
  /** Top of the axis. */
  max: number
  format: (n: number) => string
  sync: ChartSync
  /** Draw the series on top of each other as filled layers, first at the bottom. */
  stacked?: boolean
  /** A line across the plot at a value that matters (a limit). */
  limit?: { value: number; label: string }
  /** Moments to mark (a process killed). */
  marks?: readonly { t: number; label: string }[]
  onSelect?: (range: TimeSelection) => void
  height?: number
  /** Shade the time nothing was recorded in. Off for a thing that simply was not running then. */
  shadeGaps?: boolean
  /** What the caption says while nothing is pointed at. */
  summary?: string
}

export function useWidth(): [React.RefObject<HTMLDivElement | null>, number] {
  const ref = useRef<HTMLDivElement>(null)
  const [width, setWidth] = useState(640)
  useEffect(() => {
    if (!ref.current || typeof ResizeObserver === 'undefined') return
    const ro = new ResizeObserver(([e]) => setWidth(Math.max(160, Math.round(e.contentRect.width))))
    ro.observe(ref.current)
    return () => ro.disconnect()
  }, [])
  return [ref, width]
}

/** Values over time on one axis. Pointing at a moment reads it out in the caption of every
 *  chart sharing `sync`; dragging across chooses that range. Arrow keys move the moment.
 *  Time in which nothing was recorded is shaded, never drawn through. */
export function TimeChart({
  title, points, series, startMs, endMs, stepMs, max, format, sync, stacked = false, limit, marks = [], onSelect,
  height = 120, shadeGaps = true, summary,
}: Props): JSX.Element {
  const [box, width] = useWidth()
  const { hover: pointed, selection } = useSyncExternalStore(sync.subscribe, sync.get, sync.get)
  // A chart of a shorter time says nothing about a moment outside it.
  const hover = pointed !== null && pointed >= startMs && pointed <= endMs ? pointed : null
  const top = 6, bottom = height - 18
  const right = width - PLOT_RIGHT
  const span = Math.max(1, endMs - startMs)
  const x = (t: number) => PLOT_LEFT + (Math.min(endMs, Math.max(startMs, t)) - startMs) / span * (right - PLOT_LEFT)
  const y = (v: number) => bottom - Math.min(1, Math.max(0, v / (max || 1))) * (bottom - top)
  const onPointerDown = useTimeRangeSelect({ startMs, endMs, startX: PLOT_LEFT, endX: right }, sync, onSelect)

  const nearest = (t: number) => points.reduce<ChartPoint | null>(
    (best, p) => (!best || Math.abs(p.t - t) < Math.abs(best.t - t) ? p : best), null)
  const at = hover === null ? null : nearest(hover)
  const shown = at && Math.abs(at.t - hover!) <= stepMs * 1.5 ? at : null
  const point = (clientX: number, svg: SVGSVGElement) => {
    const px = clientX - svg.getBoundingClientRect().left
    const t = startMs + (px - PLOT_LEFT) / Math.max(1, right - PLOT_LEFT) * span
    sync.set({ hover: t < startMs || t > endMs ? null : t })
  }
  const onKey = (e: KeyboardEvent) => {
    const by = e.key === 'ArrowLeft' ? -1 : e.key === 'ArrowRight' ? 1 : 0
    if (!by || !points.length) return
    e.preventDefault()
    const i = shown ? points.indexOf(shown) + by : by < 0 ? points.length - 1 : 0
    sync.set({ hover: points[Math.min(points.length - 1, Math.max(0, i))].t })
  }

  // A stacked layer sits on the ones before it.
  const upTo = (p: ChartPoint, i: number) =>
    stacked ? series.slice(0, i + 1).reduce((n, s) => n + (p.v[s.key] ?? 0), 0) : p.v[series[i].key]
  const paths = series.map((s, i) => {
    const runs = unbroken(points.filter((p) => p.v[s.key] != null), stepMs)
    const line = runs.map((run) => {
      const pts = run.map((p) => `${x(p.t).toFixed(1)},${y(upTo(p, i) ?? 0).toFixed(1)}`)
      // One lone sample is still seen: a dash one step wide.
      if (run.length === 1) pts.push(`${Math.max(x(run[0].t + stepMs), x(run[0].t) + 2).toFixed(1)},${pts[0].split(',')[1]}`)
      return `M${pts.join('L')}`
    }).join('')
    const area = !s.fill ? '' : runs.map((run) => {
      const last = run.length === 1 ? Math.max(x(run[0].t + stepMs), x(run[0].t) + 2) : x(run[run.length - 1].t)
      const upper = [...run.map((p) => `${x(p.t).toFixed(1)},${y(upTo(p, i) ?? 0).toFixed(1)}`),
        ...(run.length === 1 ? [`${last.toFixed(1)},${y(upTo(run[0], i) ?? 0).toFixed(1)}`] : [])]
      const floor = (p: ChartPoint) => y(stacked && i > 0 ? upTo(p, i - 1) ?? 0 : 0).toFixed(1)
      const lower = [`${last.toFixed(1)},${floor(run[run.length - 1])}`,
        ...[...run].reverse().map((p) => `${x(p.t).toFixed(1)},${floor(p)}`)]
      return `M${[...upper, ...lower].join('L')}Z`
    }).join('')
    return { s, line, area }
  })
  const ticks = timeTicks(startMs, endMs, Math.max(2, Math.floor((right - PLOT_LEFT) / 90)))
  const holes = shadeGaps ? gaps(points, stepMs, endMs) : []
  const say = (v: number | null | undefined) => (v == null ? '—' : format(v))

  return (
    <figure className="m-0" data-testid={`time-chart-${title}`}>
      <figcaption className="flex min-h-5 flex-wrap items-baseline justify-between gap-x-3 text-[12px]">
        <span className="font-medium text-foreground">{title}</span>
        <span className="flex flex-wrap items-baseline gap-x-3 tabular-nums text-muted-foreground" aria-live="off">
          {hover !== null
            ? <span>{shown ? momentLabel(shown.t) : `${momentLabel(hover)}: nothing recorded`}</span>
            : summary && <span>{summary}</span>}
          {(series.length > 1 || shown) && series.map((s) => (
            <span key={s.key} className="inline-flex items-center gap-1">
              <svg width="10" height="8" aria-hidden="true"><line x1="0" x2="10" y1="4" y2="4" strokeWidth="2.5" className={s.stroke} /></svg>
              {shown && <span className="font-medium text-foreground">{say(shown.v[s.key])}</span>}
              {s.label}
            </span>
          ))}
        </span>
      </figcaption>
      <div ref={box}>
        <svg width={width} height={height} role="img" tabIndex={0} aria-label={`${title}. ${summary ?? ''} Arrow keys read it out.`}
             className={`block max-w-full outline-none focus-visible:ring-1 focus-visible:ring-ring ${onSelect ? 'cursor-crosshair' : ''}`}
             style={{ touchAction: 'pan-y' }} onKeyDown={onKey} onPointerDown={onPointerDown}
             onPointerMove={(e) => point(e.clientX, e.currentTarget)} onPointerLeave={() => sync.set({ hover: null })}
             onBlur={() => sync.set({ hover: null })}>
          {holes.map((g) => (
            <rect key={g.from} x={x(g.from)} width={Math.max(0, x(g.to) - x(g.from))} y={top} height={bottom - top}
                  className="fill-muted" data-testid="time-chart-gap"><title>Nothing recorded</title></rect>
          ))}
          {[0, max / 2, max].map((v) => (
            <g key={v}>
              <line x1={PLOT_LEFT} x2={right} y1={y(v)} y2={y(v)} className="stroke-border" />
              <text x={PLOT_LEFT - 6} y={y(v) + 3} textAnchor="end" className="fill-muted-foreground text-[10px] tabular-nums">{format(v)}</text>
            </g>
          ))}
          {ticks.map((t) => (
            <text key={t} x={x(t)} y={height - 4} textAnchor="middle" className="fill-muted-foreground text-[10px] tabular-nums">
              {tickLabel(t, span)}
            </text>
          ))}
          {paths.map(({ s, area }) => area && <path key={s.key} d={area} className={s.fill} opacity={0.35} />)}
          {paths.map(({ s, line }) => line && (
            <path key={s.key} d={line} fill="none" strokeWidth={1.75} strokeLinejoin="round" className={s.stroke} />
          ))}
          {limit && limit.value <= max && (
            <g>
              <line x1={PLOT_LEFT} x2={right} y1={y(limit.value)} y2={y(limit.value)} strokeDasharray="4 3" className="stroke-destructive" />
              <text x={right} y={y(limit.value) + 11} textAnchor="end" className="fill-foreground-secondary text-[10px]">{limit.label}</text>
            </g>
          )}
          {marks.map((m) => (
            <g key={m.t} className="stroke-destructive">
              <line x1={x(m.t)} x2={x(m.t)} y1={top} y2={bottom} strokeWidth={1.5} />
              <text x={x(m.t) + 4} y={top + 9} stroke="none" className="fill-foreground text-[10px]">{m.label}</text>
            </g>
          ))}
          {selection && (
            <rect x={x(selection.startMs)} width={x(selection.endMs) - x(selection.startMs)} y={top} height={bottom - top}
                  className="fill-info" opacity={0.18} />
          )}
          {hover !== null && (
            <line x1={x(shown?.t ?? hover)} x2={x(shown?.t ?? hover)} y1={top} y2={bottom} className="stroke-foreground-secondary" />
          )}
        </svg>
      </div>
    </figure>
  )
}

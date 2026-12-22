/**
 * Dragging across a time chart to choose a range, and the state charts share so one
 * drag (or one hover) shows on all of them.
 *
 * Adapted from Langfuse (github.com/langfuse/langfuse, commit eab3593,
 * web/src/components/design-system/charts/internal/timeRangeSelectionMath.pure.ts and
 * useChartTimeRangeSelect.pure.tsx), used under the MIT licence:
 *
 * Copyright (c) 2023-2026 ClickHouse, Inc.
 *
 * Permission is hereby granted, free of charge, to any person obtaining a copy
 * of this software and associated documentation files (the "Software"), to deal
 * in the Software without restriction, including without limitation the rights
 * to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
 * copies of the Software, and to permit persons to whom the Software is
 * furnished to do so, subject to the following conditions:
 *
 * The above copyright notice and this permission notice shall be included in all
 * copies or substantial portions of the Software.
 *
 * THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
 * IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
 * FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
 * AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
 * LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
 * OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
 * SOFTWARE.
 */
import { useCallback, useEffect, useRef, type PointerEvent as ReactPointerEvent } from 'react'

/** Pointer travel before a drag becomes a selection. */
const MIN_DRAG_PX = 10

/** A plot's time range and where it is drawn, in CSS pixels. */
export interface TimeExtent { startMs: number; endMs: number; startX: number; endX: number }
export interface TimeSelection { startMs: number; endMs: number }

/** A drag selects once it is mostly horizontal; a mostly vertical one is the page scrolling. */
export function gestureIntent(dx: number, dy: number): 'pending' | 'select' | 'scroll' {
  const h = Math.abs(dx), v = Math.abs(dy)
  if (h < MIN_DRAG_PX && v < MIN_DRAG_PX) return 'pending'
  return h >= MIN_DRAG_PX && h >= v ? 'select' : 'scroll'
}

/** The time at a plot x, held inside the range. */
export function timeAtX(e: TimeExtent, x: number): number {
  const width = e.endX - e.startX
  if (!(width > 0) || e.endMs <= e.startMs) return e.startMs
  return e.startMs + Math.min(1, Math.max(0, (x - e.startX) / width)) * (e.endMs - e.startMs)
}

/** The range a drag covers; null for one too short, so a click never changes the range. */
export function selectionFromDrag(e: TimeExtent, originX: number, currentX: number): TimeSelection | null {
  if (Math.abs(currentX - originX) < MIN_DRAG_PX) return null
  const [a, b] = [Math.round(timeAtX(e, originX)), Math.round(timeAtX(e, currentX))].sort((x, y) => x - y)
  return b > a ? { startMs: a, endMs: b } : null
}

/** What charts drawn over one range share: the moment pointed at and the range being
 *  dragged. A store, so moving the pointer redraws the charts and not the page. */
export interface ChartSync {
  get: () => ChartSyncState
  set: (next: Partial<ChartSyncState>) => void
  subscribe: (listener: () => void) => () => void
}
export interface ChartSyncState { hover: number | null; selection: TimeSelection | null }

export function createChartSync(): ChartSync {
  let state: ChartSyncState = { hover: null, selection: null }
  const listeners = new Set<() => void>()
  return {
    get: () => state,
    set: (next) => {
      const s = { ...state, ...next }
      if (s.hover === state.hover && s.selection?.startMs === state.selection?.startMs
          && s.selection?.endMs === state.selection?.endMs) return
      state = s
      listeners.forEach((l) => l())
    },
    subscribe: (l) => {
      listeners.add(l)
      return () => { listeners.delete(l) }
    },
  }
}

/** The pointer handler of a plot. Escape abandons the drag; a vertical one scrolls. */
export function useTimeRangeSelect(
  extent: TimeExtent, sync: ChartSync, onSelect: ((range: TimeSelection) => void) | undefined,
): (event: ReactPointerEvent<SVGSVGElement>) => void {
  const now = useRef({ extent, sync, onSelect })
  now.current = { extent, sync, onSelect }
  const detachRef = useRef<(() => void) | null>(null)
  useEffect(() => () => detachRef.current?.(), [])

  return useCallback((event) => {
    if (!now.current.onSelect || event.button !== 0 || !event.isPrimary || detachRef.current) return
    const svg = event.currentTarget
    const { pointerId, clientX, clientY } = event
    const xOf = (cx: number) => cx - svg.getBoundingClientRect().left
    const originX = xOf(clientX)
    let selecting = false
    const range = (e: PointerEvent) => selectionFromDrag(now.current.extent, originX, xOf(e.clientX))

    const end = () => {
      now.current.sync.set({ selection: null })
      svg.removeEventListener('pointermove', onMove)
      svg.removeEventListener('pointerup', onUp)
      svg.removeEventListener('pointercancel', end)
      svg.removeEventListener('pointerleave', onLeave)
      window.removeEventListener('keydown', onKey)
      detachRef.current = null
      if (svg.hasPointerCapture?.(pointerId)) svg.releasePointerCapture(pointerId)
    }
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') end() }
    // Before the drag is captured, leaving the plot drops it.
    const onLeave = () => { if (!selecting) end() }
    const onMove = (e: PointerEvent) => {
      if (!selecting) {
        const intent = gestureIntent(e.clientX - clientX, e.clientY - clientY)
        if (intent === 'pending') return
        if (intent === 'scroll') return end()
        selecting = true
        svg.setPointerCapture?.(pointerId)
      }
      now.current.sync.set({ selection: range(e) })
    }
    const onUp = (e: PointerEvent) => {
      const chosen = selecting ? range(e) : null
      end()
      if (chosen) now.current.onSelect?.(chosen)
    }
    detachRef.current = end
    svg.addEventListener('pointermove', onMove)
    svg.addEventListener('pointerup', onUp)
    svg.addEventListener('pointercancel', end)
    svg.addEventListener('pointerleave', onLeave)
    window.addEventListener('keydown', onKey)
  }, [])
}

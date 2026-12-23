// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { TimeChart } from './TimeChart'
import { createChartSync, gestureIntent, selectionFromDrag } from './timeRangeSelection'
import { timeTicks, unbroken } from './timeScale'

afterEach(() => cleanup())

const MIN = 60_000
const at = (m: number, v: number | null) => ({ t: m * MIN, v: { a: v } })

describe('time in which nothing was recorded', () => {
  it('breaks the line', () => {
    const pts = [at(0, 1), at(1, 1), at(5, 1), at(6, 1)]
    expect(unbroken(pts, MIN).map((r) => r.length)).toEqual([2, 2])
  })
})

describe('dragging across a chart', () => {
  const extent = { startMs: 0, endMs: 1000, startX: 100, endX: 200 }
  it('chooses the range either way round, held inside the plot, and never from a click', () => {
    expect(selectionFromDrag(extent, 150, 120)).toEqual({ startMs: 200, endMs: 500 })
    expect(selectionFromDrag(extent, 150, 900)).toEqual({ startMs: 500, endMs: 1000 })
    expect(selectionFromDrag(extent, 150, 153)).toBeNull()
  })
  it('leaves a vertical drag to the page', () => {
    expect(gestureIntent(3, 3)).toBe('pending')
    expect(gestureIntent(20, 4)).toBe('select')
    expect(gestureIntent(4, 20)).toBe('scroll')
  })
})

it('puts ticks on the round moments of the viewer’s clock', () => {
  const ticks = timeTicks(Date.UTC(2026, 0, 1, 0, 7), Date.UTC(2026, 0, 1, 6, 0), 7)
  expect(ticks.length).toBeLessThanOrEqual(7)
  expect(ticks.every((t) => new Date(t).getMinutes() === 0)).toBe(true)
})

describe('TimeChart', () => {
  const props = {
    points: [at(0, 10), at(1, 20), at(2, null)], startMs: 0, endMs: 3 * MIN, stepMs: MIN, max: 40,
    format: (n: number) => `${n} MB`, series: [{ key: 'a', label: 'turns', stroke: 'stroke-info' }],
  }
  it('reads a moment out on every chart sharing the sync, by keyboard too', () => {
    const sync = createChartSync()
    render(<><TimeChart {...props} title="One" sync={sync} /><TimeChart {...props} title="Two" sync={sync} /></>)
    expect(screen.queryByText('20 MB', { selector: 'figcaption *' })).toBeNull()
    const svg = screen.getAllByRole('img')[0]
    fireEvent.keyDown(svg, { key: 'ArrowRight' })
    fireEvent.keyDown(svg, { key: 'ArrowRight' })
    expect(screen.getAllByText('20 MB', { selector: 'figcaption *' })).toHaveLength(2)
    fireEvent.keyDown(svg, { key: 'ArrowRight' })
    expect(screen.getAllByText('—')).toHaveLength(2)
  })
  it('keeps the same caption pieces when pointed at, so nothing below it moves', () => {
    render(<TimeChart {...props} title="One" sync={createChartSync()} />)
    const caption = document.querySelector('figcaption')!
    const shape = () => [...caption.querySelectorAll('*')].map((e) => `${e.tagName}.${e.getAttribute('class')}`)
    const before = shape()
    fireEvent.keyDown(screen.getByRole('img'), { key: 'ArrowRight' })
    expect(caption.textContent).toContain('10 MB')
    expect(shape()).toEqual(before)
  })
  it('labels marks that sit together once', () => {
    render(<TimeChart {...props} title="One" sync={createChartSync()}
                      marks={[{ t: 1000, label: 'killed' }, { t: 2000, label: 'killed' }, { t: 2 * MIN, label: 'killed' }]} />)
    expect(screen.getAllByText('killed')).toHaveLength(2)
  })
  it('hands over the range a drag covered, and none when it is abandoned', () => {
    const onSelect = vi.fn()
    render(<TimeChart {...props} title="One" sync={createChartSync()} onSelect={onSelect} />)
    const svg = screen.getByRole('img')
    const drag = (end: () => void) => {
      fireEvent.pointerDown(svg, { button: 0, isPrimary: true, clientX: 60, clientY: 5 })
      fireEvent.pointerMove(svg, { clientX: 300, clientY: 5 })
      end()
      fireEvent.pointerUp(svg, { clientX: 300, clientY: 5 })
    }
    drag(() => fireEvent.keyDown(window, { key: 'Escape' }))
    expect(onSelect).not.toHaveBeenCalled()
    drag(() => {})
    expect(onSelect).toHaveBeenCalledTimes(1)
  })
})

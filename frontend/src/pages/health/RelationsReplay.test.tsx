// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { useState } from 'react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { GraphNodeOut } from '@/api/workspaces'
import { RelationsReplay } from './RelationsReplay'
import { timeline } from './relationGraph'

const session = (id: string, first: string): GraphNodeOut => ({
  id: `session:${id}`, type: 'session', label: id, workspace: 'acme', ref: id, at: null, first, weight: 0, sensitive: false, status: '' })
const view = { nodes: [session('a', '2026-11-01T00:00:00Z'), session('b', '2026-12-10T12:00:00Z')], edges: [] }
const time = timeline(view, '2026-12-01T12:00:00Z', Date.parse('2026-12-21T12:00:00Z'))

function Harness() {
  const [at, setAt] = useState<number | null>(null)
  return <RelationsReplay view={view} time={time} at={at} onAt={setAt} />
}

beforeEach(() => vi.useFakeTimers())
afterEach(() => { cleanup(); vi.useRealTimers() })

const tick = (n: number) => { for (let i = 0; i < n; i++) act(() => vi.advanceTimersByTime(130)) }

describe('the replay control', () => {
  it('plays the window from its start and ends on now', () => {
    render(<Harness />)
    expect(screen.getByText('Now')).toBeTruthy()
    expect(screen.getByText('2 sessions')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Replay' }))
    expect(screen.getByText('1 session')).toBeTruthy()
    tick(50)
    expect(screen.getByText('2 sessions')).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Pause' })).toBeTruthy()
    tick(50)
    expect(screen.getByText('Now')).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Replay' })).toBeTruthy()
  })

  it('pauses where it is, goes on from there, and the slider goes anywhere', () => {
    render(<Harness />)
    const slider = screen.getByRole('slider') as HTMLInputElement
    fireEvent.click(screen.getByRole('button', { name: 'Replay' }))
    tick(10)
    fireEvent.click(screen.getByRole('button', { name: 'Pause' }))
    tick(10)
    expect(slider.value).toBe('10')
    fireEvent.click(screen.getByRole('button', { name: 'Play' }))
    tick(5)
    expect(slider.value).toBe('15')
    fireEvent.change(slider, { target: { value: '60' } })
    tick(5)
    expect(slider.value).toBe('60')
    fireEvent.change(slider, { target: { value: '90' } })
    expect(screen.getByText('Now')).toBeTruthy()
  })
})

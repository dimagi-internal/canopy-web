// @vitest-environment jsdom
import { renderHook } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { CHANNEL } from '@/dynamicViews/protocol'
import { IDLE_LOCK_MS, useIdleLock } from './useIdleLock'

const NEARLY = IDLE_LOCK_MS - 60_000
const fromFrame = (type: string) => window.dispatchEvent(new MessageEvent('message', { data: { channel: CHANNEL, type } }))

beforeEach(() => { vi.useFakeTimers() })
afterEach(() => { vi.useRealTimers() })

describe('an opened app key', () => {
  it('is forgotten once, after the page is left alone', () => {
    const lock = vi.fn()
    renderHook(() => useIdleLock(true, lock))
    vi.advanceTimersByTime(NEARLY)
    expect(lock).not.toHaveBeenCalled()
    vi.advanceTimersByTime(2 * IDLE_LOCK_MS)
    expect(lock).toHaveBeenCalledTimes(1)
  })

  it.each([
    ['a click', () => window.dispatchEvent(new Event('pointerdown'))],
    ['typing', () => window.dispatchEvent(new Event('keydown'))],
    ['a gesture inside the app’s frame', () => fromFrame('gesture')],
  ])('stays open after %s', (_what, use) => {
    const lock = vi.fn()
    renderHook(() => useIdleLock(true, lock))
    vi.advanceTimersByTime(NEARLY)
    use()
    vi.advanceTimersByTime(NEARLY)
    expect(lock).not.toHaveBeenCalled()
    vi.advanceTimersByTime(2 * 60_000)
    expect(lock).toHaveBeenCalledTimes(1)
  })

  it('is not kept open by a page that calls canopy on its own', () => {
    const lock = vi.fn()
    renderHook(() => useIdleLock(true, lock))
    vi.advanceTimersByTime(NEARLY)
    fromFrame('app')
    vi.advanceTimersByTime(2 * 60_000)
    expect(lock).toHaveBeenCalledTimes(1)
  })

  it('is forgotten as a laptop wakes, before the click that woke it counts', () => {
    const lock = vi.fn()
    renderHook(() => useIdleLock(true, lock))
    vi.setSystemTime(Date.now() + IDLE_LOCK_MS) // asleep: no timer ran
    window.dispatchEvent(new Event('pointerdown'))
    expect(lock).toHaveBeenCalledTimes(1)
  })

  it('has nothing to lock while no key is open', () => {
    const lock = vi.fn()
    renderHook(() => useIdleLock(false, lock))
    vi.advanceTimersByTime(2 * IDLE_LOCK_MS)
    expect(lock).not.toHaveBeenCalled()
  })
})

/** Test helpers for code that waits on timers (polls, retries, debounces). */
import { act } from '@testing-library/react'
import { vi } from 'vitest'

/**
 * Under `vi.useFakeTimers()`, move the clock on by `ms` and let every timer, promise and React
 * update that falls due run. Use it instead of a real wait for a poll or retry: a `waitFor`
 * whose timeout is barely above the interval flakes on a loaded runner, and a real 3 s poll
 * costs 3 s per test. `passTime(0)` just settles what is already due (an initial fetch).
 *
 * Testing Library's `waitFor`/`findBy` do not advance vitest's fake clock; after `passTime`,
 * assert synchronously.
 */
export async function passTime(ms: number): Promise<void> {
  await act(async () => { await vi.advanceTimersByTimeAsync(ms) })
}

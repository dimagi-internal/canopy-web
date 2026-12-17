/**
 * The slow-runner model: every promise a `vi.fn()` / `vi.spyOn()` mock returns settles `ms` later.
 *
 * A loaded CI runner makes a mocked API answer late; on a fast laptop it answers in the same
 * tick. A test that clicks right after "the mock was called" — while the component is still busy
 * and its control disabled — passes locally and flakes in the merge queue. Under this model it
 * fails every time, so the race is found before it ejects a run.
 *
 * Opt-in: `VITEST_SLOW_MOCKS_MS=300 npx vitest run <files>` (vitest.setup.ts installs it). A test
 * that fails only under the model has a race: wait for what the person would see (`enabled`,
 * `openMenu`, a `findBy`), never for a mock call alone. A check that is microtask-ordered with
 * instant mocks (a call count read right after `waitFor`) can also trip it; that is not a race.
 *
 * While fake timers are on the delay is skipped (a fake-timer test drives time itself).
 */
import { vi, type Mock } from 'vitest'

type Impl = (...args: unknown[]) => unknown

export function installSlowMocks(ms: number): void {
  // Captured now, before any test can swap in fake timers.
  const realSetTimeout = globalThis.setTimeout
  const later = <T>(settle: () => T): Promise<T> =>
    new Promise((resolve, reject) => {
      realSetTimeout(() => {
        try { resolve(settle()) } catch (e) { reject(e) }
      }, ms)
    })

  const slow = (impl: Impl | undefined): Impl | undefined => {
    if (!impl) return impl
    return function (this: unknown, ...args: unknown[]) {
      const out = impl.apply(this, args)
      if (vi.isFakeTimers() || !out || typeof (out as PromiseLike<unknown>).then !== 'function') return out
      return (out as PromiseLike<unknown>).then(
        (v) => later(() => v),
        (e) => later(() => { throw e }),
      )
    }
  }

  const slowDown = (mock: Mock): Mock => {
    const setImpl = mock.mockImplementation.bind(mock)
    const setOnce = mock.mockImplementationOnce.bind(mock)
    // mockResolvedValue, mockRejectedValue and their Once forms go through these two.
    mock.mockImplementation = (impl: Impl) => setImpl(slow(impl) as Impl)
    mock.mockImplementationOnce = (impl: Impl) => setOnce(slow(impl) as Impl)
    return mock
  }

  const fn = vi.fn.bind(vi)
  const spyOn = vi.spyOn.bind(vi)
  vi.fn = ((impl?: Impl) => slowDown(fn(slow(impl)))) as typeof vi.fn
  vi.spyOn = ((...args: Parameters<typeof vi.spyOn>) => slowDown(spyOn(...args) as Mock)) as typeof vi.spyOn
}

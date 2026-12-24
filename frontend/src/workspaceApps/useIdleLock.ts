import { useEffect, useRef } from 'react'
import { CHANNEL } from '@/dynamicViews/protocol'

/** An opened app key is forgotten after this long without a click, a key press or a scroll. */
export const IDLE_LOCK_MS = 15 * 60_000

/**
 * Call `lock` once nobody has used the page for `IDLE_LOCK_MS`, while `on`. The app's page is a sandboxed
 * frame whose events do not reach this window, so its `gesture` messages (dynamicViews/protocol.ts) count as
 * use; its own calls do not, or a page that refreshes itself would never lock. The clock is read, not a
 * long timer trusted: a laptop that slept locks as it wakes, before the click that woke it counts.
 */
export function useIdleLock(on: boolean, lock: () => void): void {
  const run = useRef(lock)
  run.current = lock
  useEffect(() => {
    if (!on) return
    let last = Date.now()
    let done = false
    const check = () => {
      if (!done && Date.now() - last >= IDLE_LOCK_MS) {
        done = true
        run.current()
      }
      return done
    }
    const used = () => { if (!check()) last = Date.now() }
    const message = (e: MessageEvent) => {
      const d = e.data as { channel?: unknown; type?: unknown } | null
      if (d?.channel === CHANNEL && d.type === 'gesture') used()
    }
    const listening = { capture: true, passive: true } as const
    const events = ['pointerdown', 'keydown', 'scroll'] as const
    events.forEach((n) => window.addEventListener(n, used, listening))
    window.addEventListener('message', message)
    document.addEventListener('visibilitychange', check)
    const timer = setInterval(check, 10_000)
    return () => {
      events.forEach((n) => window.removeEventListener(n, used, listening))
      window.removeEventListener('message', message)
      document.removeEventListener('visibilitychange', check)
      clearInterval(timer)
    }
  }, [on])
}

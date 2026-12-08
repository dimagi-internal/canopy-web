import { useEffect, useRef, useState, useSyncExternalStore } from 'react'
import { matchPath } from 'react-router-dom'

/**
 * Canopy's chrome around an app page: the shell's top bar (`AppLayout`) and the app's own header
 * (`AppHeader`). A member page whose manifest says `"chrome": "collapsible"` lets both fold away:
 *
 * - scrolling down past the top slides the top bar away and the app header sticks as a thin bar;
 *   scrolling up brings the top bar back (`nextAway`);
 * - the header's toggle folds the top bar away for good, and canopy remembers that per app
 *   (`foldedKey`), until the toggle brings it back.
 *
 * The page owns the state (it knows its manifest); `AppLayout` only reads it, so every other page
 * keeps its header whatever this says.
 */

export interface ChromeState {
  /** The current page lets canopy's chrome collapse. */
  collapsible: boolean
  /** The person folded the top bar away with the toggle (remembered per app). */
  folded: boolean
  /** Scrolled down: the top bar has slid away for now. */
  away: boolean
}

const OFF: ChromeState = { collapsible: false, folded: false, away: false }
let state: ChromeState = OFF
const listeners = new Set<() => void>()

export function setAppChrome(next: Partial<ChromeState> | null): void {
  const merged = next === null ? OFF : { ...state, ...next }
  if (merged.collapsible === state.collapsible && merged.folded === state.folded && merged.away === state.away) return
  state = merged
  for (const l of listeners) l()
}

function subscribe(l: () => void) {
  listeners.add(l)
  return () => listeners.delete(l)
}

export function useAppChrome(): ChromeState {
  return useSyncExternalStore(subscribe, () => state, () => OFF)
}

/** The per-app memory of the toggle. */
export const foldedKey = (workspace: string, app: string) => `canopy.appchrome.folded.${workspace}/${app}`

export function readFolded(workspace: string, app: string): boolean {
  try {
    return window.localStorage.getItem(foldedKey(workspace, app)) === '1'
  } catch {
    return false
  }
}

export function writeFolded(workspace: string, app: string, folded: boolean): void {
  try {
    if (folded) window.localStorage.setItem(foldedKey(workspace, app), '1')
    else window.localStorage.removeItem(foldedKey(workspace, app))
  } catch {
    // storage disabled: the choice lasts for this tab only
  }
}

/** Below this many px from the top the bar is always shown; past it, the direction decides. */
export const SCROLL_TOP = 64
/** A smaller move than this either way changes nothing (a trackpad's jitter). */
export const SCROLL_SLOP = 6

/** Whether the top bar is away after the page scrolled from `prevY` to `y`. */
export function nextAway(away: boolean, prevY: number, y: number): boolean {
  if (y <= SCROLL_TOP) return false
  if (y - prevY > SCROLL_SLOP) return true
  if (prevY - y > SCROLL_SLOP) return false
  return away
}

/** Tracks the window's scroll while `enabled`, and says whether the bar is away. */
export function useScrollAway(enabled: boolean): boolean {
  const [away, setAway] = useState(false)
  const last = useRef(0)
  useEffect(() => {
    if (!enabled) {
      setAway(false)
      return
    }
    last.current = window.scrollY
    let frame = 0
    const onScroll = () => {
      if (frame) return
      frame = window.requestAnimationFrame(() => {
        frame = 0
        const y = window.scrollY
        const prev = last.current
        // Only a move past the slop counts as the new start, so a slow scroll still adds up.
        if (Math.abs(y - prev) > SCROLL_SLOP || y <= SCROLL_TOP) last.current = y
        setAway((a) => nextAway(a, prev, y))
      })
    }
    window.addEventListener('scroll', onScroll, { passive: true })
    return () => {
      window.removeEventListener('scroll', onScroll)
      if (frame) window.cancelAnimationFrame(frame)
    }
  }, [enabled])
  return away
}

/**
 * An installed app's page (`/w/:ws/apps/:appKey/:page?`), not the apps list, the store, a personal
 * app or the customize page: the address `AppLayout` gives the whole width, unpadded.
 */
export function isAppPagePath(pathname: string): boolean {
  const m = matchPath({ path: '/w/:workspace/apps/:appKey/:page?', end: true }, pathname)
  if (!m) return false
  const { appKey, page } = m.params
  if (appKey === 'store' || appKey === 'personal') return false
  return page !== 'customize'
}

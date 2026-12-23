import { useEffect } from 'react'
import { useLocation } from 'react-router-dom'

/** How long to wait for a section that loads its own data to be drawn. */
const GIVE_UP_MS = 3000

/**
 * Bring the section a link names (`#project-checkins`) into view once it is drawn. The browser
 * only looks when the page first loads, before a tab's data has arrived. `ready`: the page has
 * drawn its frame.
 */
export function useScrollToHash(ready = true): void {
  const { hash, pathname, key } = useLocation()
  useEffect(() => {
    const id = decodeURIComponent(hash.replace(/^#/, ''))
    if (!ready || !id) return
    const until = Date.now() + GIVE_UP_MS
    let timer: ReturnType<typeof setTimeout>
    const look = () => {
      const el = document.getElementById(id)
      if (el) el.scrollIntoView?.({ block: 'start' })
      else if (Date.now() < until) timer = setTimeout(look, 100)
    }
    timer = setTimeout(look, 0)
    return () => clearTimeout(timer)
  }, [ready, hash, pathname, key])
}

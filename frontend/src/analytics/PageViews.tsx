import { useEffect } from 'react'
import { useLocation } from 'react-router-dom'

import { flushPageViews, notePageView } from './pageViews'

const FLUSH_MS = 60_000

/** Notes each page the signed-in person opens and sends the batch every minute and when the tab is hidden. */
export function PageViews({ workspace }: { workspace: string | null }): null {
  const { pathname } = useLocation()
  useEffect(() => { notePageView(pathname, workspace) }, [pathname, workspace])
  useEffect(() => {
    const t = window.setInterval(() => { void flushPageViews() }, FLUSH_MS)
    const hide = () => { if (document.visibilityState === 'hidden') void flushPageViews() }
    document.addEventListener('visibilitychange', hide)
    return () => { window.clearInterval(t); document.removeEventListener('visibilitychange', hide) }
  }, [])
  return null
}

import { Link } from 'react-router-dom'
import { ChevronLeft, Menu } from 'lucide-react'
import { clsx } from 'clsx'
import { setAppBarHidden, useAppBarHidden } from '@/components/AppLayout/appBarStore'
import { useScopedPath } from '@/lib/scopedLinks'

const BUTTON =
  'flex h-8 w-8 shrink-0 items-center justify-center rounded text-muted-foreground hover:bg-muted hover:text-foreground'

/**
 * A phone's way around the standalone chat (`/w/:ws/sessions/:id`): back to the
 * session list, and fold the app bar away for room (its ☰ brings it back).
 * Hidden from `md` up, where the app bar's own Sessions link is in reach.
 */
export function PhoneChatNav() {
  const scoped = useScopedPath()
  const appBarHidden = useAppBarHidden()
  return (
    <div className="-ml-2 flex shrink-0 items-center md:hidden">
      <Link to={scoped('/sessions')} aria-label="All sessions" title="All sessions" data-testid="chat-phone-back" className={BUTTON}>
        <ChevronLeft className="h-4 w-4" aria-hidden />
      </Link>
      <button
        type="button"
        onClick={() => setAppBarHidden(!appBarHidden)}
        aria-pressed={appBarHidden}
        aria-label={appBarHidden ? 'Show the app bar' : 'Hide the app bar'}
        title={appBarHidden ? 'Show the app bar' : 'Hide the app bar for more room'}
        data-testid="chat-phone-appbar"
        className={clsx(BUTTON, appBarHidden && 'text-foreground')}
      >
        <Menu className="h-4 w-4" aria-hidden />
      </button>
    </div>
  )
}

import { Link, useParams } from 'react-router-dom'
import { scopedPath } from '@/lib/scopedLinks'

/** A session this viewer cannot read at all — it does not exist, or it is private
 *  to someone else — and nothing was cached to show. A final state: no spinner, no
 *  "Reconnecting…", no composer to type into a conversation that is not there. The
 *  server's own reason stays one click away for whoever is debugging it. */
export function SessionUnavailable({ reason }: { reason: string }) {
  const { workspace } = useParams()
  const back = workspace ? scopedPath(workspace, '/sessions') : '/sessions'
  return (
    <div
      className="flex h-full flex-col items-center justify-center gap-3 p-8 text-center"
      data-testid="chat-unavailable"
    >
      <h1 className="text-base font-semibold text-foreground">This session isn’t available</h1>
      <p className="max-w-md text-sm text-muted-foreground">
        It doesn’t exist, or it’s private to someone else.
      </p>
      <Link to={back} className="text-sm font-medium text-primary hover:underline">
        Back to sessions
      </Link>
      <details className="max-w-md text-left text-xs text-muted-foreground">
        <summary className="cursor-pointer">Details</summary>
        <p className="mt-1 break-words">{reason}</p>
      </details>
    </div>
  )
}

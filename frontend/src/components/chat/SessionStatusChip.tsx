import type { TurnView } from 'canopy-ui/chat'
import { Link } from 'react-router-dom'
import { fleetMachineLabel, fleetMachinePath, type SessionRunnerFleet } from './runnerEligibility'

/**
 * The chat header's one word on the turn — "needs you", "running", "queued" —
 * from the kit's `useTurnView`, the same answer the transcript's activity line
 * and Stop read, so the header and the panel never disagree. With nothing
 * live it says where the session runs ("idle · Canopy cloud"), or the runner a
 * new session will start on. The bound runner reads as `runsIn` (a member's
 * "Canopy cloud" / "<owner>'s computer"), its name in the tooltip; a run held by
 * another runner is named as itself. A session on a runner fleet also says which
 * fleet and machine ("dimagi-fleet-1 · on 0728ee"), linked to that machine's page:
 * read from the session's current runner, so it follows a replacement.
 */
export function SessionStatusChip({
  view,
  boundRunner,
  requestedRunner,
  runsIn,
  fleet,
}: {
  view: TurnView
  /** The session's bound runner, for the idle line. */
  boundRunner?: string | null
  /** The runner a chat with no binding yet starts on. */
  requestedRunner?: string | null
  /** Where the bound runner is, in a member's words (`runsInLabel`). */
  runsIn?: string
  /** The fleet and machine the bound runner is (`SessionOut.runner_fleet`). */
  fleet?: SessionRunnerFleet | null
}) {
  const chip = statusChip({ view, boundRunner, requestedRunner, runsIn })
  if (!fleet || !chip) return chip
  return (
    <span className="flex min-w-0 items-center gap-1">
      {chip}
      <Link
        to={fleetMachinePath(fleet)}
        data-testid="chat-runner-fleet"
        title="This session's machine in its runner fleet"
        className="min-w-0 truncate text-[12px] text-muted-foreground hover:text-foreground hover:underline"
      >
        · {fleetMachineLabel(fleet)}
      </Link>
    </span>
  )
}

function statusChip({
  view,
  boundRunner,
  requestedRunner,
  runsIn,
}: {
  view: TurnView
  boundRunner?: string | null
  requestedRunner?: string | null
  runsIn?: string
}) {
  const where = (name: string) => (runsIn && name === boundRunner ? runsIn : name)
  const title = view.runner || boundRunner ? `Runner: ${view.runner || boundRunner}` : undefined
  const on = view.runner ? ` · ${where(view.runner)}` : ''
  if (view.phase === 'blocked') {
    return (
      <span data-testid="turn-phase" data-phase="blocked" title={title} className="flex min-w-0 items-center gap-1 text-[12px] font-medium text-warning">
        <span className="inline-block h-1.5 w-1.5 shrink-0 animate-pulse rounded-full bg-warning" />
        <span className="truncate">{view.label}{on}</span>
      </span>
    )
  }
  if (view.phase === 'working') {
    return (
      <span data-testid="turn-phase" data-phase="working" title={title} className="flex min-w-0 items-center gap-1 text-[12px] font-medium text-success">
        <span className="inline-block h-1.5 w-1.5 shrink-0 animate-pulse rounded-full bg-success" />
        <span className="truncate">{view.label}{on}</span>
      </span>
    )
  }
  if (view.phase === 'queued') {
    return (
      <span data-testid="turn-phase" data-phase="queued" title={title} className="flex min-w-0 items-center gap-1 text-[12px] font-medium text-muted-foreground">
        <span className="inline-block h-1.5 w-1.5 shrink-0 animate-pulse rounded-full bg-muted-foreground" />
        <span className="truncate">{view.label}{on}</span>
      </span>
    )
  }
  if (boundRunner) {
    return (
      <span data-testid="turn-phase" data-phase="idle" title={title} className="min-w-0 truncate text-[12px] text-muted-foreground">
        {view.label} · {where(boundRunner)}
      </span>
    )
  }
  if (requestedRunner) {
    return (
      <span data-testid="turn-phase" data-phase="idle" className="min-w-0 truncate text-[12px] text-muted-foreground">
        <span data-testid="chat-requested-runner">starts on {requestedRunner} with your first message</span>
      </span>
    )
  }
  return null
}

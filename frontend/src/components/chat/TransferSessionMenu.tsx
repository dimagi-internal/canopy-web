import { useState } from 'react'
import {
  Button,
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuTrigger,
} from 'canopy-ui/ui'
import { transferSession, type ChatSession, type TransferResult } from '@/api/chat'
import { listRunners, type RunnerOut } from '@/api/harness'
import {
  FLEET_VALUE_PREFIX,
  fleetMemberInService,
  fleetOptionLabel,
  groupFleets,
  machineOptionLabel,
  onlineSessionCapableRunners,
  parseRunnerChoice,
  runnerOptionLabel,
} from './runnerEligibility'
import { UNTITLED_SESSION } from './sessionDisplayTitle'

/**
 * "Transfer to…" — move a session onto another runner, picked from the
 * fleet. A thin UI over POST /{id}/transfer (apps/canopy_sessions/transfer_requests.py),
 * which already decides whether the move happens now or waits on the
 * target's administrator; this only has to offer a runner and show what
 * came back.
 *
 * Runners load lazily on first open rather than at panel mount — this sits
 * in a per-row list, and fetching the fleet once per row on every render
 * would be one request per session for data nobody asked to see yet.
 */
export function TransferSessionMenu({
  session,
  onResult,
}: {
  session: ChatSession
  onResult: (result: TransferResult | null, error: string | null) => void
}) {
  const [runners, setRunners] = useState<RunnerOut[] | null>(null)
  const [loading, setLoading] = useState(false)
  const [selectedRunnerId, setSelectedRunnerId] = useState('')
  const [brief, setBrief] = useState('')
  const [sending, setSending] = useState(false)
  // A runner fleet is one choice; its machines are listed only when asked for.
  const [showMachines, setShowMachines] = useState(false)

  // Unbound — nothing to move off of (services.request raises LookupError for
  // exactly this), and archived sessions refuse with a ValueError. Neither is
  // worth a round trip to discover.
  const disabled = !session.runner_name || session.status !== 'active'

  const options = onlineSessionCapableRunners(runners ?? [], session.runner_requirements).filter(
    (r) => r.name !== session.runner_name,
  )
  // Each runner by itself, each fleet once (its machine picked by the server, never
  // the one the session is on); machines that take no chat now are not offered.
  const entries = groupFleets(options, fleetMemberInService)

  const load = () => {
    if (runners !== null || loading) return
    setLoading(true)
    listRunners()
      .then(setRunners)
      .catch(() => setRunners([]))
      .finally(() => setLoading(false))
  }

  const reset = () => {
    setSelectedRunnerId('')
    setBrief('')
    setShowMachines(false)
  }

  const confirm = () => {
    if (!selectedRunnerId) return
    const { runnerId, fleetId } = parseRunnerChoice(selectedRunnerId)
    setSending(true)
    transferSession(session.id, fleetId ? { fleet: fleetId } : (runnerId ?? ''), brief)
      .then((result) => onResult(result, null))
      .catch((err: unknown) => onResult(null, err instanceof Error ? err.message : 'Could not transfer this session'))
      .finally(() => {
        setSending(false)
        reset()
      })
  }

  return (
    <DropdownMenu onOpenChange={(open: boolean) => { if (open) load(); else reset() }}>
      <DropdownMenuTrigger
        data-testid={`transfer-session-${session.id}`}
        aria-label={`Transfer ${session.title?.trim() || UNTITLED_SESSION} to another runner`}
        title={disabled ? 'Nothing to move — this session has no runner, or is archived' : 'Transfer to another runner'}
        disabled={disabled}
        className="shrink-0 px-2 text-muted-foreground hover:text-foreground disabled:opacity-40"
      >
        ⇄
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" className="w-64">
        <div className="flex flex-col gap-2 px-2 py-1.5" data-testid="transfer-picker">
          <label className="flex flex-col gap-1 text-[11px] text-muted-foreground">
            Move to
            <select
              value={selectedRunnerId}
              onChange={(e) => setSelectedRunnerId(e.target.value)}
              disabled={loading}
              className="rounded-md border border-input bg-input px-1.5 py-1 text-[12px] text-foreground"
              data-testid="transfer-runner-select"
            >
              <option value="">{loading ? 'Loading runners…' : 'Pick a runner'}</option>
              {entries.flatMap((e) =>
                e.kind === 'runner'
                  ? [<option key={e.runner.id} value={e.runner.id}>{runnerOptionLabel(e.runner)}</option>]
                  : [
                      <option key={`fleet-${e.fleet.id}`} value={`${FLEET_VALUE_PREFIX}${e.fleet.id}`}>
                        {fleetOptionLabel(e.fleet.name)}
                      </option>,
                      ...(showMachines
                        ? e.fleet.members.map((m) => (
                            <option key={m.id} value={m.id}>
                              {'\u00a0\u00a0\u00a0'}↳ {machineOptionLabel(m)}
                            </option>
                          ))
                        : []),
                    ],
              )}
            </select>
          </label>
          {entries.some((e) => e.kind === 'fleet') && (
            <button
              type="button"
              onClick={() => {
                const picked = options.find((r) => r.id === selectedRunnerId)
                if (showMachines && picked?.fleet_id) setSelectedRunnerId(`${FLEET_VALUE_PREFIX}${picked.fleet_id}`)
                setShowMachines((v) => !v)
              }}
              className="self-start text-[11px] text-muted-foreground hover:text-foreground"
              data-testid="transfer-machines"
            >
              {showMachines ? 'Hide machines' : 'Pick a machine…'}
            </button>
          )}
          {!loading && runners !== null && entries.length === 0 && (
            <p className="text-[11px] text-muted-foreground">
              No other online, session-capable runner is eligible.
            </p>
          )}
          <label className="flex flex-col gap-1 text-[11px] text-muted-foreground">
            Handoff note (optional)
            <textarea
              value={brief}
              onChange={(e) => setBrief(e.target.value)}
              placeholder="What the new runner needs to know"
              rows={2}
              className="resize-none rounded-md border border-input bg-input px-1.5 py-1 text-[12px] text-foreground"
              data-testid="transfer-brief"
            />
          </label>
          <Button size="sm" disabled={!selectedRunnerId || sending} onClick={confirm}>
            {sending ? 'Transferring…' : 'Transfer'}
          </Button>
        </div>
      </DropdownMenuContent>
    </DropdownMenu>
  )
}

export default TransferSessionMenu

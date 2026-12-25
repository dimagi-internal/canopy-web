import { useCallback, useEffect, useState, type JSX } from 'react'
import { Button, Loading } from 'canopy-ui/ui'
import { startDrill, listDrills, type DrillCheck, type RunnerDrillOut } from '@/api/drills'
import { relativeAge } from '@/lib/relativeAge'
import { Td, Th, Tr } from '@/components/DataTable'

// Per-agent readiness checks for one runner, shown on the runner's overview
// page (pages/runner/RunnerOverview.tsx). Loads the runner's drill outcomes,
// offers a "Check readiness" button that queues one drill turn per agent the
// caller may drill (POST /runners/:id/drill), and self-polls every 10s while
// any row is still pending. A drill resolves asynchronously: the drilled
// agent's own report callback, or its turn failing, sets the outcome
// (apps/harness/drills.py::start_drill).

const POLL_MS = 10_000
const PENDING_TIMEOUT_MS = 30 * 60 * 1000 // 30 minutes

type ChipInfo = { label: string; cls: string }

const CHIP: Record<'pass' | 'warn' | 'fail' | 'pending' | 'timed out', string> = {
  pass: 'bg-success/10 text-success border-success/30',
  warn: 'bg-warning/10 text-warning border-warning/30',
  fail: 'bg-destructive/10 text-destructive border-destructive/30',
  pending: 'bg-muted text-muted-foreground border-border',
  // A pending drill that has sat unresolved for 30+ minutes reads as failed —
  // client-side only, the row's actual `outcome` stays "pending" server-side
  // until a report callback (or the drill turn itself failing) resolves it.
  'timed out': 'bg-destructive/10 text-destructive border-destructive/30',
}

function chipFor(d: RunnerDrillOut, now: Date): ChipInfo {
  if (d.outcome === 'pending') {
    const startedMs = new Date(d.started_at).getTime()
    if (now.getTime() - startedMs > PENDING_TIMEOUT_MS) {
      return { label: 'timed out', cls: CHIP['timed out'] }
    }
    return { label: 'pending', cls: CHIP.pending }
  }
  if (d.outcome === 'pass') return { label: 'ready', cls: CHIP.pass }
  if (d.outcome === 'warn') return { label: 'works, with problems', cls: CHIP.warn }
  return { label: "can't run", cls: CHIP.fail }
}

const FIXED_BY: Record<DrillCheck['owner'], string> = {
  agent: "the agent's owner",
  machine: 'whoever looks after this machine',
  canopy: 'canopy',
}

// What needs someone's attention, worst first; what is fine is not listed.
function problemsOf(d: RunnerDrillOut): DrillCheck[] {
  return [
    ...d.checks.filter((c) => c.level === 'blocker'),
    ...d.checks.filter((c) => c.level === 'problem'),
  ]
}

function ageFor(d: RunnerDrillOut, now: Date): string {
  return relativeAge(d.finished_at ?? d.started_at, now, { seconds: false })
}

// A readable message for a failed drill call. drills.ts throws the shared
// ApiError, whose message is already the server's `detail`; an error whose
// message embeds a problem+json blob after "<what> failed: " (older callers)
// is still unpacked. Anything else shows its raw message.
function errorText(e: unknown): string {
  if (!(e instanceof Error)) return 'Readiness check failed'
  const idx = e.message.indexOf('{')
  if (idx >= 0) {
    try {
      const body = JSON.parse(e.message.slice(idx)) as { detail?: unknown; title?: unknown }
      if (typeof body.detail === 'string' && body.detail.trim()) return body.detail
      if (typeof body.title === 'string' && body.title.trim()) return body.title
    } catch {
      /* not JSON — fall through to the raw message */
    }
  }
  return e.message
}

export function RunnerDrills({ runnerId }: { runnerId: string }): JSX.Element {
  const [drills, setDrills] = useState<RunnerDrillOut[] | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [drilling, setDrilling] = useState(false)
  const [pollTick, setPollTick] = useState(0)

  const refresh = useCallback(async () => {
    try {
      const rows = await listDrills(runnerId)
      setDrills(rows)
      setError(null)
    } catch (e: unknown) {
      setError(errorText(e))
    } finally {
      setPollTick((t) => t + 1)
    }
  }, [runnerId])

  // Initial load + whenever the runner changes.
  useEffect(() => {
    let cancelled = false
    setDrills(null)
    setError(null)
    listDrills(runnerId)
      .then((rows) => {
        if (!cancelled) setDrills(rows)
      })
      .catch((e: unknown) => {
        if (!cancelled) {
          setError(errorText(e))
          setDrills([])
        }
      })
    return () => {
      cancelled = true
    }
  }, [runnerId])

  // Self-scheduling poll: while any row is still pending, queue one more
  // `refresh()` 10s out. Re-armed on every poll tick (whether the tick
  // succeeds or fails) via `pollTick`, and torn down the instant nothing is
  // pending anymore or the component unmounts.
  useEffect(() => {
    if (drills === null) return
    if (!drills.some((d) => d.outcome === 'pending')) return
    const t = setTimeout(() => {
      void refresh()
    }, POLL_MS)
    return () => clearTimeout(t)
  }, [drills, refresh, pollTick])

  const onDrill = async () => {
    setDrilling(true)
    setError(null)
    try {
      await startDrill(runnerId)
      await refresh()
    } catch (e: unknown) {
      setError(errorText(e))
    } finally {
      setDrilling(false)
    }
  }

  const now = new Date()

  return (
    <div className="flex flex-col gap-2" data-testid="runner-drills">
      <div className="flex items-center justify-between gap-2">
        <span className="text-[11px] uppercase tracking-wide text-muted-foreground">Readiness checks</span>
        <Button
          onClick={() => void onDrill()}
          disabled={drilling}
          size="xs" className="shrink-0"
          data-testid="drill-runner-button"
        >
          {drilling ? 'Checking…' : 'Check readiness'}
        </Button>
      </div>

      {error && (
        <p className="text-[12px] text-muted-foreground" data-testid="drill-error">
          {error}
        </p>
      )}

      {drills === null ? (
        <Loading rows={1} data-testid="runner-drills-loading" />
      ) : drills.length === 0 ? (
        <p className="text-[12px] text-muted-foreground">No readiness checks yet.</p>
      ) : (
        <div className="overflow-x-auto rounded-lg border border-border">
          <table className="w-full text-[12px]">
            <thead>
              <Tr rule="bottom" head="plain" className="bg-muted text-[10px] uppercase tracking-wide">
                <Th density="tight">Agent</Th>
                <Th density="tight">Outcome</Th>
                <Th density="tight">Age</Th>
                <Th density="tight">Summary</Th>
                <Th density="tight">Turn</Th>
              </Tr>
            </thead>
            <tbody>
              {drills.map((d) => {
                const chip = chipFor(d, now)
                return (
                  <Tr rule="bottom-last" key={d.id} data-testid={`drill-row-${d.id}`}>
                    <Td density="tight" tone="foreground">{d.agent_slug}</Td>
                    <Td density="tight">
                      <span
                        className={`rounded border px-1.5 py-0.5 text-[10px] ${chip.cls}`}
                        data-testid={`drill-outcome-${d.id}`}
                      >
                        {chip.label}
                      </span>
                    </Td>
                    <Td density="tight" tone="muted">{ageFor(d, now)}</Td>
                    {problemsOf(d).length > 0 ? (
                      <Td density="tight" tone="secondary" className="max-w-[28rem]">
                        <ul className="flex flex-col gap-1" data-testid={`drill-problems-${d.id}`}>
                          {problemsOf(d).map((c, i) => (
                            <li key={`${c.name}-${i}`}>
                              <span className="font-medium">{c.name}</span>
                              {c.detail && `: ${c.detail}`}{' '}
                              <span className="text-muted-foreground">(fixed by {FIXED_BY[c.owner]})</span>
                            </li>
                          ))}
                        </ul>
                      </Td>
                    ) : (
                      <Td density="tight" tone="secondary" className="max-w-[16rem] truncate" title={d.summary}>
                        {d.summary || '—'}
                      </Td>
                    )}
                    <Td density="tight" tone="muted">
                      {d.turn_id ? (
                        // No established single-turn-detail route exists yet (the
                        // agent "Turns" rail lists packaged AgentTurns, a
                        // different resource than this harness Turn id) — so
                        // render the short hash with the full id as a tooltip
                        // rather than a dead/misleading link.
                        <span className="cursor-help underline decoration-dotted" title={d.turn_id}>
                          {d.turn_id.slice(0, 8)}
                        </span>
                      ) : (
                        '—'
                      )}
                    </Td>
                  </Tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}
    </div>
  )
}

import { useCallback, useEffect, useState, type JSX } from 'react'
import { useOutletContext } from 'react-router-dom'
import { Button, Loading } from 'canopy-ui/ui'
import type { Trigger } from '@/api/triggers'
import { listTriggers, runTriggerNow, updateTrigger } from '@/api/triggers'
import type { AgentOutletContext } from '@/pages/AgentWorkspacePage'
import { describeCron } from '@/components/agents/cronDescribe'
import { relativeAge } from '@/lib/relativeAge'
import { TriggerEditor } from '@/components/agents/TriggerEditor'
import { Td, Th, Tr } from '@/components/DataTable'
import { PageHeader } from '@/components/PageHeader'

function StatusChip({ status }: { status: string }): JSX.Element {
  if (!status) return <span className="text-foreground-subtle">—</span>
  const tone =
    status === 'done'
      ? 'bg-success/10 text-success border-success/30'
      : status === 'missed' || status === 'failed' || status === 'lost' || status === 'cancelled'
        ? 'bg-warning/10 text-warning border-warning/30'
        : 'bg-info/10 text-info border-info/30'
  return <span className={`inline-flex rounded border px-1.5 py-0.5 text-[11px] ${tone}`}>{status}</span>
}

/** The day a paused schedule starts again, where the schedule lives. */
function pauseEnd(iso: string, timeZone: string): string {
  return new Date(iso).toLocaleDateString(undefined, { month: 'short', day: 'numeric', timeZone })
}

/** "When" for a trigger: its cadence, its one instant, or the mail that fires it. */
function describeWhen(row: Trigger): string {
  if (row.kind === 'inbound_mail') {
    return `Mail from ${row.sender_address}${row.subject_pattern ? `, subject ~ ${row.subject_pattern}` : ''}`
  }
  if (row.kind === 'mailbox') return `Any mail to ${row.mailbox_address}`
  if (row.run_once_at) {
    return `Once — ${new Date(row.run_once_at).toLocaleString(undefined, {
      month: 'short',
      day: 'numeric',
      hour: 'numeric',
      minute: '2-digit',
      timeZone: row.timezone,
    })}`
  }
  return describeCron(row.cron, row.timezone)
}

/**
 * "What starts this agent, and when?" in one scan. A dense table of its
 * TRIGGERS — schedules (a cadence or one instant) and inbound mail (alarm mail
 * from a bound sender) — each with its next fire time, its last outcome, who set
 * it up (it fires with their authority, never more), why it is stopped if its
 * creator lost that right, and the things a supervisor does: run a schedule
 * off-cycle, pause, or amend.
 */
export function TriggersSection(): JSX.Element {
  const { agent } = useOutletContext<AgentOutletContext>()
  const [rows, setRows] = useState<Trigger[] | null>(null)
  const [editing, setEditing] = useState<Trigger | 'new' | null>(null)
  const [busy, setBusy] = useState<number | null>(null)
  // Inline error string, the way TaskCard reports a failed board action.
  const [error, setError] = useState<string | null>(null)

  const load = useCallback(() => {
    return listTriggers(agent.slug)
      .then((items) => setRows(items))
      .catch(() => setRows([]))
  }, [agent.slug])

  useEffect(() => {
    setRows(null)
    void load()
  }, [agent.slug, load])

  async function onRunNow(id: number) {
    setBusy(id)
    setError(null)
    try {
      await runTriggerNow(agent.slug, id)
      await load()
    } catch (e) {
      // Without this the button just stops saying "Starting…" and the user is
      // left believing a run they never got was kicked off.
      setError(e instanceof Error ? e.message : 'Could not start that run.')
    } finally {
      setBusy(null)
    }
  }

  async function onToggle(row: Trigger) {
    setError(null)
    try {
      // Resuming one that is paused until a date ends that pause too.
      await updateTrigger(agent.slug, row.id, row.paused_until
        ? { enabled: true, paused_until: null }
        : { enabled: !row.enabled })
      await load()
    } catch (e) {
      // The row snaps back on reload; say why, or a failed pause reads as a
      // successful one until the trigger fires anyway.
      setError(e instanceof Error ? e.message : 'Could not change that trigger.')
    }
  }

  return (
    <div className="max-w-4xl px-6 py-8">
      <PageHeader
        title="Triggers"
        count={rows?.length}
        actions={
          <Button
            onClick={() => setEditing('new')}
            size="xs"
          >
            New trigger
          </Button>
        }
      />

      {error && <p className="mb-2 text-[11px] text-destructive">{error}</p>}

      {rows === null ? (!error && <Loading rows={5} />) : rows.length === 0 ? (
        <p className="text-[13px] text-muted-foreground">
          Nothing starts {agent.name} on its own yet. Add a trigger to start it on a cadence, or when
          mail arrives: from one sender (an alarm, CI), or from anybody at one of its addresses.
        </p>
      ) : (
        <div className="overflow-hidden rounded-lg border border-border bg-card">
          <table className="w-full text-[13px]">
            <thead>
              <Tr rule="bottom" head="small">
                <Th density="roomy" weight="normal">Trigger</Th>
                <Th density="roomy" weight="normal">When</Th>
                <Th density="roomy" weight="normal">Next</Th>
                <Th density="roomy" weight="normal">Last</Th>
                <Th density="roomy" weight="inherit" />
              </Tr>
            </thead>
            <tbody>
              {rows.map((row) => (
                <Tr rule="bottom-soft" key={row.id} className="last:border-0">
                  <Td density="roomy">
                    <span className={row.enabled ? 'text-foreground' : 'text-foreground-subtle'}>{row.name}</span>
                    {row.job && (
                      <span className="block text-[11px] text-muted-foreground">Job: {row.job} from {row.job_repo}</span>
                    )}
                    {row.job_may?.map((may) => (
                      <span key={may} className="block text-[11px] text-muted-foreground">May: {may}</span>
                    ))}
                    {row.kind === 'mailbox' && (
                      <span className="block text-[11px] text-muted-foreground">
                        {`${row.turns_today ?? 0} of ${row.daily_limit ?? 0} runs used in 24 hours`}
                        {row.mail_waiting ? ` · ${row.mail_waiting} waiting` : ''}
                      </span>
                    )}
                    {row.job && row.enabled && row.last_status === 'queued' && (
                      <span className="block text-[11px] text-warning">
                        Waiting for a cloud machine that can run jobs.
                      </span>
                    )}
                    {row.job && row.missed_reason && (
                      <span className="block text-[11px] text-warning">{row.missed_reason}</span>
                    )}
                    {row.created_by_email && (
                      <span className="block text-[11px] text-muted-foreground">
                        {row.created_via_agent ? `set up by ${row.created_via_agent} for ${row.created_by_email}` : `set up by ${row.created_by_email}`}
                      </span>
                    )}
                    {row.stopped && (
                      <span className="block text-[11px] text-destructive">Stopped: {row.stopped}</span>
                    )}
                  </Td>
                  <Td density="roomy" tone="secondary">{describeWhen(row)}</Td>
                  <Td density="roomy" tone="muted">
                    {!row.enabled
                      ? row.run_once_at && row.last_slot
                        ? 'done'
                        : 'paused'
                      : row.paused_until
                        ? `paused until ${pauseEnd(row.paused_until, row.timezone)}`
                        : row.kind !== 'cron'
                          ? 'on mail'
                          : row.next_runs?.[0]
                            ? relativeAge(row.next_runs[0], new Date(), { future: true, seconds: false })
                            : '—'}
                  </Td>
                  <Td density="roomy">
                    <StatusChip status={row.last_status} />
                  </Td>
                  <Td density="roomy" nowrap align="right">
                    {row.kind === 'cron' && (agent.is_admin || !row.job) && (
                      <Button
                        disabled={busy === row.id}
                        onClick={() => void onRunNow(row.id)}
                        variant="outline" size="xs"
                      >
                        {busy === row.id ? 'Starting…' : 'Run now'}
                      </Button>
                    )}
                    <Button
                      onClick={() => void onToggle(row)}
                      variant="outline" size="xs" className="ml-2"
                    >
                      {row.enabled && !row.paused_until ? 'Pause' : 'Resume'}
                    </Button>
                    <Button
                      onClick={() => setEditing(row)}
                      variant="outline" size="xs" className="ml-2"
                    >
                      Edit
                    </Button>
                  </Td>
                </Tr>
              ))}
            </tbody>
          </table>
        </div>
      )}

      {editing && (
        <TriggerEditor
          agentSlug={agent.slug}
          agentName={agent.name}
          canSetJob={agent.is_admin}
          agentClis={agent.clis}
          trigger={editing === 'new' ? null : editing}
          onClose={() => setEditing(null)}
          onSaved={() => {
            setEditing(null)
            void load()
          }}
        />
      )}
    </div>
  )
}

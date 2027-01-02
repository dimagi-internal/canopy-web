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
import { StatusChip } from '@/components/StatusChip'
import { useIsNarrow } from '@/hooks/useIsPhone'
import { approvalModeLabel } from '@/lib/vocabulary'

/** The day a paused schedule starts again, where the schedule lives. */
function pauseEnd(iso: string, timeZone: string): string {
  return new Date(iso).toLocaleDateString(undefined, { month: 'short', day: 'numeric', timeZone })
}

/** "When" for a trigger: its cadence, its one instant, or the mail that fires it. */
function describeWhen(row: Trigger): string {
  if (row.kind === 'inbound_mail') {
    return `Mail from ${row.sender_address}${row.subject_pattern ? `, when the subject matches ${row.subject_pattern}` : ''}`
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

/** When it next starts. */
function describeNext(row: Trigger): string {
  if (!row.enabled) return row.run_once_at && row.last_slot ? 'done' : 'paused'
  if (row.paused_until) return `paused until ${pauseEnd(row.paused_until, row.timezone)}`
  if (row.limit_until && row.mail_waiting && row.next_turn_at) return `about ${clock(row.next_turn_at)}`
  if (row.kind !== 'cron') return 'when mail arrives'
  return row.next_runs?.[0] ? relativeAge(row.next_runs[0], new Date(), { future: true, seconds: false }) : '—'
}

/** "14:20", or "Wed 14:20" on another day, on the reader's clock, in 24 hours like the schedules beside it. */
function clock(iso: string): string {
  const at = new Date(iso)
  const today = at.toDateString() === new Date().toDateString()
  return at.toLocaleString(undefined, { ...(today ? {} : { weekday: 'short' }), hour: '2-digit', minute: '2-digit', hourCycle: 'h23' })
}

const messages = (n: number) => `${n} message${n === 1 ? '' : 's'} waiting`

/** Where a mailbox trigger stands with its limit. At the limit nothing starts, whatever its last run did. */
function LimitLine({ row }: { row: Trigger }): JSX.Element {
  const used = `${row.turns_today ?? 0} of ${row.daily_limit ?? 0} runs used in the last 24 hours`
  const waiting = row.mail_waiting ?? 0
  if (!row.limit_until) return <span className="block">{waiting ? `${used} · ${messages(waiting)}` : used}</span>
  return (
    <span className="block text-warning">
      {waiting
        ? `Limit reached. ${messages(waiting)}${row.next_turn_at ? `, next run about ${clock(row.next_turn_at)}` : ''}`
        : `Limit reached: ${used}. New mail waits until about ${clock(row.limit_until)}`}
    </span>
  )
}

/** Whether its runs ask a person first. Acting on strangers' mail unasked is the one to notice. */
function ModeLine({ row, agentName }: { row: Trigger; agentName: string }): JSX.Element | null {
  if (!row.next_mode) return null
  const whose = row.kind === 'mailbox' && !row.turn_mode ? `, by ${agentName}'s own rules` : ''
  if (row.kind === 'mailbox' && row.next_mode === 'auto') {
    return <span className="block text-warning">{`Warning: answers anybody's mail without asking first${whose}`}</span>
  }
  return <span className="block">{`${approvalModeLabel(row.next_mode)}${whose}`}</span>
}

/** Everything a trigger's row says under its name, the same in the table and on a card. */
function Facts({ row, agentName }: { row: Trigger; agentName: string }): JSX.Element {
  return (
    <div className="text-[12px] text-muted-foreground">
      <ModeLine row={row} agentName={agentName} />
      {row.kind === 'mailbox' && <LimitLine row={row} />}
      {row.job && <span className="block">Job: {row.job} from {row.job_repo}</span>}
      {row.job_may?.map((may) => <span key={may} className="block">May: {may}</span>)}
      {row.job && row.enabled && row.last_status === 'queued' && (
        <span className="block text-warning">Waiting for a cloud machine that can run jobs.</span>
      )}
      {row.job && row.missed_reason && <span className="block text-warning">{row.missed_reason}</span>}
      {row.created_by_email && (
        <span className="block break-words">
          {row.created_via_agent ? `set up by ${row.created_via_agent} for ${row.created_by_email}` : `set up by ${row.created_by_email}`}
        </span>
      )}
      {row.close_when_finished === true && <span className="block">Each run closes itself when finished</span>}
      {row.close_when_finished === false && <span className="block">Runs stay open until a person closes them</span>}
      {row.close_previous && <span className="block">A new run closes the earlier finished ones</span>}
      {row.report_to_chat && <span className="block">Posts each result to the chat it was set up in</span>}
      {row.stopped && <span className="block text-destructive">Stopped: {row.stopped}</span>}
    </div>
  )
}

/**
 * "What starts this agent, and when?" in one scan. A dense table of its
 * TRIGGERS — schedules (a cadence or one instant) and inbound mail (alarm mail
 * from a bound sender) — each with its next fire time, its last outcome, who set
 * it up (it fires with their authority, never more), why it is stopped if its
 * creator lost that right, whether it asks a person first, and the things a supervisor
 * does: run a schedule off-cycle, pause, or amend. On a narrow screen each trigger is a card, so
 * those are never cut off.
 */
export function TriggersSection(): JSX.Element {
  const { agent } = useOutletContext<AgentOutletContext>()
  const narrow = useIsNarrow()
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

  const actions = (row: Trigger) => (
    <>
      {row.kind === 'cron' && (agent.is_admin || !row.job) && (
        <Button
          disabled={busy === row.id}
          onClick={() => void onRunNow(row.id)}
          aria-label={`Run now: ${row.name}`}
          variant="outline" size="xs"
        >
          {busy === row.id ? 'Starting…' : 'Run now'}
        </Button>
      )}
      <Button
        onClick={() => void onToggle(row)}
        aria-label={`${row.enabled && !row.paused_until ? 'Pause' : 'Resume'}: ${row.name}`}
        variant="outline" size="xs"
      >
        {row.enabled && !row.paused_until ? 'Pause' : 'Resume'}
      </Button>
      <Button
        onClick={() => setEditing(row)}
        aria-label={`Edit: ${row.name}`}
        variant="outline" size="xs"
      >
        Edit
      </Button>
    </>
  )
  const nameTone = (row: Trigger) => (row.enabled ? 'text-foreground' : 'text-muted-foreground')
  const last = (row: Trigger) => (row.last_status
    ? <StatusChip kind="run" status={row.last_status} />
    : <span className="text-foreground-subtle">—</span>)

  return (
    <div className="max-w-4xl px-4 py-8 sm:px-6">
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

      {error && <p role="alert" className="mb-2 text-[12px] text-destructive">{error}</p>}

      {rows === null ? (!error && <Loading rows={5} />) : rows.length === 0 ? (
        <p className="text-[13px] text-muted-foreground">
          Nothing starts {agent.name} on its own yet. Add a trigger to start it at set times, or when
          mail arrives: from one sender, like an alarm, or from anybody who writes to one of its addresses.
        </p>) : narrow ? (
        <ul className="flex flex-col gap-3">
          {rows.map((row) => (
            <li key={row.id} className="rounded-lg border border-border bg-card p-3 text-[13px]">
              <h2 className={`font-medium break-words ${nameTone(row)}`}>{row.name}</h2>
              <p className="mb-1 break-words text-foreground-secondary">{describeWhen(row)}</p>
              <Facts row={row} agentName={agent.name} />
              <dl className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-[12px] text-muted-foreground">
                <div className="flex items-center gap-1.5"><dt>Next:</dt><dd className="text-foreground-secondary">{describeNext(row)}</dd></div>
                <div className="flex items-center gap-1.5"><dt>Last:</dt><dd>{last(row)}</dd></div>
              </dl>
              <div className="mt-3 flex flex-wrap gap-2">{actions(row)}</div>
            </li>
          ))}
        </ul>
      ) : (
        <div className="overflow-x-auto rounded-lg border border-border bg-card">
          <table className="w-full text-[13px]">
            <thead>
              <Tr rule="bottom" head="small">
                <Th density="roomy" weight="normal">Trigger</Th>
                <Th density="roomy" weight="normal">When</Th>
                <Th density="roomy" weight="normal">Next</Th>
                <Th density="roomy" weight="normal">Last</Th>
                <Th density="roomy" weight="inherit"><span className="sr-only">Actions</span></Th>
              </Tr>
            </thead>
            <tbody>
              {rows.map((row) => (
                <Tr rule="bottom-soft" key={row.id} className="last:border-0">
                  <Td density="roomy">
                    <span className={nameTone(row)}>{row.name}</span>
                    <Facts row={row} agentName={agent.name} />
                  </Td>
                  <Td density="roomy" tone="secondary">{describeWhen(row)}</Td>
                  <Td density="roomy" tone="muted">{describeNext(row)}</Td>
                  <Td density="roomy">{last(row)}</Td>
                  <Td density="roomy" nowrap align="right">
                    <div className="flex justify-end gap-2">{actions(row)}</div>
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

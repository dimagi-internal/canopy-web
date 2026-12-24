import { useState, type JSX } from 'react'
import { Link, useParams } from 'react-router-dom'
import { Button, Input, StatusBadge, Loading } from 'canopy-ui/ui'

import { ApiError } from '@/api/problem'
import {
  getRunnerFleet, listFleetMachines, listFleetReplacements, replaceFleetMachine,
  type RunnerFleetMachineOut, type RunnerFleetOut, type RunnerFleetReplacementOut,
} from '@/api/runnerFleets'
import { renameRunnerFleetTree } from '@/api/runnerFleetTrees'
import { Td, Th, Tr } from '@/components/DataTable'
import { EmptyValue } from '@/components/EmptyState'
import { PageHeader } from '@/components/PageHeader'
import { usePolled } from '@/hooks/usePolled'
import { relativeAge } from '@/lib/relativeAge'
import { runnerHref, scopedPath } from '@/lib/scopedLinks'
import { TopologyViews } from '../TopologyViews'
import { FleetAdmins } from './FleetAdmins'
import { FleetAgents } from './FleetAgents'
import { FleetCharter } from './FleetCharter'
import { FleetReport } from './FleetReport'
import { FleetRsaKeys } from './FleetRsaKeys'
import { FleetSettings } from './FleetSettings'
import { ConfirmButton, FleetTrail, LinkButton, WaitingRow } from './fleetParts'
import {
  count, isOpen, limitWords, machineName, machineSaid, replacedSessionWords, resultWords, sessionWords, span,
  waitingOnYou, whyReplaced,
} from './fleetWords'

type Read = { fleet: RunnerFleetOut; machines: RunnerFleetMachineOut[]; replacements: RunnerFleetReplacementOut[] }

const POLL_MS = 15_000

/** One cloud fleet: its machines, what replaces them, and how past replacements went. */
export function RunnerFleetPage(): JSX.Element {
  const { workspace = '', fleetId = '' } = useParams()
  const { data, error, refresh, setData } = usePolled<Read>(async () => {
    const [fleet, machines, replacements] = await Promise.all([
      getRunnerFleet(fleetId), listFleetMachines(fleetId), listFleetReplacements(fleetId)])
    return { fleet, machines, replacements }
  }, { ms: POLL_MS, deps: [fleetId] })

  return (
    <>
      <TopologyViews />
      {!data && error && (
        <p className="text-[13px] text-destructive">
          {error instanceof ApiError && error.status === 404 ? 'Not found. Only its owner and its admins can open a fleet.' : error.message}
        </p>
      )}
      {!data && !error && <Loading />}
      {data && (
        <Fleet
          {...data} workspace={workspace} refresh={refresh}
          onSaved={(fleet) => setData((d) => d && { ...d, fleet })}
        />
      )}
    </>
  )
}

function Fleet({ fleet, machines, replacements, workspace, refresh, onSaved }: Read & {
  workspace: string
  refresh: () => Promise<void>
  onSaved: (f: RunnerFleetOut) => void
}): JSX.Element {
  const open = new Map(replacements.filter(isOpen).map((r) => [r.instance_id, r]))
  const waiting = waitingOnYou(fleet, replacements)
  const used = machines.filter((m) => !['spare', 'starting'].includes(m.state))
  const spares = machines.filter((m) => m.state === 'spare').length
  const free = used.filter((m) => !open.has(m.instance_id))
  const active = fleet.status === 'active'
  const limit = fleet.drain_minutes ? `Running work gets ${limitWords(fleet.drain_minutes)} to finish, then it is stopped and carries on there.`
    : 'Running work is given as long as it takes.'

  return (
    <div className="flex flex-col gap-8" data-testid="fleet-page">
      <div>
        <FleetTrail workspace={workspace} fleet={fleet} />
        <PageHeader
          className="mb-0"
          title={fleet.name}
          status={<FleetBadge fleet={fleet} waiting={waiting.length} replacing={replacements.some(
            (r) => ['starting', 'draining', 'deleting'].includes(r.status))} />}
          subtitle={`${count(used.length, 'machine')} running and ${count(spares, 'spare')}. `
            + `Grows to ${fleet.max_members} when no machine has room, and never goes below ${fleet.min_members}.`}
          actions={active && (
            <ConfirmButton
              label="Replace all machines" title={`Replace ${count(free.length, 'machine')}?`} confirm="Replace them"
              disabled={free.length === 0}
              onConfirm={async () => {
                // In order, oldest first: the server queues them and does one at a time.
                for (const m of free) await replaceFleetMachine(fleet.id, m.instance_id)
                await refresh()
              }}
            >
              One at a time: a clean machine starts, the sessions move to it, and the old one is deleted with its disk. {limit}
            </ConfirmButton>
          )}
        />
      </div>

      {waiting.length > 0 && (
        <section aria-label="Waiting on you" className="flex flex-col gap-2">
          {waiting.map((w) => (
            <WaitingRow key={w.key} title={w.title} action={
              (w.href || w.to) && <LinkButton href={w.href} to={w.to} variant={w.href ? 'default' : 'outline'}>{w.action}</LinkButton>
            }>{w.body}</WaitingRow>
          ))}
        </section>
      )}

      <section>
        <h3 className="text-[15px] font-semibold text-foreground">Machines</h3>
        <p className="mb-2 mt-0.5 text-[12px] text-muted-foreground">
          Each is temporary. Its replacement is ready before its sessions move, and then it is deleted with its disk.
        </p>
        <MachinesTable
          machines={machines} open={open} workspace={workspace}
          action={(m) => active && !open.has(m.instance_id) && used.includes(m) && (
            <ConfirmButton
              label="Replace now" title={`Replace ${machineName(m.instance_id)}?`} confirm="Replace it"
              onConfirm={async () => { await replaceFleetMachine(fleet.id, m.instance_id); await refresh() }}
            >
              A clean machine starts and takes over its {count(m.runners?.reduce((n, r) => n + r.open_sessions, 0) ?? 0, 'open session')}.
              {' '}{limit} When they have moved, {machineName(m.instance_id)} is deleted with its disk.
            </ConfirmButton>
          )}
        />
      </section>

      {active && <FleetReport fleetId={fleet.id} />}

      {fleet.can_manage && active && <FleetCharter fleetId={fleet.id} />}
      {/* Right under the approval: the same job, the newer key. Apart, two different fingerprints
          for one organisation read as a mismatch. */}
      {fleet.can_manage && <FleetRsaKeys fleet={fleet} onSaved={onSaved} />}
      {fleet.can_manage && active && <FleetAgents fleetId={fleet.id} />}

      <section><FleetSettings fleet={fleet} onSaved={onSaved} /></section>
      <FleetAdmins fleet={fleet} />

      <Organisations fleet={fleet} refresh={refresh} />
      <History replacements={replacements.filter((r) => !isOpen(r))} />
    </div>
  )
}

function FleetBadge({ fleet, waiting, replacing }: { fleet: RunnerFleetOut; waiting: number; replacing: boolean }): JSX.Element {
  if (fleet.status === 'pending') return <StatusBadge tone="warning">Needs approval</StatusBadge>
  if (fleet.status === 'retired') return <StatusBadge>Retired</StatusBadge>
  if (waiting) return <StatusBadge tone="warning">{waiting} waiting on you</StatusBadge>
  return replacing ? <StatusBadge tone="info">Replacing a machine</StatusBadge> : <StatusBadge tone="success">Healthy</StatusBadge>
}

function MachinesTable({ machines, open, workspace, action }: {
  machines: RunnerFleetMachineOut[]
  open: Map<string, RunnerFleetReplacementOut>
  workspace: string
  action: (m: RunnerFleetMachineOut) => JSX.Element | false
}): JSX.Element {
  const { fleetId = '' } = useParams()
  if (machines.length === 0) return <p className="py-3 text-[13px] text-muted-foreground">No machine has joined yet.</p>
  const now = Date.now()
  return (
    <div className="relative overflow-x-auto">
      <table className="w-full min-w-[640px] text-[13px]" data-testid="fleet-machines">
        <thead className="text-left text-[12px] text-muted-foreground">
          <Tr rule="bottom">
            <Th density="roomy-gap">Machine</Th>
            <Th density="roomy-gap">State</Th>
            <Th density="roomy-gap">Age</Th>
            <Th density="roomy-gap" align="right">Disk</Th>
            <Th density="roomy-gap">Open sessions</Th>
            <Th density="roomy-gap" srOnly>Actions</Th>
          </Tr>
        </thead>
        <tbody>
          {machines.map((m) => {
            const said = machineSaid(m, open.get(m.instance_id))
            const sessions = (m.runners ?? []).reduce((n, r) => n + r.open_sessions, 0)
            const to = scopedPath(workspace, `/settings/topology/fleets/${fleetId}/machines/${m.instance_id}`)
            return (
              <Tr rule="bottom" top key={m.instance_id} data-testid={`machine-${m.instance_id}`}>
                <Td density="roomy-gap">
                  <Link to={to} title={m.instance_id} className="font-mono text-primary hover:underline">{machineName(m.instance_id)}</Link>
                </Td>
                <Td density="roomy-gap" className="max-w-sm">
                  <StatusBadge tone={said.tone}>{said.label}</StatusBadge>
                  {said.detail && <div className="mt-1 text-[12px] text-muted-foreground">{said.detail}</div>}
                </Td>
                <Td density="roomy-gap" nowrap>
                  {m.in_service_since ? span(now - Date.parse(m.in_service_since)) : <EmptyValue title="It has never been in service" />}
                </Td>
                <Td density="roomy-gap" numeric align="right"
                    className={m.disk_pct != null && m.disk_pct >= 85 ? 'text-warning' : undefined}>
                  {m.disk_pct != null ? `${m.disk_pct}%` : <EmptyValue title="It has not reported its disk" />}
                </Td>
                <Td density="roomy-gap">
                  {sessions}
                  {sessions > 0 && (m.runners ?? []).length > 1 && (
                    <div className="text-[12px] text-muted-foreground">
                      {(m.runners ?? []).filter((r) => r.open_sessions).map((r) => `${r.workspace} ${r.open_sessions}`).join(', ')}
                    </div>
                  )}
                </Td>
                <Td density="roomy-gap" align="right" nowrap>
                  {open.has(m.instance_id)
                    ? <LinkButton to={to}>See progress</LinkButton>
                    : action(m)}
                </Td>
              </Tr>
            )
          })}
        </tbody>
      </table>
    </div>
  )
}

/** What one organisation calls the fleet: its tree's own name, which the fleet's owner may
 *  change. Only the name people read changes; runner names and routing stay as they are. */
function TreeName({ treeId, name, refresh }: { treeId: string; name: string; refresh: () => Promise<void> }): JSX.Element {
  const [draft, setDraft] = useState<string | null>(null)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  if (draft === null) {
    return (
      <span className="inline-flex items-center gap-2">
        <span className="font-mono" data-testid="fleet-tree-name">{name}</span>
        <Button type="button" size="sm" variant="ghost" onClick={() => { setError(''); setDraft(name) }}>Rename</Button>
      </span>
    )
  }
  async function save() {
    setBusy(true)
    setError('')
    try {
      await renameRunnerFleetTree(treeId, (draft ?? '').trim())
      await refresh()
      setDraft(null)
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Could not rename')
    } finally {
      setBusy(false)
    }
  }
  return (
    <form className="inline-flex flex-wrap items-center gap-2" onSubmit={(e) => { e.preventDefault(); void save() }}>
      <Input aria-label="Name this organisation sees" className="w-48 font-mono" value={draft}
             onChange={(e) => setDraft(e.target.value)} />
      <Button type="submit" size="sm" disabled={busy}>{busy ? 'Saving…' : 'Save'}</Button>
      <Button type="button" size="sm" variant="ghost" onClick={() => setDraft(null)}>Cancel</Button>
      {error && <span role="alert" className="text-[12px] text-destructive">{error}</span>}
    </form>
  )
}

function Organisations({ fleet, refresh }: { fleet: RunnerFleetOut; refresh: () => Promise<void> }): JSX.Element {
  const rows = [
    { key: 'own', workspace: fleet.workspace, name: fleet.name, treeId: '',
      label: fleet.status === 'pending' ? 'Needs approval' : 'Approved',
      tone: fleet.status === 'pending' ? 'warning' as const : 'success' as const, note: '', member: fleet.members?.[0] },
    ...(fleet.trees ?? []).filter((t) => t.status !== 'retired').map((t) => ({
      key: t.id, workspace: t.workspace, name: t.name ?? '', treeId: t.id,
      label: t.held_since ? 'On hold' : t.status === 'pending' ? 'Needs approval' : 'Approved',
      tone: t.held_since || t.status === 'pending' ? 'warning' as const : 'success' as const,
      note: t.held_since ? t.held_reason ?? '' : '', member: t.members?.[0],
    })),
  ]
  return (
    <section>
      <h3 className="text-[15px] font-semibold text-foreground">Organisations</h3>
      <p className="mb-2 mt-0.5 text-[12px] text-muted-foreground">
        Each has its own runner, credentials and routing on every machine, and its own name for
        the fleet: its people never see another organisation's. Another is added
        with <code>fleet.sh up --runners</code>, and an admin there approves it.
      </p>
      <div className="overflow-x-auto">
        <table className="w-full text-[13px]" data-testid="fleet-organisations">
          <thead className="text-left text-[12px] text-muted-foreground">
            <Tr rule="bottom">
              <Th density="roomy-gap">Workspace</Th><Th density="roomy-gap">Fleet name there</Th><Th density="roomy-gap">Access</Th><Th density="roomy-gap">Claude credentials</Th>
            </Tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <Tr rule="bottom" key={r.key}>
                <Td density="roomy-gap" tone="foreground">{r.workspace}</Td>
                <Td density="roomy-gap">
                  {r.treeId && fleet.can_manage
                    ? <TreeName treeId={r.treeId} name={r.name} refresh={refresh} />
                    : <span className="font-mono">{r.name}</span>}
                </Td>
                <Td density="roomy-gap">
                  <StatusBadge tone={r.tone}>{r.label}</StatusBadge>
                  {r.note && <span className="ml-2 text-[12px] text-muted-foreground">{r.note}</span>}
                </Td>
                <Td density="roomy-gap">
                  {!fleet.can_manage ? <span className="text-muted-foreground">Its owner sets them up</span> : r.member
                    ? <Link to={`${runnerHref({ id: r.member.id, workspace: r.workspace })}/credentials`} className="text-primary hover:underline">One list for every machine</Link>
                    : <span className="text-muted-foreground">Set up once a machine has joined</span>}
                </Td>
              </Tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  )
}

const FEW = 10

function History({ replacements }: { replacements: RunnerFleetReplacementOut[] }): JSX.Element {
  const [all, setAll] = useState(false)
  const shown = all ? replacements : replacements.slice(0, FEW)
  return (
    <section>
      <h3 className="mb-2 text-[15px] font-semibold text-foreground">Recent replacements</h3>
      {replacements.length === 0 && <p className="text-[13px] text-muted-foreground">None yet.</p>}
      {shown.length > 0 && (
        <div className="relative overflow-x-auto">
          <table className="w-full min-w-[640px] text-[13px]" data-testid="fleet-history">
            <thead className="text-left text-[12px] text-muted-foreground">
              <Tr rule="bottom">
                <Th density="roomy-gap">Machine</Th><Th density="roomy-gap">Why</Th><Th density="roomy-gap">New machine ready in</Th>
                <Th density="roomy-gap">Sessions</Th><Th density="roomy-gap">Took</Th><Th density="roomy-gap">Result</Th>
              </Tr>
            </thead>
            <tbody>
              {shown.map((r) => (
                <Tr rule="bottom" top key={r.id}>
                  <Td density="roomy-gap" className="font-mono" title={r.instance_id}>
                    <Link to={`machines/${r.instance_id}`} className="text-primary hover:underline">{machineName(r.instance_id)}</Link>
                  </Td>
                  <Td density="roomy-gap">{whyReplaced(r)}</Td>
                  <Td density="roomy-gap" nowrap>{r.ready_after_s != null ? span(r.ready_after_s * 1000) : <EmptyValue title="It needed no new machine" />}</Td>
                  <Td density="roomy-gap">
                    {sessionWords(r)}
                    {(r.sessions ?? []).length > 0 && (
                      <details className="mt-1 text-[12px]" data-testid="fleet-history-sessions">
                        <summary className="cursor-pointer text-muted-foreground">Each session</summary>
                        <ul className="mt-1 space-y-0.5">
                          {(r.sessions ?? []).map((s) => <li key={s.session_id} title={s.session_id}>{replacedSessionWords(s)}</li>)}
                        </ul>
                      </details>
                    )}
                  </Td>
                  <Td density="roomy-gap" nowrap>
                    {r.started_at && r.ended_at ? span(Date.parse(r.ended_at) - Date.parse(r.started_at)) : <EmptyValue title="It never started" />}
                  </Td>
                  <Td density="roomy-gap">
                    {resultWords(r)}
                    <span className="text-muted-foreground"> {relativeAge(r.ended_at, new Date(), { seconds: false, dateAfterDays: 2 })}</span>
                    {(r.problems ?? []).length > 0 && (
                      <div className="text-[12px] text-warning" title={(r.problems ?? []).map((p) => p.problem).join('\n')}>
                        {count((r.problems ?? []).length, 'problem')} on the way
                      </div>
                    )}
                  </Td>
                </Tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      {replacements.length > shown.length && (
        <Button size="sm" variant="ghost" className="mt-2" onClick={() => setAll(true)}>Show all {replacements.length}</Button>
      )}
    </section>
  )
}

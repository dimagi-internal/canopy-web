import { useState, type JSX, type ReactNode } from 'react'
import { Link, useParams } from 'react-router-dom'
import { Button, StatusBadge, Loading } from 'canopy-ui/ui'
import { cn } from 'canopy-ui/lib'

import { closeSession } from '@/api/chat'
import { ApiError } from '@/api/problem'
import {
  cancelFleetReplacement, getRunnerFleet, getRunnerLeave, listFleetMachines, listFleetReplacements, replaceFleetMachine,
  type RunnerFleetMachineOut, type RunnerFleetOut, type RunnerFleetReplacementOut, type RunnerLeaveOut,
} from '@/api/runnerFleets'
import { Td, Th, Tr } from '@/components/DataTable'
import { PageHeader } from '@/components/PageHeader'
import { usePolled } from '@/hooks/usePolled'
import { runnerHref, scopedPath } from '@/lib/scopedLinks'
import { TopologyViews } from '../TopologyViews'
import { ConfirmButton, FleetTrail, WaitingRow } from './fleetParts'
import { count, isOpen, machineName, machineSaid, resultWords, sentence, sessionWords, span, whyReplaced } from './fleetWords'

type Read = {
  fleet: RunnerFleetOut
  machine: RunnerFleetMachineOut | undefined
  /** Its latest replacement: the open one, or how it went. */
  replacement: RunnerFleetReplacementOut | undefined
  /** Each of its runners being emptied that is yours, with its sessions. */
  leaves: { workspace: string; leave: RunnerLeaveOut }[]
}

async function read(fleetId: string, instanceId: string): Promise<Read> {
  const [fleet, machines, replacements] = await Promise.all([
    getRunnerFleet(fleetId), listFleetMachines(fleetId), listFleetReplacements(fleetId)])
  const replacement = replacements.find((r) => r.instance_id === instanceId)
  const mine = (replacement?.runners ?? []).filter((r) => r.mine)
  const leaves = await Promise.all(mine.map(async (r) => ({ workspace: r.workspace, leave: await getRunnerLeave(r.runner_id) })))
  return { fleet, machine: machines.find((m) => m.instance_id === instanceId), replacement, leaves }
}

/** One machine of a fleet: what replacing it has done, and what it still waits for. */
export function RunnerFleetMachinePage(): JSX.Element {
  const { workspace = '', fleetId = '', instanceId = '' } = useParams()
  const { data, error, refresh } = usePolled(() => read(fleetId, instanceId), { ms: 10_000, deps: [fleetId, instanceId] })
  return (
    <>
      <TopologyViews />
      {!data && error && (
        <p className="text-[13px] text-destructive">
          {error instanceof ApiError && error.status === 404 ? 'Not found. Only its owner and its admins can open a fleet.' : error.message}
        </p>
      )}
      {!data && !error && <Loading />}
      {data && !data.machine && !data.replacement && (
        <p className="text-[13px] text-muted-foreground">
          This machine is not in the fleet. <Link to={scopedPath(workspace, `/settings/topology/fleets/${fleetId}`)} className="text-primary hover:underline">Back to {data.fleet.name}</Link>
        </p>
      )}
      {data && (data.machine || data.replacement) && (
        <Machine {...data} instanceId={instanceId} workspace={workspace} refresh={refresh} />
      )}
    </>
  )
}

function Machine({ fleet, machine, replacement, leaves, instanceId, workspace, refresh }: Read & {
  instanceId: string
  workspace: string
  refresh: () => Promise<void>
}): JSX.Element {
  const r = replacement
  const open = r !== undefined && isOpen(r)
  const said = machine ? machineSaid(machine, open ? r : undefined) : undefined
  const age = machine?.in_service_since ? `In service for ${span(Date.now() - Date.parse(machine.in_service_since))}.` : ''
  return (
    <div className="flex flex-col gap-6" data-testid="fleet-machine-page">
      <div>
        <FleetTrail workspace={workspace} fleet={fleet} machine={machineName(instanceId)} />
        <PageHeader
          className="mb-0"
          title={<span className="font-mono" title={instanceId}>{machineName(instanceId)}</span>}
          status={said ? <StatusBadge tone={said.tone}>{said.label}</StatusBadge> : <StatusBadge>{r?.status === 'done' ? 'Deleted' : 'Gone'}</StatusBadge>}
          subtitle={[open && r ? `${whyReplaced(r)}.` : '', age].filter(Boolean).join(' ') || undefined}
          actions={open && r ? (r.status !== 'deleting' && (
            <ConfirmButton
              label="Stop replacing" title={`Keep ${machineName(instanceId)}?`} confirm="Keep it"
              onConfirm={async () => { await cancelFleetReplacement(fleet.id, r.id); await refresh() }}
            >
              It takes work again. Sessions that already moved stay where they are. A run that was stopped to move its session carries on here.
            </ConfirmButton>
          )) : machine && fleet.status === 'active' && ['running', 'silent'].includes(machine.state) && (
            <ConfirmButton
              label="Replace now" title={`Replace ${machineName(instanceId)}?`} confirm="Replace it"
              onConfirm={async () => { await replaceFleetMachine(fleet.id, instanceId); await refresh() }}
            >
              A clean machine starts and takes over its sessions. When they have moved, this one is deleted with its disk.
            </ConfirmButton>
          )}
        />
      </div>

      {r && <Steps r={r} />}

      {open && r?.problem && (
        <WaitingRow title={`${machineName(instanceId)} is kept`} action={r.status === 'draining' && (
          <Button type="button" size="sm" onClick={() => void replaceFleetMachine(fleet.id, instanceId).then(refresh)}>Try again</Button>
        )}>{sentence(r.problem)}.</WaitingRow>
      )}

      {r?.status === 'draining'
        ? <Remaining r={r} leaves={leaves} refresh={refresh} />
        : machine && <Runners machine={machine} />}

      {r && (r.problems ?? []).length > 0 && (
        <section>
          <h3 className="mb-1 text-[13px] font-semibold text-foreground">Problems on the way</h3>
          <ul className="flex flex-col gap-1 text-[12.5px] text-foreground-secondary">
            {(r.problems ?? []).map((p) => (
              <li key={p.at}><span className="text-muted-foreground">{new Date(p.at).toLocaleString()}</span> {p.problem}</li>
            ))}
          </ul>
        </section>
      )}
    </div>
  )
}

type Step = { title: string; state: 'done' | 'now' | 'next'; text: string }

function steps(r: RunnerFleetReplacementOut): Step[] {
  const order = ['waiting', 'starting', 'draining', 'deleting', 'done']
  const at = order.indexOf(r.status)
  const left = (r.runners ?? []).reduce((n, x) => n + x.remaining + x.refused, 0)
  const state = (i: number): Step['state'] => (at > i ? 'done' : at === i ? 'now' : 'next')
  const to = r.replacement_instance_id ? machineName(r.replacement_instance_id) : ''
  const list: Step[] = []
  if (r.reason !== 'idle' || r.ready_at) {
    list.push({
      title: 'Start a clean machine', state: r.status === 'waiting' ? 'next' : state(1),
      text: at > 1
        ? r.ready_after_s != null ? `${to} was ready in ${span(r.ready_after_s * 1000)}` : `Not needed: ${to} had room`
        : sentence(r.note) || 'After the machine before it',
    })
  }
  list.push({
    title: 'Move the sessions', state: state(2),
    text: at > 2 ? sessionWords(r) : at === 2 ? `${r.moved + r.closed} of ${r.moved + r.closed + left} done` : 'Not started',
  })
  list.push({
    title: 'Delete this machine', state: r.status === 'done' ? 'done' : state(3),
    text: r.status === 'done' ? 'Deleted, with its disk' : r.status === 'deleting' ? r.note : 'Its disk goes with it',
  })
  return list
}

function Steps({ r }: { r: RunnerFleetReplacementOut }): JSX.Element {
  if (r.status === 'cancelled' || r.status === 'gone') {
    return <p className="text-[13px] text-foreground-secondary">Last time: {whyReplaced(r).toLowerCase()}. {resultWords(r)}. Sessions: {sessionWords(r).toLowerCase()}.</p>
  }
  const deadline = (r.runners ?? []).map((x) => x.deadline).filter((d): d is string => !!d).sort().pop()
  return (
    <section aria-label="Progress">
      <ol className="grid gap-3 rounded-lg border border-border bg-card p-4 sm:grid-flow-col sm:auto-cols-fr">
        {steps(r).map((s, i) => (
          <li key={s.title} className="flex gap-3" aria-current={s.state === 'now' ? 'step' : undefined}>
            <span aria-hidden="true" className={cn(
              'flex size-6 shrink-0 items-center justify-center rounded-full border text-[12px] font-medium',
              s.state === 'done' && 'border-success/30 bg-success/10 text-success',
              s.state === 'now' && 'border-primary bg-primary text-primary-foreground',
              s.state === 'next' && 'border-border text-muted-foreground',
            )}>{i + 1}</span>
            <div className="min-w-0">
              <div className="text-[13px] font-medium text-foreground">{s.title}</div>
              <div className="break-words text-[12px] text-muted-foreground">
                {s.state === 'done' ? 'Done. ' : s.state === 'now' ? 'Now. ' : ''}{s.text}
              </div>
            </div>
          </li>
        ))}
      </ol>
      {r.status === 'draining' && (
        <p className="mt-2 text-[12px] text-muted-foreground">
          {deadline
            ? `A run still going at ${new Date(deadline).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })} is stopped, and carries on where it moves.`
            : 'Running work is given as long as it takes.'}
        </p>
      )}
    </section>
  )
}

const SESSION_STATE = {
  waiting: { label: 'To move', tone: 'info' },
  refused: { label: 'Cannot move', tone: 'warning' },
} as const

function Remaining({ r, leaves, refresh }: {
  r: RunnerFleetReplacementOut
  leaves: Read['leaves']
  refresh: () => Promise<void>
}): JSX.Element {
  const [error, setError] = useState('')
  const rows = leaves.flatMap(({ workspace, leave }) => (leave.sessions ?? [])
    .filter((s) => s.state === 'waiting' || s.state === 'refused').map((s) => ({ ...s, org: workspace })))
  const packing = leaves.reduce((n, x) => n + (x.leave.handoffs_owed ?? 0), 0)
  const left = leaves.flatMap(({ workspace, leave }) => (leave.work_left ?? []).map((w) => ({ ...w, org: workspace })))
  const others = (r.runners ?? []).filter((x) => !x.mine && !x.done)
  const sealed = others.flatMap((x) => (x.work_left ?? []).map((w) => ({ ...w, org: x.workspace })))

  async function close(id: string) {
    setError('')
    try {
      const res = await closeSession(id)
      if (!res.ok) setError(res.reason || 'It could not be closed')
      await refresh()
    } catch (e) {
      setError(e instanceof Error ? e.message : 'It could not be closed')
    }
  }

  const lines: ReactNode[] = []
  if (packing) lines.push(`${count(packing, 'session')} moved, and the files are still being carried over.`)
  for (const w of left) lines.push(<>Work of <SessionLink id={w.session_id} org={w.org} title="a moved session" /> is only on this machine. {w.why}</>)
  for (const w of sealed) lines.push(<>A moved session of {w.org} left work only on this machine ({leftWords(w)}). {w.why}</>)
  for (const x of others) lines.push(`${x.workspace}: ${count(x.remaining + x.refused, 'session')} still here. Its own people can see which.`)

  return (
    <section>
      <h3 className="mb-1 text-[15px] font-semibold text-foreground">Still on this machine</h3>
      {rows.length > 0 && (
        <div className="relative overflow-x-auto">
          <table className="w-full min-w-[560px] text-[13px]" data-testid="machine-sessions">
            <thead className="text-left text-[12px] text-muted-foreground">
              <Tr rule="bottom">
                <Th density="roomy-gap">Session</Th><Th density="roomy-gap">Workspace</Th>
                <Th density="roomy-gap">What it is waiting for</Th><Th density="roomy-gap" srOnly>Actions</Th>
              </Tr>
            </thead>
            <tbody>
              {rows.map((s) => {
                const state = SESSION_STATE[s.state as keyof typeof SESSION_STATE]
                return (
                  <Tr rule="bottom" top key={s.session_id}>
                    <Td density="roomy-gap">
                      {s.title || s.workspace
                        ? <SessionLink id={s.session_id} org={s.workspace || s.org} title={s.title || 'Untitled session'} />
                        : <span className="text-muted-foreground">Someone else&rsquo;s session</span>}
                    </Td>
                    <Td density="roomy-gap">{s.org}</Td>
                    <Td density="roomy-gap">
                      <StatusBadge tone={state.tone}>{state.label}</StatusBadge>
                      <div className="mt-1 text-[12px] text-muted-foreground">{sentence(s.why ?? '')}</div>
                    </Td>
                    <Td density="roomy-gap" align="right" nowrap>
                      {s.state === 'refused' && (s.title || s.workspace) && (
                        <Button type="button" size="sm" variant="outline" onClick={() => void close(s.session_id)}>Close session</Button>
                      )}
                    </Td>
                  </Tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}
      {lines.length > 0 && (
        <ul className="mt-2 flex flex-col gap-1 text-[13px] text-foreground-secondary">{lines.map((l, i) => <li key={i}>{l}</li>)}</ul>
      )}
      {rows.length === 0 && lines.length === 0 && <p className="text-[13px] text-muted-foreground">Nothing. It is deleted next.</p>}
      {error && <p role="alert" className="mt-2 text-[13px] text-destructive">{error}</p>}
    </section>
  )
}

/** How much a session you may not open left behind, never what. */
const leftWords = (w: { commits?: number | null; files?: number | null }): string =>
  w.commits == null || w.files == null ? 'never packed, so its size is not known' : `${count(w.commits, 'commit')}, ${count(w.files, 'changed file')}`

function SessionLink({ id, org, title }: { id: string; org: string; title: string }): JSX.Element {
  return <Link to={scopedPath(org, `/sessions/${id}`)} className="text-primary hover:underline">{title}</Link>
}

function Runners({ machine }: { machine: RunnerFleetMachineOut }): JSX.Element {
  return (
    <section>
      <h3 className="mb-1 text-[15px] font-semibold text-foreground">Runners on it</h3>
      <div className="overflow-x-auto">
        <table className="w-full text-[13px]">
          <thead className="text-left text-[12px] text-muted-foreground">
            <Tr rule="bottom">
              <Th density="roomy-gap">Runner</Th><Th density="roomy-gap">Workspace</Th>
              <Th density="roomy-gap">Status</Th><Th density="roomy-gap" align="right">Open sessions</Th>
            </Tr>
          </thead>
          <tbody>
            {(machine.runners ?? []).map((x) => (
              <Tr rule="bottom" key={x.runner_id}>
                <Td density="roomy-gap" className="font-mono">
                  <Link to={runnerHref({ id: x.runner_id, workspace: x.workspace })} className="text-primary hover:underline">{x.name}</Link>
                </Td>
                <Td density="roomy-gap">{x.workspace}</Td>
                <Td density="roomy-gap">{x.live_status}</Td>
                <Td density="roomy-gap" align="right" numeric>{x.open_sessions}</Td>
              </Tr>
            ))}
          </tbody>
        </table>
      </div>
    </section>
  )
}

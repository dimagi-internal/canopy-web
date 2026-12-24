import { Fragment, useEffect, useState } from 'react'
import { Loading } from 'canopy-ui/ui'
import { Link } from 'react-router-dom'
import { listRunners, type RunnerOut } from '@/api/harness'
import { Td, Tr } from '@/components/DataTable'
import { runnerHref, scopedPath } from '@/lib/scopedLinks'

/** One machine of a fleet: every workspace tree's runner on it, under one row. */
export interface FleetMachine {
  instanceId: string
  /** `RunnerOut.machine_state`: running / silent / draining / deleting / starting / spare. */
  state: string
  runners: RunnerOut[]
}

export type RunnerItem =
  | { kind: 'runner'; runner: RunnerOut }
  | { kind: 'fleet'; id: string; name: string; workspace: string; machines: FleetMachine[] }

const MACHINE_ORDER: Record<string, number> = { running: 0, silent: 1, starting: 2, draining: 3, deleting: 4, spare: 5 }

/**
 * The runner list as a person reads it: a fleet is one item whose machines sit under it,
 * each machine once with its trees' runners (a machine runs one runner per tree it serves);
 * any other runner is its own item. Items keep the list's order (most recent heartbeat first).
 */
export function groupRunners(runners: RunnerOut[]): RunnerItem[] {
  const items: RunnerItem[] = []
  const fleets = new Map<string, Extract<RunnerItem, { kind: 'fleet' }>>()
  for (const r of runners) {
    if (!r.fleet_id || !r.instance_id) {
      items.push({ kind: 'runner', runner: r })
      continue
    }
    let fleet = fleets.get(r.fleet_id)
    if (!fleet) {
      fleet = { kind: 'fleet', id: r.fleet_id, name: r.fleet_name, workspace: r.fleet_workspace, machines: [] }
      fleets.set(r.fleet_id, fleet)
      items.push(fleet)
    }
    // The fleet's own tree names the fleet by its own name; another tree's runner by that tree's.
    if (r.fleet_tree === r.fleet_workspace) fleet.name = r.fleet_name
    let machine = fleet.machines.find((m) => m.instanceId === r.instance_id)
    if (!machine) {
      machine = { instanceId: r.instance_id, state: r.machine_state ?? '', runners: [] }
      fleet.machines.push(machine)
    }
    machine.runners.push(r)
  }
  for (const f of fleets.values()) {
    for (const m of f.machines) m.runners.sort((a, b) => a.fleet_tree.localeCompare(b.fleet_tree))
    f.machines.sort((a, b) => (MACHINE_ORDER[a.state] ?? 1) - (MACHINE_ORDER[b.state] ?? 1))
  }
  return items
}

/** "03000f" for i-03000f3c524bfe90d: enough to tell a fleet's machines apart, as the fleet page does. */
export function shortMachine(instanceId: string): string {
  return instanceId.replace(/^i-/, '').slice(0, 6)
}

const MACHINE_LABEL: Record<string, string> = {
  running: 'running',
  silent: 'not answering',
  starting: 'starting',
  draining: 'being emptied',
  deleting: 'being deleted',
  spare: 'spare · stopped, never used',
}

/** A machine's state in words; a server that does not say falls back to its runners' status. */
export function machineLabel(m: FleetMachine): string {
  return MACHINE_LABEL[m.state] ?? [...new Set(m.runners.map((r) => r.status))].join(' / ')
}

function plural(n: number, one: string, many: string): string {
  return `${n} ${n === 1 ? one : many}`
}

/** "fleet · 2 live machines, 1 spare": what the fleet holds, without opening it. */
export function fleetSummary(machines: FleetMachine[]): string {
  const count = (s: string) => machines.filter((m) => m.state === s).length
  const live = machines.filter((m) => m.state === 'running' || m.state === '').length
  const parts = [plural(live, 'live machine', 'live machines')]
  const spare = count('spare')
  if (spare) parts.push(`${spare} spare`)
  for (const s of ['starting', 'silent', 'draining', 'deleting']) {
    const n = count(s)
    if (n) parts.push(`${n} ${MACHINE_LABEL[s]}`)
  }
  return `fleet · ${parts.join(', ')}`
}

/** A laptop's status: off reads as offline, not as a fault. */
export function runnerStatus(r: RunnerOut): string {
  if (r.kind === 'emdash' && (r.status === 'stale' || r.status === 'disconnected')) return 'offline'
  return r.status
}

const LAPTOP_HINT = 'A laptop shows online while canopy is running on that machine.'

/**
 * The runners you can administer — their Claude login lives on each box, not
 * here. Runners are owned by the person who paired them (plus anyone they
 * grant), so this lists exactly the boxes whose credentials are yours to fix,
 * each linking to its detail. A fleet is one row, its machines folded under it.
 */
export function RunnersPanel() {
  const [runners, setRunners] = useState<RunnerOut[] | null>(null)
  const [open, setOpen] = useState<Set<string>>(new Set())

  useEffect(() => {
    listRunners()
      .then((rows) => setRunners(rows.filter((r) => r.can_administer)))
      .catch(() => setRunners([]))
  }, [])

  const items = runners ? groupRunners(runners) : []
  const anyOffline = items.some((i) => i.kind === 'runner' && runnerStatus(i.runner) === 'offline')
  const toggle = (id: string) =>
    setOpen((s) => {
      const next = new Set(s)
      if (next.has(id)) next.delete(id)
      else next.add(id)
      return next
    })

  return (
    <div className="rounded-xl border border-border bg-card p-5 space-y-3" data-testid="settings-runners">
      <div>
        <h2 className="text-sm font-semibold text-foreground">Runners</h2>
        <p className="mt-1 text-sm text-muted-foreground">
          Agents run on runners, and each cloud runner holds its own Claude login — with a fallback
          subscription or an API key for when a weekly cap hits.
        </p>
      </div>
      {runners === null ? (
        <Loading />
      ) : runners.length === 0 ? (
        <p className="text-sm text-muted-foreground">You don&apos;t administer any runners.</p>
      ) : (
        <>
          <div className="overflow-x-auto">
            <table className="w-full text-[13px]">
              <tbody>
                {items.map((item) =>
                  item.kind === 'runner' ? (
                    <RunnerRow key={item.runner.id} r={item.runner} />
                  ) : (
                    <Fragment key={item.id}>
                      <Tr rule="top" className="first:border-t-0" data-testid={`fleet-${item.id}`}>
                        <Td density="cozy" tone="foreground" className="font-medium">
                          <button
                            type="button"
                            onClick={() => toggle(item.id)}
                            aria-expanded={open.has(item.id)}
                            className="inline-flex items-center gap-1 hover:underline"
                          >
                            <span aria-hidden="true" className="w-3 text-muted-foreground">{open.has(item.id) ? '▾' : '▸'}</span>
                            {item.name}
                          </button>
                        </Td>
                        <Td density="cozy" tone="muted" colSpan={2}>{fleetSummary(item.machines)}</Td>
                        <Td density="cozy" align="right">
                          {item.workspace && (
                            <Link to={scopedPath(item.workspace, `/settings/topology/fleets/${item.id}`)} className="text-primary hover:underline">
                              Fleet →
                            </Link>
                          )}
                        </Td>
                      </Tr>
                      {open.has(item.id) &&
                        item.machines.map((m) => (
                          <Tr key={m.instanceId} data-testid={`machine-${m.instanceId}`}>
                            <Td density="compact" tone="secondary" className="pl-4">machine {shortMachine(m.instanceId)}</Td>
                            <Td density="compact" tone="muted">
                              {m.runners.map((r, i) => (
                                <Fragment key={r.id}>
                                  {i > 0 && ' · '}
                                  <Link to={runnerHref(r)} className="hover:underline" title={`The ${r.fleet_tree} runner on this machine: its Claude login and admins`}>
                                    {r.fleet_tree}
                                  </Link>
                                </Fragment>
                              ))}
                            </Td>
                            <Td density="compact" tone="muted">{machineLabel(m)}</Td>
                            <Td density="compact" align="right">
                              {item.workspace && (
                                <Link
                                  to={scopedPath(item.workspace, `/settings/topology/fleets/${item.id}/machines/${m.instanceId}`)}
                                  className="text-primary hover:underline"
                                >
                                  Machine →
                                </Link>
                              )}
                            </Td>
                          </Tr>
                        ))}
                    </Fragment>
                  ),
                )}
              </tbody>
            </table>
          </div>
          {anyOffline && <p className="text-xs text-muted-foreground">{LAPTOP_HINT}</p>}
        </>
      )}
    </div>
  )
}

function RunnerRow({ r }: { r: RunnerOut }) {
  const status = runnerStatus(r)
  return (
    <Tr rule="top" className="first:border-t-0">
      <Td density="cozy" tone="foreground" className="font-medium">{r.name}</Td>
      <Td density="cozy" tone="muted">{r.kind}</Td>
      <Td density="cozy" tone="muted" title={status === 'offline' ? LAPTOP_HINT : undefined}>{status}</Td>
      <Td density="cozy" align="right">
        <Link to={runnerHref(r)} className="text-primary hover:underline">
          {r.kind === 'cloud' ? 'Claude login & admins →' : 'Details →'}
        </Link>
      </Td>
    </Tr>
  )
}

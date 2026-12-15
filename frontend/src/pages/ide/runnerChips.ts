import type { ChatSession } from '@/api/chat'
import type { RunnerOut } from '@/api/harness'
import { fleetMemberInService, machineShortId } from '@/components/chat/runnerEligibility'
import { NO_RUNNER } from './ideTree'

/**
 * The /ide runner filter's rows. A runner fleet is several machines, each running
 * one runner per workspace tree, cycled often: listed one by one they read as a
 * column of near-identical names. So a fleet is ONE row (its sessions summed), and
 * each of its runners sits under it named by machine and tree ("on 0728ee ·
 * marshellis"). A fleet runner whose machine is gone (a spare, one being deleted,
 * one leaving) is left out unless a listed session is still on it.
 */

export type RunnerChip = {
  /** The runner's id (what `hiddenRunners` holds), or NO_RUNNER. */
  key: string
  name: string
  status: string | null
  host: string
  count: number
  fleet?: { id: string; name: string; instanceId: string; tree: string }
  /** For a fleet runner: whether its machine takes work now. */
  inService?: boolean
}

export type RunnerFilterRow =
  | { kind: 'runner'; chip: RunnerChip }
  | { kind: 'fleet'; id: string; name: string; count: number; status: string | null; chips: RunnerChip[] }

type SessionLike = Pick<ChatSession, 'status' | 'runner_id' | 'runner_name' | 'runner_status' | 'runner_host'> & {
  runner_fleet?: ChatSession['runner_fleet']
}

/** Every runner you can see, plus any a listed session is bound to (a teammate's
 *  box you cannot list), plus "no runner" for web chats, with its session count. */
export function runnerChips(
  runners: readonly RunnerOut[],
  sessions: readonly SessionLike[],
  archived: boolean,
): RunnerChip[] {
  const byKey = new Map<string, RunnerChip>()
  for (const r of runners) {
    if (r.status === 'retired') continue
    byKey.set(r.id, {
      key: r.id,
      name: r.name,
      status: r.status,
      host: r.host,
      count: 0,
      ...(r.fleet_id
        ? {
            fleet: { id: r.fleet_id, name: r.fleet_name, instanceId: r.instance_id, tree: r.fleet_tree ?? '' },
            inService: fleetMemberInService(r),
          }
        : {}),
    })
  }
  for (const s of sessions) {
    if (!archived && s.status === 'archived') continue
    const key = s.runner_id || NO_RUNNER
    const f = s.runner_fleet
    const chip =
      byKey.get(key) ??
      (key === NO_RUNNER
        ? { key, name: 'no runner', status: null, host: '', count: 0 }
        : {
            key,
            name: s.runner_name ?? key,
            status: s.runner_status ?? null,
            host: s.runner_host ?? '',
            count: 0,
            ...(f ? { fleet: { id: f.id, name: f.name, instanceId: f.instance_id, tree: f.tree }, inService: true } : {}),
          })
    chip.count += 1
    byKey.set(key, chip)
  }
  // A fleet runner on a machine that no longer works, with nothing listed on it.
  return [...byKey.values()]
    .filter((c) => !c.fleet || c.inService !== false || c.count > 0)
    .sort((a, b) => Number(b.key !== NO_RUNNER) - Number(a.key !== NO_RUNNER) || a.name.localeCompare(b.name))
}

/** A fleet runner as its row under the fleet reads: "on 0728ee · marshellis". */
export function fleetChipLabel(chip: RunnerChip): string {
  if (!chip.fleet) return chip.name
  const machine = `on ${machineShortId(chip.fleet.instanceId)}`
  return chip.fleet.tree ? `${machine} · ${chip.fleet.tree}` : machine
}

/** The chips as the filter lists them: each fleet once, where its first runner
 *  would be, with its runners under it by machine then tree. */
export function runnerFilterRows(chips: readonly RunnerChip[]): RunnerFilterRow[] {
  const rows: RunnerFilterRow[] = []
  const fleets = new Map<string, Extract<RunnerFilterRow, { kind: 'fleet' }>>()
  for (const c of chips) {
    if (!c.fleet) {
      rows.push({ kind: 'runner', chip: c })
      continue
    }
    let f = fleets.get(c.fleet.id)
    if (!f) {
      f = { kind: 'fleet', id: c.fleet.id, name: c.fleet.name, count: 0, status: null, chips: [] }
      fleets.set(c.fleet.id, f)
      rows.push(f)
    }
    f.chips.push(c)
    f.count += c.count
    if (c.status === 'online') f.status = 'online'
    else f.status ??= c.status
  }
  for (const f of fleets.values()) f.chips.sort((a, b) => fleetChipLabel(a).localeCompare(fleetChipLabel(b)))
  return rows
}

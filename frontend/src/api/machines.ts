import { apiV2, WORKSPACE_HEADER } from './client.v2'
import type { components } from './generated'
import { unwrap } from './problem'

// The cloud machines, minute by minute (`apps/harness/machine_samples.py`).
type S = components['schemas']
export type MachineFleetOut = S['MachineFleetOut']
export type MachineDetailOut = S['MachineDetailOut']
export type MachineOut = S['MachineOut']
export type MachinePointOut = S['MachinePointOut']
export type MachineTurnOut = S['MachineTurnOut']
export type MachineDiskOut = S['MachineDiskOut']

/** `until` null is "up to now". */
export interface MachineRange { hours: number; until: string | null }

const query = (r: MachineRange) => ({ hours: r.hours, ...(r.until ? { until: r.until } : {}) })

export async function listMachines(workspace: string, range: MachineRange): Promise<MachineFleetOut> {
  const res = await apiV2.GET('/api/harness/machines/', {
    params: { query: query(range) }, headers: { [WORKSPACE_HEADER]: workspace },
  })
  return unwrap(res, 'listMachines') as unknown as MachineFleetOut
}

export async function getMachine(workspace: string, key: string, range: MachineRange): Promise<MachineDetailOut> {
  const res = await apiV2.GET('/api/harness/machines/{key}/', {
    params: { path: { key }, query: query(range) }, headers: { [WORKSPACE_HEADER]: workspace },
  })
  return unwrap(res, 'getMachine') as unknown as MachineDetailOut
}

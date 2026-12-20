import { apiV2 } from './client.v2'
import type { components } from './generated'
import { ensureOk } from './problem'

export type WorkspacePulseOut = components['schemas']['WorkspacePulseOut']
export type SystemPulseOut = components['schemas']['SystemPulseOut']
export type PulseLensOut = components['schemas']['PulseLensOut']
export type PulseMeasureOut = components['schemas']['PulseMeasureOut']
export type PulseWeekOut = components['schemas']['PulseWeekOut']
export type PulseAreasOut = components['schemas']['PulseAreasOut']
export type PulseAreaOut = components['schemas']['PulseAreaOut']

/** A workspace week by week. What comes back depends on the caller: every member gets the
 *  adoption and "you" lenses, whoever runs the workspace the platform lens and its tables too. */
export async function getWorkspacePulse(slug: string, weeks: number): Promise<WorkspacePulseOut> {
  const res = await apiV2.GET('/api/workspaces/{slug}/pulse', { params: { path: { slug }, query: { weeks } } })
  ensureOk(res, 'Failed to load the pulse')
  return res.data as unknown as WorkspacePulseOut
}

/** Every organisation's totals, for superusers. */
export async function getSystemPulse(weeks: number): Promise<SystemPulseOut> {
  const res = await apiV2.GET('/api/system/pulse', { params: { query: { weeks } } })
  ensureOk(res, 'Failed to load every organisation’s pulse')
  return res.data as unknown as SystemPulseOut
}

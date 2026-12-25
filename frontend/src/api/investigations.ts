// A failure investigation as a person reads it — its page (`/w/:workspace/investigations/:id`).
// The debugger's own reads (raw note, fingerprint, failed turns) are `get_failure_investigation`
// and are not this page's.
import { apiV2 } from './client.v2'
import type { components } from './generated'
import { ensureOk } from './problem'

export type InvestigationView = components['schemas']['InvestigationViewOut']
export type InvestigationSession = components['schemas']['InvestigationSessionOut']

/** The page's payload. 404 (an `ApiError`) when it does not exist OR you may not see it:
 *  the two are one answer on purpose. */
export async function getInvestigationView(id: number): Promise<InvestigationView> {
  const res = await apiV2.GET('/api/harness/failure-investigations/{investigation_id}/view', {
    params: { path: { investigation_id: id } },
  })
  ensureOk(res, 'Failed to load the investigation')
  return res.data as unknown as InvestigationView
}

export type InvestigationAlert = components['schemas']['InvestigationAlertOut']
export type InvestigationAlertEvent = components['schemas']['InvestigationAlertEventOut']

/** Hand it to a person with a one-line ask; what was found stays with it. Its alert is re-handed to them, and they are told
 *  once (the alert framework's hand-off). `to` is their email; "" = the debugger agent's owner. */
export async function handOffInvestigation(id: number, ask: string, to: string): Promise<void> {
  const res = await apiV2.POST('/api/harness/failure-investigations/{investigation_id}/hand-off', {
    params: { path: { investigation_id: id } },
    body: { ask, to, found: '' },
  })
  ensureOk(res, 'Could not hand it off')
}

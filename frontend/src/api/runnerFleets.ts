// The cloud fleets the signed-in person owns or is an admin of: their machines, how they are
// replaced, and how each replacement went (`apps/harness/fleet_replacements.py`). Changing a
// fleet is its owner's (`can_manage`); an admin reads it and replaces machines.
import { apiV2 } from './client.v2'
import type { components } from './generated'
import { ensureOk, unwrap } from './problem'

export type RunnerFleetOut = components['schemas']['RunnerFleetOut']
export type RunnerFleetMachineOut = components['schemas']['RunnerFleetMachineOut']
export type RunnerFleetAgentOut = components['schemas']['RunnerFleetAgentOut']
export type RunnerFleetReplacementOut = components['schemas']['RunnerFleetReplacementOut']
export type RunnerFleetReportOut = components['schemas']['RunnerFleetReportOut']
export type RunnerFleetRotationIn = components['schemas']['RunnerFleetRotationIn']
export type RunnerFleetSizeIn = components['schemas']['RunnerFleetSizeIn']
export type FleetCharterOfferOut = components['schemas']['FleetCharterOfferOut']
export type FleetCharterIn = components['schemas']['FleetCharterIn']
export type FleetCharterRsaIn = components['schemas']['FleetCharterRsaIn']
export type FleetCharterVaultOut = components['schemas']['FleetCharterVaultOut']
export type FleetCharterRecordOut = components['schemas']['FleetCharterRecordOut']
export type RunnerLeaveOut = components['schemas']['RunnerLeaveOut']
export type RunnerLeaveSessionOut = components['schemas']['RunnerLeaveSessionOut']

const fleetPath = (fleetId: string) => ({ params: { path: { fleet_id: fleetId } } })

export async function listRunnerFleets(): Promise<RunnerFleetOut[]> {
  return unwrap(await apiV2.GET('/api/harness/runner-fleets/'), 'listRunnerFleets') as RunnerFleetOut[]
}

export async function getRunnerFleet(id: string): Promise<RunnerFleetOut> {
  return unwrap(await apiV2.GET('/api/harness/runner-fleets/{fleet_id}', fleetPath(id)), 'getRunnerFleet') as RunnerFleetOut
}

export async function listFleetMachines(id: string): Promise<RunnerFleetMachineOut[]> {
  const res = await apiV2.GET('/api/harness/runner-fleets/{fleet_id}/machines', fleetPath(id))
  return unwrap(res, 'listFleetMachines') as RunnerFleetMachineOut[]
}

/** The agents routed to the fleet, and whether its machines can open each one's secrets. */
export async function listFleetAgents(id: string): Promise<RunnerFleetAgentOut[]> {
  const res = await apiV2.GET('/api/harness/runner-fleets/{fleet_id}/agents', fleetPath(id))
  return unwrap(res, 'listFleetAgents') as RunnerFleetAgentOut[]
}

export async function listFleetReplacements(id: string): Promise<RunnerFleetReplacementOut[]> {
  const res = await apiV2.GET('/api/harness/runner-fleets/{fleet_id}/replacements', fleetPath(id))
  return unwrap(res, 'listFleetReplacements') as RunnerFleetReplacementOut[]
}

export async function getFleetReport(id: string): Promise<RunnerFleetReportOut> {
  const res = await apiV2.GET('/api/harness/runner-fleets/{fleet_id}/report', fleetPath(id))
  return unwrap(res, 'getFleetReport') as RunnerFleetReportOut
}

export async function setFleetSize(id: string, body: RunnerFleetSizeIn): Promise<RunnerFleetOut> {
  const res = await apiV2.PUT('/api/harness/runner-fleets/{fleet_id}/size', { ...fleetPath(id), body })
  return unwrap(res, 'setFleetSize') as RunnerFleetOut
}

export async function setFleetRotation(id: string, body: RunnerFleetRotationIn): Promise<RunnerFleetOut> {
  const res = await apiV2.PUT('/api/harness/runner-fleets/{fleet_id}/rotation', { ...fleetPath(id), body })
  return unwrap(res, 'setFleetRotation') as RunnerFleetOut
}

/** Replace a machine; asked again while it is being emptied, try again what could not move. */
export async function replaceFleetMachine(id: string, instanceId: string): Promise<RunnerFleetReplacementOut> {
  const res = await apiV2.POST('/api/harness/runner-fleets/{fleet_id}/machines/{instance_id}/replace', {
    params: { path: { fleet_id: id, instance_id: instanceId } },
  })
  return unwrap(res, 'replaceFleetMachine') as RunnerFleetReplacementOut
}

export async function cancelFleetReplacement(id: string, replacementId: string): Promise<RunnerFleetReplacementOut> {
  const res = await apiV2.POST('/api/harness/runner-fleets/{fleet_id}/replacements/{replacement_id}/cancel', {
    params: { path: { fleet_id: id, replacement_id: replacementId } },
  })
  return unwrap(res, 'cancelFleetReplacement') as RunnerFleetReplacementOut
}

export type FleetAdmin = components['schemas']['RunnerAdminOut']

export async function listFleetAdmins(id: string): Promise<FleetAdmin[]> {
  const res = await apiV2.GET('/api/harness/runner-fleets/{fleet_id}/admins', fleetPath(id))
  return Array.from(unwrap(res, 'listFleetAdmins'))
}

export async function grantFleetAdmin(id: string, email: string): Promise<FleetAdmin> {
  const res = await apiV2.POST('/api/harness/runner-fleets/{fleet_id}/admins', { ...fleetPath(id), body: { email } })
  return unwrap(res, 'grantFleetAdmin')
}

export async function revokeFleetAdmin(id: string, userId: number): Promise<void> {
  const res = await apiV2.DELETE('/api/harness/runner-fleets/{fleet_id}/admins/{user_id}', {
    params: { path: { fleet_id: id, user_id: userId } },
  })
  ensureOk(res, 'revokeFleetAdmin')
}

/** Where emptying one runner stands, session by session (its owner and administrators). */
export async function getRunnerLeave(runnerId: string): Promise<RunnerLeaveOut> {
  const res = await apiV2.GET('/api/harness/runners/{runner_id}/leave', {
    params: { path: { runner_id: runnerId } },
  })
  return unwrap(res, 'getRunnerLeave') as RunnerLeaveOut
}

/** For each organisation the fleet serves: what approving it for that organisation's vaults signs. */
export async function getFleetCharter(id: string): Promise<FleetCharterOfferOut[]> {
  const res = await apiV2.GET('/api/harness/runner-fleets/{fleet_id}/charter', fleetPath(id))
  return unwrap(res, 'getFleetCharter') as FleetCharterOfferOut[]
}

/** Every vault of the organisation, and whether I can open it to write an approval into it. */
export async function getFleetCharterVaults(id: string, tree: string | null): Promise<FleetCharterVaultOut[]> {
  const res = await apiV2.GET('/api/harness/runner-fleets/{fleet_id}/charter/vaults',
    { params: { path: { fleet_id: id }, query: tree ? { tree } : {} } })
  return unwrap(res, 'getFleetCharterVaults') as FleetCharterVaultOut[]
}

/** My live fleet approvals for the organisation of an agent's vault or a workspace vault. */
export async function getMyFleetCharters(q: { agent?: string; vault?: string }): Promise<FleetCharterRecordOut[]> {
  const res = await apiV2.GET('/api/harness/runner-fleets/charters/mine', { params: { query: q } })
  return unwrap(res, 'getMyFleetCharters') as FleetCharterRecordOut[]
}

/** Store my signature over the charter (asks for a passkey when the session needs one). */
export async function signFleetCharter(id: string, body: FleetCharterIn): Promise<FleetCharterOfferOut[]> {
  const res = await apiV2.POST('/api/harness/runner-fleets/{fleet_id}/charter', { ...fleetPath(id), body })
  return unwrap(res, 'signFleetCharter') as FleetCharterOfferOut[]
}

/** Store my signature that my approval covers the fleet's RSA key too (a passkey, as above). */
export async function signFleetCharterRsa(id: string, body: FleetCharterRsaIn): Promise<FleetCharterOfferOut[]> {
  const res = await apiV2.POST('/api/harness/runner-fleets/{fleet_id}/charter/rsa', { ...fleetPath(id), body })
  return unwrap(res, 'signFleetCharterRsa') as FleetCharterOfferOut[]
}

export async function withdrawFleetCharter(id: string, tree: string | null): Promise<FleetCharterOfferOut[]> {
  const res = await apiV2.POST('/api/harness/runner-fleets/{fleet_id}/charter/withdraw', { ...fleetPath(id), body: { tree } })
  return unwrap(res, 'withdrawFleetCharter') as FleetCharterOfferOut[]
}

/** Approve the RSA-4096 key the fleet's stack made after the fleet was approved (its owner,
 *  from a browser: the API client answers `step_up_required` with a passkey and retries). */
export async function approveFleetRsaKey(id: string): Promise<RunnerFleetOut> {
  const res = await apiV2.POST('/api/harness/runner-fleets/{fleet_id}/rsa-key/approve', fleetPath(id))
  return unwrap(res, 'approveFleetRsaKey') as RunnerFleetOut
}

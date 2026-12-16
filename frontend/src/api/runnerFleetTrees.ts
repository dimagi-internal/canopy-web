// A runner fleet serving one more workspace tree: its owner offers the fleet's machines
// (`fleet.sh up --runners`), and a person who may run work in THAT tree approves here
// with a passkey. Its own module so the approve page can be tested without ./harness.
import { apiV2 } from './client.v2'
import type { components } from './generated'
import { unwrap } from './problem'

export type RunnerFleetTreeOut = components['schemas']['RunnerFleetTreeOut']

export async function getRunnerFleetTree(id: string): Promise<RunnerFleetTreeOut> {
  const res = await apiV2.GET('/api/harness/runner-fleets/trees/{tree_id}', {
    params: { path: { tree_id: id } },
  })
  return unwrap(res, 'getRunnerFleetTree') as RunnerFleetTreeOut
}

/** pending → active. Browser session + a fresh passkey step-up: a 403
 *  `step_up_required` is answered by `apiV2`'s step-up middleware, which asks for
 *  the passkey and retries this call. */
export async function approveRunnerFleetTree(id: string): Promise<RunnerFleetTreeOut> {
  const res = await apiV2.POST('/api/harness/runner-fleets/trees/{tree_id}/approve', {
    params: { path: { tree_id: id } },
    body: {},
  })
  return unwrap(res, 'approveRunnerFleetTree') as RunnerFleetTreeOut
}

/** What this tree's people call the fleet (the fleet's owner only). Display only: runner names
 *  and ids, and so routing, do not change. */
export async function renameRunnerFleetTree(id: string, name: string): Promise<RunnerFleetTreeOut> {
  const res = await apiV2.PUT('/api/harness/runner-fleets/trees/{tree_id}/name', {
    params: { path: { tree_id: id } },
    body: { name },
  })
  return unwrap(res, 'renameRunnerFleetTree') as RunnerFleetTreeOut
}

/** Approve the RSA-4096 key a tree's stack made after the tree was approved (an admin of the
 *  tree's root, behind a passkey step-up, as for approving the tree). */
export async function approveRunnerFleetTreeRsaKey(id: string): Promise<RunnerFleetTreeOut> {
  const res = await apiV2.POST('/api/harness/runner-fleets/trees/{tree_id}/rsa-key/approve', {
    params: { path: { tree_id: id } },
  })
  return unwrap(res, 'approveRunnerFleetTreeRsaKey') as RunnerFleetTreeOut
}

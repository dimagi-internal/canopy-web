import { apiV2 } from './client.v2'
import type { components } from './generated'
import { unwrap } from './problem'

export type Coach = components['schemas']['CoachingRoleOut']
export type CoachIn = components['schemas']['CoachingRoleIn']

/** Who coaches this workspace and the workspaces below it: what a person agrees to when they opt in. Any member. */
export async function listCoaches(slug: string): Promise<Coach[]> {
  const res = await apiV2.GET('/api/coaching/workspaces/{slug}/coaches/', { params: { path: { slug } } })
  return unwrap(res, 'Failed to load the coaches') as Coach[]
}

/** Owners: designate a coach, an agent of this workspace's tree (`agent`) or a member (`email`). */
export async function addCoach(slug: string, body: CoachIn): Promise<Coach> {
  const res = await apiV2.POST('/api/coaching/workspaces/{slug}/coaches/', { params: { path: { slug } }, body })
  return unwrap(res, 'Failed to add the coach') as Coach
}

/** Owners: stop a coach coaching this workspace; its next read through this role is refused. */
export async function removeCoach(slug: string, roleId: number): Promise<void> {
  const res = await apiV2.DELETE('/api/coaching/workspaces/{slug}/coaches/{role_id}/', {
    params: { path: { slug, role_id: roleId } },
  })
  unwrap(res, 'Failed to remove the coach')
}

export type CoachCandidate = components['schemas']['CoachCandidateOut']

/** Owners: the agents they may name as this workspace's coach: its tree's, and their own agents elsewhere whose
 *  login is a member here. */
export async function listCoachCandidates(slug: string): Promise<CoachCandidate[]> {
  const res = await apiV2.GET('/api/coaching/workspaces/{slug}/coach-candidates/', { params: { path: { slug } } })
  return unwrap(res, 'Failed to load the agents') as CoachCandidate[]
}

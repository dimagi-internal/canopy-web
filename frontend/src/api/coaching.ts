import { apiV2 } from './client.v2'
import type { components } from './generated'
import { unwrap } from './problem'
import { pin } from './requestHelpers'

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

/** The agents of this workspace and the ones below it you can see: who may be named a coach here. */
export async function listWorkspaceAgents(slug: string): Promise<{ slug: string; name: string }[]> {
  const res = await apiV2.GET('/api/agents/', { params: { query: { limit: 200 } }, ...pin(slug) })
  const body = unwrap(res, 'Failed to load the agents') as { readonly items: ArrayLike<{ slug: string; name?: string }> }
  return Array.from(body.items).map((a) => ({ slug: a.slug, name: a.name || a.slug }))
}

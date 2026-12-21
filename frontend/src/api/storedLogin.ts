// Uses of agents' STORED canopy login (the vault's CANOPY_WEB_PAT), recorded by canopy-web
// while that fallback is under review. Workspace owners and superusers only.
import { apiV2 } from './client.v2'
import type { components } from './generated'
import { unwrap } from './problem'

export type StoredLoginUseOut = components['schemas']['StoredLoginUseOut']

export async function listStoredLoginUses(agent: string, since?: string): Promise<StoredLoginUseOut[]> {
  const res = await apiV2.GET('/api/agents/stored-login-uses', {
    params: { query: { agent, ...(since ? { since } : {}) } },
  })
  return Array.from(unwrap(res, 'listStoredLoginUses')) as StoredLoginUseOut[]
}

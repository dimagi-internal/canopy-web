/**
 * Your copies of apps' keys (docs/architecture/app-encryption.md), carried over when you replace your vault key.
 * No machine passes an app's key on, so the copy the OLD key opens is wrapped to the new one in this browser and
 * sent with it: canopy-web stores both in one step, or neither.
 */
import type { AppKeyCopy, AppKeyCopyIn } from '@/api/vault'
import type { Target } from './agentVault'
import { unwrapKey, type Envelope } from './registry'
import type { Unlocked } from './userKey'
import { wrapKeyTo } from './writers'
import { memberInfo } from './zk'

export interface OpenAppKey { copy: AppKeyCopy; vk: Uint8Array }

/** Only I can open this app's data. */
export const onlyMine = (copies: AppKeyCopy[]): AppKeyCopy[] => copies.filter((c) => !c.others.length)

/** Each copy, opened with my current vault key. One that does not open stops the change when it is the only one there is. */
export async function openAppKeys(copies: AppKeyCopy[], old: Unlocked): Promise<OpenAppKey[]> {
  const open: OpenAppKey[] = []
  for (const copy of copies) {
    try {
      open.push({ copy, vk: await unwrapKey(copy.wrap as unknown as Envelope, old, memberInfo(copy.binding_id, copy.kv, old.userId)) })
    } catch (e) {
      if (!copy.others.length) {
        throw new Error(`Your current key does not open your copy of ${copy.name}’s key, and nobody else holds one. Nothing was changed.`, { cause: e })
      }
    }
  }
  return open
}

export async function wrapAppKeys(open: OpenAppKey[], to: Target): Promise<AppKeyCopyIn[]> {
  return Promise.all(open.map(async ({ copy, vk }) => ({
    vault_id: copy.vault_id, kv: copy.kv, wrap: await wrapKeyTo(vk, to, () => memberInfo(copy.binding_id, copy.kv, to.target), to.ecdhJkt),
  })))
}

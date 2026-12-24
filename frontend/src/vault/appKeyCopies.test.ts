// @vitest-environment jsdom
// My copies of apps' keys through a change of my vault key, with the real crypto.
import { describe, expect, it } from 'vitest'
import type { AppKeyCopy } from '@/api/vault'
import { onlyMine, openAppKeys, wrapAppKeys } from './appKeyCopies'
import type { Unlocked } from './userKey'
import { generateKeyPair, memberInfo, randomBytes, wrapEcdhEs } from './zk'

async function key(userId = '1') {
  const pair = await generateKeyPair()
  return { userId, privateKey: pair.privateKey, publicJwk: pair.publicJwk } as Unlocked
}
const held = async (vk: Uint8Array, to: Unlocked, others: string[] = []) => ({
  vault_id: 'v', binding_id: 'vault:v', name: 'Ledger', workspace: 'w', kv: 3, others,
  wrap: await wrapEcdhEs(vk, to.publicJwk, memberInfo('vault:v', 3, to.userId)),
}) as unknown as AppKeyCopy

describe('my copies of apps’ keys', () => {
  it('open with my new vault key after it replaces the old one, and only with that', async () => {
    const [was, now, vk] = [await key(), await key(), randomBytes(32)]
    const [sent] = await wrapAppKeys(await openAppKeys([await held(vk, was)], was),
      { kind: 'member', target: '1', publicJwk: now.publicJwk, ecdhJkt: '' })
    expect([sent.vault_id, sent.kv]).toEqual(['v', 3])
    const stored = { ...await held(vk, was), wrap: sent.wrap } as AppKeyCopy
    expect((await openAppKeys([stored], now))[0].vk).toEqual(vk)
    await expect(openAppKeys([stored], was)).rejects.toThrow('Nothing was changed')
  })

  it('stop the change when mine is the only one and does not open; are left behind when someone can let me back in', async () => {
    const [me, other, vk] = [await key(), await key(), randomBytes(32)]
    const [alone, shared] = [await held(vk, other), await held(vk, other, ['b@x'])]
    await expect(openAppKeys([alone], me)).rejects.toThrow('Ledger')
    expect(await openAppKeys([shared], me)).toEqual([])
    expect(onlyMine([alone, shared])).toEqual([alone])
  })
})

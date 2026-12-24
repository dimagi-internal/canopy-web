import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { ZkStateOut } from '@/api/vault'
import type * as VaultApi from '@/api/vault'

const report = vi.fn<typeof VaultApi.reportRotationEntry>(async () => undefined)
vi.mock(import('@/api/vault'), () => ({ reportRotationEntry: (...a) => report(...a) }))

const { campaignRotationDue, campaignRotationText, rotateForCampaign } = await import('./campaignRotation')

function state(over: Partial<ZkStateOut> = {}): ZkStateOut {
  return {
    agent: 'eva', agent_id: '7', enabled: true, kv: 3, pending: [], rotation_recommended: false,
    wraps: [{ kind: 'member', kv: 3, target: '12', wrap: {}, created_at: '' } as ZkStateOut['wraps'][number]],
    rotation: { campaign: 'c1', entry: 'i1', reason: 'move to RSA-4096', mode: 'immediate', required: true, due: true,
                state: 'ready', lacking: [{ kind: 'device', target: 'd', label: 'box', reason: 'no_rsa_key', detail: '' }] },
    ...over,
  } as ZkStateOut
}

describe('a rotation campaign, as the vault page sees it', () => {
  beforeEach(() => report.mockClear())

  it('is due for someone holding a copy of the current key only', () => {
    expect(campaignRotationDue(state(), 12)).toBe(true)
    expect(campaignRotationDue(state(), '12')).toBe(true)
    expect(campaignRotationDue(state(), 13)).toBe(false)
    expect(campaignRotationDue(state(), null)).toBe(false)
    expect(campaignRotationDue(state({ rotation: { ...state().rotation!, due: false } }), 12)).toBe(false)
    expect(campaignRotationDue(state({ rotation: null }), 12)).toBe(false)
  })

  it('says why, and who is left out when it is required', () => {
    expect(campaignRotationText(state())).toContain('move to RSA-4096')
    expect(campaignRotationText(state())).toContain('1 holder without a key')
  })

  it('reports the start, and a failure with its reason', async () => {
    await expect(rotateForCampaign(state(), async () => 'rotated')).resolves.toBe('rotated')
    expect(report).toHaveBeenCalledWith('i1', 'started')
    await expect(rotateForCampaign(state(), async () => { throw new Error('no recovery code') }))
      .rejects.toThrow('no recovery code')
    expect(report).toHaveBeenLastCalledWith('i1', 'failed', 'no recovery code')
  })
})

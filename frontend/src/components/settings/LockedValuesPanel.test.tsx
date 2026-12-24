// @vitest-environment jsdom
// Values still locked to their first readers: listed vault by vault, by who can open each, and
// re-locked under each vault's key with one unlock.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, screen } from '@testing-library/react'
import type * as VaultApi from '@/api/vault'
import type * as PasskeysApi from '@/api/passkeys'
import { partial } from '@/testing/partial'

const api = vi.hoisted(() => ({ getMyLockedValues: vi.fn<typeof VaultApi.getMyLockedValues>() }))
vi.mock(import('@/api/vault'), () => api)
const ops = vi.hoisted(() => ({
  unlockVaultKey: vi.fn(async () => ({ userId: '1' })),
  convertLocked: vi.fn(),
}))
vi.mock('@/vault/operations', () => ops)
vi.mock(import('@/api/passkeys'), () => ({
  getStepUpStatus: vi.fn<typeof PasskeysApi.getStepUpStatus>(async () => partial({ active: true, until: new Date(Date.now() + 290_000).toISOString(), has_passkey: true })),
}))

const { LockedValuesPanel } = await import('./LockedValuesPanel')
const { renderApp } = await import('@/testing/render')

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

const row = (agent: string, over: Record<string, unknown> = {}) => ({
  vault_id: `v-${agent}`, workspace: 'marshellis', agent, kv: 1, yours: ['CANOPY_WEB_PAT'], others: [],
  others_can: [], machines_only: [], can_convert: true, reason: '', ...over })

describe('LockedValuesPanel', () => {
  it('shows nothing when no vault holds a locked value', async () => {
    api.getMyLockedValues.mockResolvedValue([])
    renderApp(<LockedValuesPanel />)
    await Promise.resolve()
    expect(screen.queryByTestId('locked-values')).toBeNull()
  })

  it('names who can open each, re-locks with one unlock, and reports each vault', async () => {
    api.getMyLockedValues.mockResolvedValue([
      row('bailey', { yours: ['CANOPY_WEB_PAT', 'HOUSEHOLD_TEST_CANOPY_PAT'] }),
      row('hal', { others: ['WORKSPACE_DEMO_URL'], others_can: ['ann@dimagi.com'], machines_only: ['GOG'] }),
      row('neo', { can_convert: false, reason: 'no_copy' }),
    ])
    ops.convertLocked.mockImplementation(async (slug: string, unlock: () => Promise<unknown>) => {
      await unlock()
      if (slug === 'hal') throw new Error('changed since you read it')
      return { converted: ['CANOPY_WEB_PAT', 'HOUSEHOLD_TEST_CANOPY_PAT'], left: [] }
    })
    renderApp(<LockedValuesPanel />)
    expect((await screen.findByTestId('locked-values-yours-bailey')).textContent)
      .toBe('Will re-lock: CANOPY_WEB_PAT, HOUSEHOLD_TEST_CANOPY_PAT')
    expect(screen.getByTestId('locked-values-others-hal').textContent).toMatch(/WORKSPACE_DEMO_URL: locked to ann@dimagi.com/)
    expect(screen.getByTestId('locked-values-machines-hal').textContent).toMatch(/GOG: locked to machines only/)
    expect(screen.getByTestId('locked-values-reason-neo').textContent).toMatch(/no copy/)
    expect(screen.getByTestId('locked-values-run').textContent).toMatch(/all 2 vaults/)
    fireEvent.click(screen.getByTestId('locked-values-run'))
    expect((await screen.findByTestId('locked-values-done-bailey')).textContent)
      .toBe('Re-locked under the vault key: CANOPY_WEB_PAT, HOUSEHOLD_TEST_CANOPY_PAT')
    expect((await screen.findByTestId('locked-values-error-hal')).textContent).toMatch(/changed since you read it/)
    expect(ops.unlockVaultKey).toHaveBeenCalledTimes(1)
    expect(ops.convertLocked.mock.calls.map((c) => [(c as unknown[])[0], (c as unknown[])[2]]))
      .toEqual([['bailey', 'marshellis'], ['hal', 'marshellis']])
  })
})

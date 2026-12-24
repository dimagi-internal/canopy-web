// @vitest-environment jsdom
// The opened app locks itself when nobody uses it. What counts as use: useIdleLock.test.ts.
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import type * as AppVaultModule from '@/vault/appVault'
import type { AppVault, InstalledApp } from '@/api/workspaceApps'

const state = {
  zk: { agent_id: 'vault:1', kv: 1, pending: [], values: {}, rotation_recommended: false,
        wraps: [{ kind: 'member', kv: 1, target: '1', label: 'me@x', current: true }] },
  data_key: 1, clear: 0, stale: 0, version: { number: 1, note: '', published_by: '', reach_changes: [] },
} as unknown as AppVault

vi.mock('@/auth/AuthProvider', () => ({ useAuth: () => ({ user: { user_id: 1 } }) }))
vi.mock(import('@/api/workspaceApps'), async (orig) => ({ ...(await orig()), getAppVault: async () => state }))
vi.mock('@/vault/useVaultUnlock', () => ({ useVaultUnlock: () => ({ unlock: async () => ({}), element: null }) }))
vi.mock('@/vault/PersonTrustPrompt', () => ({ usePersonTrust: () => ({ confirm: async () => false, element: null }) }))
vi.mock('@/vault/appVault', async (orig) => ({
  ...(await orig<typeof AppVaultModule>()),
  openAppVault: async () => ({ vk: new Uint8Array(), kv: 1, bindingId: 'vault:1', dataKeys: new Map(), current: 1, approvedVersion: 1 }),
}))

import { useAppEncryption } from './useAppEncryption'
import { IDLE_LOCK_MS } from './useIdleLock'

const app = { key: 'k', name: 'Ledger', needs_key: true, live_version: 1 } as unknown as InstalledApp
const noop = () => undefined
function Host() {
  const { appKey, gate, bar } = useAppEncryption('w', app, true, noop)
  return <>{gate}{bar}<p data-testid="held">{appKey ? 'open' : 'locked'}</p></>
}
let hidden = false
const look = (away: boolean) => act(() => {
  hidden = away
  document.dispatchEvent(new Event('visibilitychange'))
})
const held = () => screen.getByTestId('held').textContent

beforeEach(async () => {
  vi.useFakeTimers()
  hidden = false
  Object.defineProperty(document, 'hidden', { configurable: true, get: () => hidden })
  render(<Host />)
  await act(async () => { await vi.advanceTimersByTimeAsync(0) })
  fireEvent.click(screen.getByTestId('app-key-unlock'))
  await act(async () => { await vi.advanceTimersByTimeAsync(0) })
  expect(held()).toBe('open')
})
afterEach(() => { cleanup(); vi.useRealTimers() })

it('stays open while someone uses it, or leaves for a short time', () => {
  act(() => { vi.advanceTimersByTime(IDLE_LOCK_MS - 1000) })
  fireEvent.pointerDown(document.body)
  look(true)
  act(() => { vi.advanceTimersByTime(IDLE_LOCK_MS - 1000) })
  look(false)
  expect(held()).toBe('open')
})

it('locks on screen too once nobody touches it, and says why', () => {
  act(() => { vi.advanceTimersByTime(IDLE_LOCK_MS) })
  expect(held()).toBe('locked')
  expect(screen.getByTestId('app-key-gate').textContent).toContain('Locked after 15 minutes without use')
})

it('locks once the tab has been hidden for the time', () => {
  look(true)
  act(() => { vi.advanceTimersByTime(IDLE_LOCK_MS) })
  expect(held()).toBe('locked')
})

it('locks on the way back when the computer slept through the timer', () => {
  look(true)
  vi.setSystemTime(Date.now() + IDLE_LOCK_MS + 1)
  look(false)
  expect(held()).toBe('locked')
})

// @vitest-environment jsdom
// "Your agents" on the Security card: status only. Keeping an
// agent's secrets private is never a per-agent step, so there is no button —
// only who is waiting, and where to let them in.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import type * as AgentsApi from '@/api/agents'
import type * as VaultApi from '@/api/vault'
import type * as DeviceKeysApi from '@/api/deviceKeys'
import { partial } from '@/testing/partial'

const agents = vi.hoisted(() => ({ listAgents: vi.fn<typeof AgentsApi.listAgents>() }))
vi.mock(import('@/api/agents'), () => agents)
const vault = vi.hoisted(() => ({ getZkState: vi.fn<typeof VaultApi.getZkState>() }))
vi.mock(import('@/api/vault'), () => vault)
const deviceKeys = vi.hoisted(() => ({ listRunnerDeviceKeys: vi.fn<typeof DeviceKeysApi.listRunnerDeviceKeys>(async () => []) }))
vi.mock(import('@/api/deviceKeys'), () => deviceKeys)

const { ZkAgentsPanel } = await import('./ZkAgentsPanel')
const { renderApp } = await import('@/testing/render')
const { makeMe } = await import('@/testing/factories')

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('ZkAgentsPanel', () => {
  it('shows each vault agent as private, names who is waiting, and has no buttons', async () => {
    agents.listAgents.mockResolvedValue(partial({ items: [{ slug: 'hal', name: 'Hal' },
      { slug: 'eva', name: 'Eva' }, { slug: 'ada', name: 'Ada' },
      { slug: 'ace', name: 'ACE' }] }))
    vault.getZkState.mockImplementation(async (slug: string) => {
      if (slug === 'ace') throw new Error('403') // not mine
      if (slug === 'hal') return partial({ enabled: true, kv: 1, pending: [], sealed: [] })
      // Born (kv 0): every eligible principal is "pending" before a key exists — nobody is waiting.
      if (slug === 'eva') return partial({ enabled: true, kv: 0, pending: [{ kind: 'device', target: 'dk', runner_name: 'cloud-ec2-2' }], sealed: ['gog-token'] })
      return partial({ enabled: true, kv: 1, pending: [{ kind: 'device', target: 'dk', runner_name: 'cloud-ec2-2' }] })
    })
    render(<ZkAgentsPanel />)
    expect((await screen.findByTestId('zk-agent-status-hal')).textContent).toBe('Private ✓')
    expect(screen.getByTestId('zk-agent-status-eva').textContent).toBe('Private ✓')
    expect(screen.getByTestId('zk-agent-status-ada').textContent).toMatch(/^cloud-ec2-2 waiting — approve it under Your runners/)
    expect(screen.getByTestId('zk-agent-status-ada').querySelector('a')!.getAttribute('href')).toBe('/settings?device_key=dk#your-runners')
    expect(screen.queryByTestId('zk-agent-ace')).toBeNull()
    expect(screen.queryByRole('button')).toBeNull()
    expect(document.body.textContent).not.toMatch(/finish|\block\b|vault key|zero-knowledge/i)
  })

  it('says who can open each agent, in plain words', async () => {
    agents.listAgents.mockResolvedValue(partial({ items: [{ slug: 'hal', name: 'Hal' },
      { slug: 'eva', name: 'Eva' }] }))
    const w = (kind: 'device' | 'member' | 'recovery', target: string | null, label: string, current = true) => ({ kind, kv: 1, target, label, current })
    vault.getZkState.mockImplementation(async (slug: string) => slug === 'eva'
      ? partial({ enabled: true, kv: 0, wraps: [], pending: [], sealed: [] })
      : partial({ enabled: true, kv: 1, pending: [], sealed: [], wraps: [
        w('recovery', null, ''), w('member', '7', 'jj@dimagi.com'), w('member', '9', 'gone@dimagi.com', false),
        w('device', 'dk1', 'acedimagi-mbp-cdp · Jonathans-MBP (Darwin)'),
        w('device', 'dk2', 'cloud-ec2-2 · cloud-ec2-2 (EC2 instance role)'),
        { ...w('device', 'dk0', 'old · old'), kv: 0 }] }))
    deviceKeys.listRunnerDeviceKeys.mockResolvedValue(partial([{ id: 'dk1', runner_name: 'acedimagi-mbp-cdp',
      runner_host: 'acedimagi@Jonathans-MacBook-Pro.local', runner_kind: 'emdash', kind: 'secure-enclave',
      ecdh_store: '', can_open: [] }]))
    renderApp(<ZkAgentsPanel />, { me: makeMe({ email: 'jj@dimagi.com' }) })
    await screen.findByTestId('zk-agent-holders-eva')
    await vi.waitFor(() => expect(screen.getByTestId('zk-agent-holders-hal').textContent)
      .toBe(' — can be opened by: you, MacBook (acedimagi), cloud-ec2-2'))
    // No key of its own yet: each secret is sealed to you and approved machines as it arrives.
    expect(screen.getByTestId('zk-agent-holders-eva').textContent).toBe(' — can be opened by: you and the runners you approve')
  })

  it('says so when no agent I administer keeps secrets here', async () => {
    agents.listAgents.mockResolvedValue(partial({ items: [{ slug: 'lex', name: 'lex' }] }))
    vault.getZkState.mockRejectedValue(new Error('403')) // not one I administer
    render(<ZkAgentsPanel />)
    expect(await screen.findByTestId('zk-agents-none')).toBeTruthy()
  })
})

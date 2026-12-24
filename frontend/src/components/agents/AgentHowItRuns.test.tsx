// @vitest-environment jsdom
//
// The two ways an agent runs, as its Settings shows them: in your own Claude Code
// (no runner) and on its own (a runner). The lights are pure functions of the
// reads, tested alone; the render checks what each card lists.
import { cleanup, screen, waitFor, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import type { AgentLicenseOut } from '@/api/agents'
import type { RunnerDeviceKeyOut } from '@/api/deviceKeys'
import type { RunnerOut } from '@/api/harness'
import { makeMe, makeRunner } from '@/testing/factories'
import { renderApp } from '@/testing/render'
import type { ZkStateOut } from '@/api/vault'
import type * as AgentsApi from '@/api/agents'
import type * as HarnessApi from '@/api/harness'
import type * as DeviceKeysApi from '@/api/deviceKeys'
import type * as SchedulesApi from '@/api/schedules'
import type * as VaultApi from '@/api/vault'
import { partial } from '@/testing/partial'

const api = vi.hoisted(() => ({
  listAgentLicenses: vi.fn<typeof AgentsApi.listAgentLicenses>(),
  getAgentDefaultOrder: vi.fn<typeof AgentsApi.getAgentDefaultOrder>(),
  getAgentRunnerRules: vi.fn<typeof AgentsApi.getAgentRunnerRules>(),
  listRunners: vi.fn<typeof HarnessApi.listRunners>(),
  listRunnerDeviceKeys: vi.fn<typeof DeviceKeysApi.listRunnerDeviceKeys>(),
  getAgentDeviceKeys: vi.fn<typeof DeviceKeysApi.getAgentDeviceKeys>(),
  listSchedules: vi.fn<typeof SchedulesApi.listSchedules>(),
  getZkState: vi.fn<typeof VaultApi.getZkState>(),
}))
vi.mock(import('@/api/agents'), () => ({
  listAgentLicenses: api.listAgentLicenses,
  getAgentDefaultOrder: api.getAgentDefaultOrder,
  getAgentRunnerRules: api.getAgentRunnerRules,
}))
vi.mock(import('@/api/harness'), () => ({ listRunners: api.listRunners }))
vi.mock(import('@/api/deviceKeys'), () => ({
  listRunnerDeviceKeys: api.listRunnerDeviceKeys,
  getAgentDeviceKeys: api.getAgentDeviceKeys,
}))
vi.mock(import('@/api/schedules'), () => ({ listSchedules: api.listSchedules }))
vi.mock(import('@/api/vault'), () => ({ getZkState: api.getZkState }))
const me = makeMe({ email: 'me@dimagi.com' })

const { AgentHowItRuns, viewerReadiness, vaultReach } = await import('./AgentHowItRuns')

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

const runner = (id: string, over: Partial<RunnerOut> = {}) =>
  makeRunner({ id, name: id, owner_email: 'x@dimagi.com', ...over })
const key = (id: string, runnerId: string, over: Partial<RunnerDeviceKeyOut> = {}) =>
  ({ id, runner: runnerId, runner_name: runnerId, status: 'active', can_open: [], zk_pending_agents: [], ...over }) as unknown as RunnerDeviceKeyOut
const license = (over: Partial<AgentLicenseOut> = {}) =>
  ({ user_id: 1, email: 'me@dimagi.com', name: 'Me', status: 'active', private_runners: ['my-mac'],
     last_used_at: null, ...over }) as unknown as AgentLicenseOut

describe('viewerReadiness', () => {
  const mine = runner('my-mac', { private: true, owner_email: 'me@dimagi.com' })
  const base = { slug: 'hal', email: 'me@dimagi.com', runners: [mine, runner('cloud-1')] }

  it('is off with no computer of yours', () => {
    expect(viewerReadiness({ ...base, license: undefined, keys: [key('k0', 'cloud-1')] }).light).toBe('off')
  })
  it('is ready when your computer can open its vault', () => {
    const r = viewerReadiness({ ...base, license: license(),
      keys: [key('k1', 'my-mac', { can_open: [{ slug: 'hal', name: 'Hal' }] } as never)] })
    expect(r).toEqual({ light: 'ready', text: 'Ready: my-mac can read its secrets.' })
  })
  it('waits on a key to approve, or a vault grant', () => {
    expect(viewerReadiness({ ...base, license: license(), keys: [key('k1', 'my-mac', { status: 'pending' })] }).light)
      .toBe('waiting')
    const grant = viewerReadiness({ ...base, license: license(),
      keys: [key('k1', 'my-mac', { zk_pending_agents: ['hal'] } as never)] })
    expect(grant.text).toMatch(/^Grant pending/)
  })
  it('counts a computer without the runner app, which no runner list shows', () => {
    const laptop = key('k2', 'aath-mbp', { runner_kind: 'computer', can_open: [{ slug: 'hal', name: 'Hal' }] } as never)
    expect(viewerReadiness({ ...base, license: license(), keys: [laptop] }))
      .toEqual({ light: 'ready', text: 'Ready: aath-mbp can read its secrets.' })
    expect(viewerReadiness({ ...base, license: license(),
      keys: [key('k3', 'aath-mbp', { runner_kind: 'computer', status: 'pending' } as never)] }).light).toBe('waiting')
  })
  it('says a revoked licence plainly', () => {
    expect(viewerReadiness({ ...base, license: license({ status: 'revoked' }), keys: [] }).text).toMatch(/revoked/)
  })
})

describe('vaultReach', () => {
  const zk = {
    enabled: true, kv: 2,
    wraps: [{ kind: 'device', kv: 2, target: 'k1', current: true }, { kind: 'device', kv: 1, target: 'k2', current: true }],
    pending: [{ kind: 'device', target: 'k3', runner: 'box-c' }],
  } as unknown as ZkStateOut
  const keys = [key('k1', 'box-a'), key('k2', 'box-b'), key('k3', 'box-c'), key('k4', 'box-d', { status: 'pending' })]

  it('reads, grant pending, key pending, or none', () => {
    expect(vaultReach('box-a', zk, keys)).toBe('reads')
    expect(vaultReach('box-b', zk, keys)).toBe('none') // its wrap is for an older key version
    expect(vaultReach('box-c', zk, keys)).toBe('grant-pending')
    expect(vaultReach('box-d', zk, keys)).toBe('key-pending')
  })
})

describe('AgentHowItRuns', () => {
  function setup({ admin }: { admin: boolean }) {
    api.listAgentLicenses.mockResolvedValue([license(), license({ user_id: 2, email: 'b@dimagi.com', name: 'Beth', status: 'requested' })])
    api.listRunners.mockResolvedValue([runner('cloud-1'), runner('my-mac', { private: true, owner_email: 'me@dimagi.com' })])
    api.listRunnerDeviceKeys.mockResolvedValue([])
    api.getAgentDefaultOrder.mockResolvedValue(partial({ own: true, runners: [
      { runner_id: 'cloud-1', runner_name: 'cloud-1', kind: 'cloud', rank: 0, online: true, ready: true, enabled: true },
    ] }))
    api.getAgentRunnerRules.mockResolvedValue(partial([{ source: 'email', actor: '', rank: 0, runner_id: 'my-mac', runner_name: 'my-mac' }]))
    api.listSchedules.mockResolvedValue(partial([{ enabled: true }, { enabled: false }, { enabled: true }]))
    api.getZkState.mockResolvedValue(partial({ enabled: true, kv: 1, wraps: [], pending: [{ kind: 'device', target: 'k9', runner: 'cloud-1' }] }))
    api.getAgentDeviceKeys.mockResolvedValue([key('k9', 'cloud-1')])
    renderApp(<AgentHowItRuns slug="hal" name="Hal" isAdmin={admin} />,
      { at: '/w/connect/agents/hal/settings', path: '/w/:workspace/agents/:slug/settings', me })
  }

  it('shows both ways: the command and who uses it directly, and the runners it routes to', async () => {
    setup({ admin: true })
    const yourself = screen.getByRole('group', { name: 'Use it yourself in Claude Code' })
    expect(within(yourself).getByTestId('agent-use-command').textContent).toBe('canopy agent use hal')
    expect(await within(yourself).findByText('Me')).toBeTruthy()
    expect(within(yourself).queryByText('Beth')).toBeNull() // requested, not using it
    expect(within(yourself).getByText(/1 requested/)).toBeTruthy()
    expect(within(yourself).getByTestId('viewer-readiness').dataset.light).toBe('off')

    const own = screen.getByRole('group', { name: 'Let it run on its own' })
    const rows = await within(own).findByTestId('routed-runners')
    await waitFor(() => expect(within(rows).getByText(/private/)).toBeTruthy())
    expect(rows.querySelector('[data-runner="cloud-1"]')?.textContent).toMatch(/shared · ready/)
    expect(rows.querySelector('[data-runner="my-mac"]')?.textContent).toMatch(/Email/)
    expect((await within(own).findByTestId('vault-cloud-1')).textContent).toBe('grant pending')
    expect(within(own).getByTestId('grant-pending').textContent).toMatch(/1 runner cannot open its vault/)
    expect(within(own).getByTestId('schedule-count').textContent).toMatch(/2 schedules on/)
    expect(within(own).getByRole('link', { name: 'Triggers' }).getAttribute('href')).toBe('/w/connect/agents/hal/triggers')
  })

  it('asks nothing of the vault for someone who is not an admin', async () => {
    setup({ admin: false })
    await screen.findByTestId('routed-runners')
    expect(api.getZkState).not.toHaveBeenCalled()
    expect(api.getAgentDeviceKeys).not.toHaveBeenCalled()
    expect(screen.queryByTestId('vault-cloud-1')).toBeNull()
  })

  it('says an agent with no runner still runs in Claude Code', async () => {
    setup({ admin: false })
    api.getAgentDefaultOrder.mockResolvedValue(partial({ own: false, runners: [] }))
    api.getAgentRunnerRules.mockResolvedValue([])
    cleanup()
    renderApp(<AgentHowItRuns slug="hal" name="Hal" isAdmin={false} />, { me })
    expect((await screen.findByTestId('no-runner')).textContent).toMatch(/only when someone uses it in Claude Code/)
  })
})

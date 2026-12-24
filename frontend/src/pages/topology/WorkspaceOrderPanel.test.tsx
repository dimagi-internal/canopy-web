// @vitest-environment jsdom
//
// A new workspace starts with no runners. The order refuses a box that is not
// enrolled there, and enrolling would otherwise live only on each runner's own
// page — "have my boxes run this workspace" would be four detours and a 422.
// Adding your own box to the order enrolls it on the way.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react'

import type { RunnerOut } from '@/api/harness'
import { makeWorkspace } from '@/testing/factories'
import type { FleetMap } from './topologyMap'
import type * as HarnessApi from '@/api/harness'
import type * as WorkspacesApi from '@/api/workspaces'
import { partial } from '@/testing/partial'

const enrollRunnerWorkspace = vi.fn<typeof HarnessApi.enrollRunnerWorkspace>()
const getRunnerOrder = vi.fn<typeof WorkspacesApi.getRunnerOrder>()
const setRunnerOrder = vi.fn<typeof WorkspacesApi.setRunnerOrder>()

vi.mock(import('@/api/harness'), () => ({ enrollRunnerWorkspace }))
vi.mock(import('@/api/workspaces'), () => ({ getRunnerOrder, setRunnerOrder }))
vi.mock('@/components/agents/RepoSetupDialog', () => ({ RepoSetupDialog: () => null }))

const { WorkspaceOrderPanel } = await import('./WorkspaceOrderPanel')
const { renderApp } = await import('@/testing/render')

const map: FleetMap = {
  root: null, agents: new Map(), runners: new Map(), outside: [], edges: new Map(),
  profiles: new Map(), orderFrom: new Map(),
}

function fleetOf(...rs: Partial<RunnerOut>[]): Map<string, RunnerOut> {
  return new Map(rs.map((r) => [r.id!, { status: 'online', kind: 'emdash', can_manage: true, ...r } as RunnerOut]))
}

function renderPanel(fleet: Map<string, RunnerOut>) {
  renderApp(<WorkspaceOrderPanel workspace="family" map={map} fleet={fleet} onSaved={() => {}} onSelectAgent={() => {}} />, {
    workspaces: [makeWorkspace({ slug: 'family', role: 'owner' })],
  })
}

async function add(id: string) {
  const select = await screen.findByTestId('workspace-order-add-select')
  fireEvent.change(select, { target: { value: id } })
  fireEvent.click(screen.getByTestId('workspace-order-add'))
}

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('adding a runner to a workspace order', () => {
  it('enrolls your own box in the workspace, then saves the order', async () => {
    getRunnerOrder.mockResolvedValue([])
    enrollRunnerWorkspace.mockResolvedValue(partial({}))
    setRunnerOrder.mockResolvedValue([])
    renderPanel(fleetOf({ id: 'r1', name: 'cloud-ec2-2' }))
    await add('r1')
    await waitFor(() => expect(setRunnerOrder).toHaveBeenCalledWith('family', [{ runnerId: 'r1', enabled: true }]))
    expect(enrollRunnerWorkspace).toHaveBeenCalledWith('r1', 'family')
    expect(enrollRunnerWorkspace.mock.invocationCallOrder[0]).toBeLessThan(setRunnerOrder.mock.invocationCallOrder[0])
  })

  it("leaves someone else's box to its owner", async () => {
    getRunnerOrder.mockResolvedValue([])
    setRunnerOrder.mockResolvedValue([])
    renderPanel(fleetOf({ id: 'r2', name: 'colleague-mbp', can_manage: false }))
    await add('r2')
    await waitFor(() => expect(setRunnerOrder).toHaveBeenCalled())
    expect(enrollRunnerWorkspace).not.toHaveBeenCalled()
  })

  it('says why when the box cannot serve the workspace, and saves nothing', async () => {
    getRunnerOrder.mockResolvedValue([])
    enrollRunnerWorkspace.mockRejectedValue(new Error("this runner's owner is not an editor (or above) in 'family'"))
    renderPanel(fleetOf({ id: 'r1', name: 'cloud-ec2-2' }))
    await add('r1')
    expect(await screen.findByText(/not an editor/)).toBeTruthy()
    expect(setRunnerOrder).not.toHaveBeenCalled()
  })
})

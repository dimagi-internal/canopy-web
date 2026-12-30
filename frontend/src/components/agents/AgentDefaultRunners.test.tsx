// @vitest-environment jsdom
//
// An agent with no runners of its own follows its workspace's default order.
// The row must say so — routing nobody can see on the agent is the
// failure that design had to avoid — and offer the two ways out of it.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react'
import { renderWithRouter } from '@/testing/render'

import type * as AgentsApi from '@/api/agents'
import type * as HarnessApi from '@/api/harness'
import type { RunnerProjectRequest } from '@/api/harness'
import { partial } from '@/testing/partial'

const getAgentDefaultOrder = vi.fn<typeof AgentsApi.getAgentDefaultOrder>()
const putAgentRunners = vi.fn<typeof AgentsApi.putAgentRunners>()
vi.mock(import('@/api/agents'), () => ({ getAgentDefaultOrder, putAgentRunners }))
const listRunnerProjects = vi.fn<typeof HarnessApi.listRunnerProjects>(() => Promise.resolve(partial({ projects: [], requests: [], can_add: false })))
const addRunnerProject = vi.fn<typeof HarnessApi.addRunnerProject>()
vi.mock(import('@/api/harness'), () => ({ listRunnerProjects, addRunnerProject, deleteRunnerProjectRequest: vi.fn<typeof HarnessApi.deleteRunnerProjectRequest>() }))
vi.mock('@/components/agents/RunnerAssignments', () => ({ RunnerAssignments: () => <div>own-runners</div> }))

const { AgentDefaultRunners } = await import('./AgentDefaultRunners')

const runner = (name: string, i: number) => ({
  runner_id: `id-${name}`, runner_name: name, kind: 'emdash', rank: i, online: true, ready: true, enabled: true, cannot_run: '', warning: '',
})

function renderIt() {
  return renderWithRouter(
    <AgentDefaultRunners agentSlug="jarvis" agentName="Jarvis" workspace="connect" fleet={[]} />,
  )
}

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('AgentDefaultRunners', () => {
  it('shows the order it follows, and the laptop it skips for want of the repo', async () => {
    getAgentDefaultOrder.mockResolvedValue({
      own: false, workspace: 'dimagi', runners: [runner('hal-mbp-cdp', 0), runner('cloud-ec2-1', 1)],
      missing_repo: ['jj-mbp-cdp'], missing_repo_ids: ['r-jj'], cannot_hold: [], directed: [], repo_url: 'https://github.com/dimagi-internal/jarvis',
    })
    renderIt()
    await screen.findByTestId('default-runners-follows')
    expect(screen.getByText(/dimagi.s default order/)).toBeTruthy()
    expect(screen.getByTestId('default-runners-missing-repo').textContent).toContain('jj-mbp-cdp')
    fireEvent.click(screen.getByTestId('default-runners-get-repo'))
    expect((await screen.findByTestId('repo-setup-command')).textContent).toBe(
      'git clone https://github.com/dimagi-internal/jarvis ~/emdash-projects/jarvis',
    )
  })

  it('asks the laptop to add the repo itself, and shows the ask', async () => {
    getAgentDefaultOrder.mockResolvedValue({
      own: false, workspace: 'dimagi', runners: [], missing_repo: ['jj-mbp-cdp'], missing_repo_ids: ['r-jj'],
      cannot_hold: [], directed: [], repo_url: 'https://github.com/dimagi-internal/jarvis',
    })
    const pending = partial<RunnerProjectRequest>({ id: 'q1', runner_id: 'r-jj', name: 'jarvis', repo_url: 'https://github.com/dimagi-internal/jarvis',
      agent: 'jarvis', status: 'pending', detail: '', requested_at: '2026-10-24T00:00:00Z' })
    listRunnerProjects
      .mockResolvedValueOnce(partial({ projects: ['hal'], requests: [], can_add: true }))
      .mockResolvedValue(partial({ projects: ['hal'], requests: [pending], can_add: true }))
    addRunnerProject.mockResolvedValue(pending)
    renderIt()
    fireEvent.click(await screen.findByTestId('default-runners-get-repo'))
    fireEvent.click(await screen.findByTestId('add-agent-repo-go-r-jj'))
    await waitFor(() => expect(addRunnerProject).toHaveBeenCalledWith('r-jj', { agent: 'jarvis' }))
    expect((await screen.findByTestId('runner-project-status-jarvis')).textContent).toBe('adding…')
  })

  it('names a directed-only box in the order as skipped', async () => {
    getAgentDefaultOrder.mockResolvedValue({
      own: false, workspace: 'dimagi', runners: [runner('cloud-ec2-2', 0)],
      missing_repo: [], missing_repo_ids: [], cannot_hold: [], directed: ['cloud-ec2-test'], repo_url: '',
    })
    renderIt()
    expect((await screen.findByTestId('default-runners-directed')).textContent).toContain('cloud-ec2-test')
  })

  it('"Give it its own" copies the followed order onto the agent', async () => {
    getAgentDefaultOrder.mockResolvedValue({
      own: false, workspace: 'dimagi', runners: [runner('hal-mbp-cdp', 0)], missing_repo: [], missing_repo_ids: [], cannot_hold: [], directed: [], repo_url: '',
    })
    putAgentRunners.mockResolvedValue([])
    renderIt()
    fireEvent.click(await screen.findByTestId('default-runners-own-copy'))
    await waitFor(() =>
      expect(putAgentRunners).toHaveBeenCalledWith('jarvis', [{ runnerId: 'id-hal-mbp-cdp', enabled: true }], 'connect'),
    )
  })

  it('an agent with its own runners can go back to following, after a confirm', async () => {
    getAgentDefaultOrder.mockResolvedValue({ own: true, workspace: 'dimagi', runners: [], missing_repo: [], missing_repo_ids: [], cannot_hold: [], directed: [], repo_url: '' })
    putAgentRunners.mockResolvedValue([])
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    renderIt()
    expect(await screen.findByText('own-runners')).toBeTruthy()
    fireEvent.click(screen.getByTestId('default-runners-follow'))
    await waitFor(() => expect(putAgentRunners).toHaveBeenCalledWith('jarvis', [], 'connect'))
  })
})

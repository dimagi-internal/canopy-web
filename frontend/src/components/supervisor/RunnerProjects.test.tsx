// @vitest-environment jsdom
//
// A runner's Repos section: what emdash projects the laptop holds, each ask to
// add one and how it went (the box's reason when it failed), and the form its
// owner or an administrator uses to ask.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import type * as HarnessApi from '@/api/harness'
import type { RunnerProjectRequest } from '@/api/harness'
import { partial } from '@/testing/partial'

const listRunnerProjects = vi.fn<typeof HarnessApi.listRunnerProjects>()
const addRunnerProject = vi.fn<typeof HarnessApi.addRunnerProject>()
const deleteRunnerProjectRequest = vi.fn<typeof HarnessApi.deleteRunnerProjectRequest>()
vi.mock(import('@/api/harness'), () => ({ listRunnerProjects, addRunnerProject, deleteRunnerProjectRequest }))

const { RunnerAgentCodeList, RunnerProjects } = await import('./RunnerProjects')

const failed = partial<RunnerProjectRequest>({
  id: 'q1', runner_id: 'r1', name: 'bailey', repo_url: 'https://github.com/marshellis/bailey', agent: 'bailey',
  status: 'failed', detail: 'git clone failed: Repository not found', requested_at: '2026-10-24T00:00:00Z',
})
const agents = [
  { slug: 'ada', name: 'Ada' },
  { slug: 'bailey', name: 'Bailey' },
] as never[]

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('RunnerProjects', () => {
  it('shows a failed ask with the box’s reason and retries it as the agent’s repo', async () => {
    listRunnerProjects.mockResolvedValue(partial({ projects: ['ada'], requests: [failed], can_add: true }))
    addRunnerProject.mockResolvedValue({ ...failed, status: 'pending', detail: '' })
    render(<RunnerProjects runnerId="r1" agents={agents} />)
    expect((await screen.findByTestId('runner-project-bailey')).textContent).toContain('Repository not found')
    expect(screen.getByTestId('runner-project-status-bailey').textContent).toBe('failed')
    fireEvent.click(screen.getByText('Retry'))
    await waitFor(() => expect(addRunnerProject).toHaveBeenCalledWith('r1', { agent: 'bailey' }))
  })

  it('offers only agents it lacks, and any repo by URL', async () => {
    listRunnerProjects.mockResolvedValue(partial({ projects: ['ada'], requests: [], can_add: true }))
    addRunnerProject.mockResolvedValue(failed)
    render(<RunnerProjects runnerId="r1" agents={agents} />)
    const select = (await screen.findByTestId('runner-projects-agent')) as HTMLSelectElement
    expect([...select.options].map((o) => o.value)).toEqual(['', 'bailey'])
    fireEvent.change(screen.getByTestId('runner-projects-url'), { target: { value: ' https://github.com/x/tool ' } })
    fireEvent.click(screen.getByTestId('runner-projects-add-url'))
    await waitFor(() =>
      expect(addRunnerProject).toHaveBeenCalledWith('r1', { repoUrl: 'https://github.com/x/tool', name: '' }))
  })

  it('shows no form to someone who may not ask', async () => {
    listRunnerProjects.mockResolvedValue(partial({ projects: ['ada'], requests: [], can_add: false }))
    render(<RunnerProjects runnerId="r1" agents={agents} />)
    await screen.findByTestId('runner-projects')
    expect(screen.queryByTestId('runner-projects-url')).toBeNull()
  })
})

// "Agents on this computer" on the runner's Settings (where the runner app's
// Settings… lands): each agent it serves, Ready or Not set up, and the two ways to
// set one up — a folder already there (suggested from where its owner works), or a
// fresh download — instead of a terminal command.
const muse = {
  slug: 'muse', name: 'Muse', repo_url: 'https://github.com/dimagi/muse', ready: false,
  suggested_folders: ['/Users/amie/Projects/Claude/muse'],
}
const ada = { slug: 'ada', name: 'Ada', repo_url: 'https://github.com/x/ada', ready: true, suggested_folders: [] }

describe('RunnerAgentCodeList', () => {
  it('says which agents are ready and sets one up from a suggested folder', async () => {
    listRunnerProjects.mockResolvedValue({ projects: ['ada'], requests: [], can_add: true, agents: [ada, muse] })
    addRunnerProject.mockResolvedValue(partial({}))
    render(<RunnerAgentCodeList runnerId="r1" />)
    expect((await screen.findByTestId('runner-agent-code-ready-ada')).textContent).toBe('Ready')
    expect(screen.getByTestId('runner-agent-code-missing-muse').textContent).toBe('Not set up')
    fireEvent.click(screen.getByTestId('runner-agent-code-choose-muse'))
    expect((screen.getByTestId('runner-agent-code-folder-muse') as HTMLInputElement).value)
      .toBe('/Users/amie/Projects/Claude/muse')
    fireEvent.click(screen.getByTestId('runner-agent-code-use-muse'))
    await waitFor(() => expect(addRunnerProject).toHaveBeenCalledWith(
      'r1', { agent: 'muse', path: '/Users/amie/Projects/Claude/muse' }))
  })

  it('downloads a fresh copy only when asked, and shows why the last try failed', async () => {
    const lastTry = { ...failed, name: 'muse', agent: 'muse', detail: '/x is a checkout of a/b, not dimagi/muse' }
    listRunnerProjects.mockResolvedValue({ projects: [], requests: [lastTry], can_add: true, agents: [muse] })
    addRunnerProject.mockResolvedValue(partial({}))
    render(<RunnerAgentCodeList runnerId="r1" />)
    expect((await screen.findByTestId('runner-agent-code-failed-muse')).textContent).toContain('not dimagi/muse')
    expect(addRunnerProject).not.toHaveBeenCalled()
    fireEvent.click(screen.getByTestId('runner-agent-code-download-muse'))
    await waitFor(() => expect(addRunnerProject).toHaveBeenCalledWith('r1', { agent: 'muse', path: undefined }))
  })

  it('tells someone who may not set it up so', async () => {
    listRunnerProjects.mockResolvedValue({ projects: [], requests: [], can_add: false, agents: [] })
    render(<RunnerAgentCodeList runnerId="r1" />)
    await screen.findByTestId('runner-agent-code-readonly')
  })
})

// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, renderHook, screen, waitFor } from '@testing-library/react'
import { withRouter } from '@/testing/render'
import { enabled } from '@/testing/interact'
import type * as LearningApi from '@/api/learning'
import type * as WorkApi from '@/api/work'
import { partial } from '@/testing/partial'

const getMySessionLearning = vi.fn<typeof LearningApi.getMySessionLearning>()
const removeMySession = vi.fn<typeof LearningApi.removeMySession>()
const restoreMySession = vi.fn<typeof LearningApi.restoreMySession>()
const declareMySessionProject = vi.fn<typeof LearningApi.declareMySessionProject>()
const undeclareMySessionProject = vi.fn<typeof LearningApi.undeclareMySessionProject>()
vi.mock(import('@/api/learning'), () => ({
  getMySessionLearning,
  removeMySession,
  restoreMySession,
  declareMySessionProject,
  undeclareMySessionProject,
}))
const listProjects = vi.fn<typeof WorkApi.listProjects>()
vi.mock(import('@/api/work'), () => ({ listProjects }))

const { SessionLearningPanel, useSessionLearning } = await import('./SessionLearning')

const state = (excluded: boolean, projects: { project: string; name: string; tier: string; how: string }[] = [], elsewhere = false) => ({
  session_id: 's1',
  excluded,
  elsewhere,
  projects,
})

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

function Harness({ initial }: { initial: ReturnType<typeof state> }) {
  return withRouter(<SessionLearningPanel sessionId="s1" workspace="acme" state={initial} onChange={onChange} />)
}
const onChange = vi.fn()

describe('useSessionLearning', () => {
  it('is null for someone not in the session (the route says 404) or not a person (403)', async () => {
    getMySessionLearning.mockRejectedValue(new Error('Session not found'))
    const { result } = renderHook(() => useSessionLearning('s1'))
    await waitFor(() => expect(getMySessionLearning).toHaveBeenCalledWith('s1'))
    expect(result.current[0]).toBeNull()
  })

  it('carries the state for a participant', async () => {
    getMySessionLearning.mockResolvedValue(state(false))
    const { result } = renderHook(() => useSessionLearning('s1'))
    await waitFor(() => expect(result.current[0]?.excluded).toBe(false))
  })
})

describe('SessionLearningPanel', () => {
  it('removes the session from learning, then lets it back in', async () => {
    listProjects.mockResolvedValue([])
    removeMySession.mockResolvedValue(state(true))
    const { rerender } = render(<Harness initial={state(false)} />)
    expect(screen.getByTestId('session-learning-status').textContent).toBe('Learning may use this session')
    fireEvent.click(screen.getByText('Remove from learning'))
    await waitFor(() => expect(removeMySession).toHaveBeenCalledWith('s1'))
    await waitFor(() => expect(onChange).toHaveBeenCalledWith(state(true)))
    rerender(<Harness initial={state(true)} />)
    expect(screen.getByTestId('session-learning-status').textContent).toBe('Removed from learning')
    restoreMySession.mockResolvedValue(state(false))
    fireEvent.click(await enabled(screen.getByText('Let learning use this again')))
    await waitFor(() => expect(restoreMySession).toHaveBeenCalledWith('s1'))
  })

  it('says when a session is not used because it was about another organisation', () => {
    listProjects.mockResolvedValue([])
    render(<Harness initial={state(false, [], true)} />)
    expect(screen.getByTestId('session-learning-status').textContent).toBe('Not used for learning')
    expect(screen.getByText(/worked on something of another organisation/)).toBeTruthy()
  })

  it('rejects a project canopy guessed, takes back a declared call, and ties it to another', async () => {
    listProjects.mockResolvedValue(partial([
      { handle: 'alpha', name: 'Alpha', workspace: 'acme' },
      { handle: 'beta', name: 'Beta', workspace: 'acme' },
    ]))
    const links = [
      { project: 'alpha', name: 'Alpha', tier: 'candidate', how: 'signals' },
    ]
    declareMySessionProject.mockResolvedValue(state(false, links))
    render(<Harness initial={state(false, links)} />)
    fireEvent.click(screen.getByText('Not this project'))
    await waitFor(() => expect(declareMySessionProject).toHaveBeenCalledWith('s1', 'alpha', 'rejected'))
    const pick = (await screen.findByLabelText('Tie this session to a project')) as HTMLSelectElement
    expect([...pick.options].map((o) => o.value)).toEqual(['', 'beta'])     // alpha is already linked
    fireEvent.change(pick, { target: { value: 'beta' } })
    fireEvent.click(screen.getByText('Add'))
    await waitFor(() => expect(declareMySessionProject).toHaveBeenCalledWith('s1', 'beta', 'core'))
  })

  it('offers to take back only a declared call', async () => {
    listProjects.mockResolvedValue([])
    undeclareMySessionProject.mockResolvedValue(state(false))
    render(<Harness initial={state(false, [{ project: 'alpha', name: 'Alpha', tier: 'rejected', how: 'declared' }])} />)
    expect(screen.queryByText('Not this project')).toBeNull()
    fireEvent.click(screen.getByText('Take back my call'))
    await waitFor(() => expect(undeclareMySessionProject).toHaveBeenCalledWith('s1', 'alpha'))
  })
})

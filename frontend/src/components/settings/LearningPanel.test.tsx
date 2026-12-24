// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react'
import type { ReactElement } from 'react'
import { makeMe } from '@/testing/factories'
import type * as LearningApi from '@/api/learning'
import type * as WorkspacesApi from '@/api/workspaces'
import { makeWorkspace } from '@/testing/factories'
import { partial } from '@/testing/partial'

const render = (ui: ReactElement) => renderApp(ui, { me: makeMe({ user_id: 1 }) })

const getMyLearning = vi.fn<typeof LearningApi.getMyLearning>()
const setMyLearning = vi.fn<typeof LearningApi.setMyLearning>()
const endMyLearning = vi.fn<typeof LearningApi.endMyLearning>()
const listMyRemovedSessions = vi.fn<typeof LearningApi.listMyRemovedSessions>()
const getMyDisclosure = vi.fn<typeof LearningApi.getMyDisclosure>()
const listReporting = vi.fn<typeof LearningApi.listReporting>()
const restoreMySession = vi.fn<typeof LearningApi.restoreMySession>()
vi.mock(import('@/api/learning'), () => ({
  restoreMySession,
  getMyLearning,
  setMyLearning,
  endMyLearning,
  listMyRemovedSessions,
  getMyDisclosure,
  listReporting,
}))
vi.mock('./LearningModeCard', () => ({ LearningModeCard: () => null }))
vi.mock('./DirectSessionsCard', () => ({ DirectSessionsCard: () => null }))
vi.mock(import('@/api/workspaces'), () => ({ listWorkspaces: vi.fn<typeof WorkspacesApi.listWorkspaces>().mockResolvedValue([makeWorkspace({ slug: 'dimagi' })]) }))

const { LearningPanel } = await import('./LearningPanel')
const { renderApp } = await import('@/testing/render')

const klass = (name: string, on: boolean) => ({
  name,
  on,
  learns_about: 'you',
  summary: `${name} summary`,
  seen_by: 'someone',
})
const base = (on: string[]) => ({
  on: on.length > 0,
  since: null,
  classes: ['individual', 'memory', 'project', 'system'].map((n) => klass(n, on.includes(n))),
  workspaces: [],
  include_new: true,
  standing_rules: [],
  directives: [],
})

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('LearningPanel', () => {
  it('shows the four classes, changes one, and ends it all when the last is cleared', async () => {
    getMyLearning.mockResolvedValue(base(['individual']))
    listMyRemovedSessions.mockResolvedValue(partial([{ session_id: 's1', title: 'A removed chat' }]))
    getMyDisclosure.mockResolvedValue([{ day: '2026-11-20', learner: 'project-readers', reads: 3, sources: 2 }])
    listReporting.mockResolvedValue([])
    setMyLearning.mockResolvedValue(base(['individual', 'project']))
    endMyLearning.mockResolvedValue(base([]))
    render(<LearningPanel />)
    const project = (await screen.findByRole('switch', { name: 'Allow project learning' })) as HTMLInputElement
    expect(project.getAttribute('aria-checked')).toBe('false')
    expect(await screen.findByText('A removed chat')).toBeTruthy()
    expect(await screen.findByText('project-readers')).toBeTruthy()
    fireEvent.click(project)
    await waitFor(() =>
      // only the classes: the scope stays as the server has it
      expect(setMyLearning).toHaveBeenCalledWith({ classes: ['individual', 'project'] }),
    )
    await waitFor(() =>
      expect(screen.getByRole('switch', { name: 'Allow project learning' }).getAttribute('aria-checked')).toBe('true'),
    )
    setMyLearning.mockResolvedValue(base(['individual']))
    fireEvent.click(screen.getByRole('switch', { name: 'Allow project learning' }))
    await waitFor(() =>
      expect(screen.getByRole('switch', { name: 'Allow project learning' }).getAttribute('aria-checked')).toBe('false'),
    )
    fireEvent.click(screen.getByRole('switch', { name: 'Allow individual learning' }))
    await waitFor(() => expect(endMyLearning).toHaveBeenCalled())
  })

  it('tells a person who is managed that their manager sees individual outputs, with a one-click removal', async () => {
    getMyLearning.mockResolvedValue(base(['individual']))
    listMyRemovedSessions.mockResolvedValue([])
    getMyDisclosure.mockResolvedValue([])
    listReporting.mockResolvedValue([
      { person_id: 1, person: 'Me', manager_id: 2, manager: 'Boss', since: '2026-11-01T00:00:00Z' },
    ])
    endMyLearning.mockResolvedValue(base([]))
    render(<LearningPanel />)
    expect(await screen.findByText(/a manager sees the outputs of coaching/)).toBeTruthy()
    fireEvent.click(screen.getByText('Remove individual'))
    await waitFor(() => expect(endMyLearning).toHaveBeenCalled())
  })

  it('does not tell an owner who manages others that they are managed', async () => {
    getMyLearning.mockResolvedValue(base(['individual']))
    listMyRemovedSessions.mockResolvedValue([])
    getMyDisclosure.mockResolvedValue([])
    listReporting.mockResolvedValue([
      { person_id: 7, person: 'Someone', manager_id: 8, manager: 'Their boss', since: '2026-11-01T00:00:00Z' },
      { person_id: 9, person: 'Report', manager_id: 1, manager: 'Me', since: '2026-11-01T00:00:00Z' },
    ])
    render(<LearningPanel />)
    expect(await screen.findByText('Nobody is set as your manager in your workspaces.')).toBeTruthy()
    expect(screen.queryByText(/a manager sees the outputs of coaching/)).toBeNull()
    expect(screen.queryByText(/Their boss/)).toBeNull()
  })

  it('lists the sessions you took out, each linked, and lets one back in', async () => {
    getMyLearning.mockResolvedValue(base(['individual']))
    listMyRemovedSessions.mockResolvedValue([{ session_id: 's1', title: 'A removed chat', workspace: 'dimagi' }])
    getMyDisclosure.mockResolvedValue([])
    listReporting.mockResolvedValue([])
    restoreMySession.mockResolvedValue({ session_id: 's1', excluded: false, elsewhere: false, projects: [] })
    render(<LearningPanel />)
    const link = (await screen.findByText('A removed chat')).closest('a')
    expect(link?.getAttribute('href')).toBe('/w/dimagi/sessions/s1')
    fireEvent.click(screen.getByText('Let learning use this again'))
    await waitFor(() => expect(restoreMySession).toHaveBeenCalledWith('s1'))
    await waitFor(() => expect(screen.queryByText('A removed chat')).toBeNull())
  })
})

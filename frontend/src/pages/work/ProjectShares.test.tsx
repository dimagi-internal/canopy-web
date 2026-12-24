// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

const listProjectShares = vi.fn<typeof WorkApi.listProjectShares>()
const addProjectShare = vi.fn<typeof WorkApi.addProjectShare>()
const removeProjectShare = vi.fn<typeof WorkApi.removeProjectShare>()
const listWorkspaces = vi.fn<typeof WorkspacesApi.listWorkspaces>()
vi.mock(import('@/api/work'), async (orig) => ({
  ...(await orig()),
  listProjectShares: (...a) => listProjectShares(...a),
  addProjectShare: (...a) => addProjectShare(...a),
  removeProjectShare: (...a) => removeProjectShare(...a),
}))
vi.mock(import('@/api/workspaces'), async (orig) => ({
  ...(await orig()),
  listWorkspaces: (...a) => listWorkspaces(...a),
}))

import { enabled, queryShareChoice, shareChoice } from '@/testing/interact'
import type * as WorkApi from '@/api/work'
import type * as WorkspacesApi from '@/api/workspaces'
import type { WorkspaceOut } from '@/api/workspaces'
import { partial } from '@/testing/partial'
import type { ProjectShare } from '@/api/work'
import { makeWorkspace } from '@/testing/factories'

const { ProjectShares } = await import('./ProjectShares')

afterEach(() => {
  cleanup()
  for (const m of [listProjectShares, addProjectShare, removeProjectShare, listWorkspaces]) m.mockReset()
})

const ws = (slug: string, parent: string | null, root: string, kind: 'workspace' | 'team' = 'workspace') => makeWorkspace({
  slug,
  display_name: slug.toUpperCase(),
  parent,
  root,
  kind,
})
const TREE = partial<WorkspaceOut[]>([
  ws('dimagi', null, 'dimagi'),
  ws('connect', 'dimagi', 'dimagi'),
  ws('labs', 'dimagi', 'dimagi'),
  ws('dimagi-board-1a2b', 'dimagi', 'dimagi', 'team'),
  ws('outsider', null, 'outsider'),
])
const share = partial<ProjectShare>({
  id: 1,
  workspace: 'connect',
  kind: 'workspace',
  name: 'Connect',
  added_by: 'jj@dimagi.com',
  created_at: '2026-10-30T00:00:00Z',
  member_agents: ['hal'],
})
const elsewhere = partial<ProjectShare>({
  id: 2,
  workspace: 'elsewhere',
  kind: 'team',
  name: 'a team elsewhere',
  added_by: null,
  created_at: '2026-10-30T00:00:00Z',
  member_agents: [],
})

describe('ProjectShares', () => {
  it('lists who it is shared with and the agents that joined through each', async () => {
    listProjectShares.mockResolvedValue([share, elsewhere])
    render(<ProjectShares detail={{ may_edit: false } as never} workspace="dimagi" handle="canopy-support" onChanged={() => {}} />)
    const list = await screen.findByTestId('project-shares')
    expect(list.textContent).toContain('Connect')
    expect(list.textContent).toContain('Agents on it: hal')
    expect(screen.getByTestId('project-shares-team-2').textContent).toContain('a team elsewhere')
    expect(screen.getByTestId('project-shares-team-2').textContent).toContain('its agents do not join it')
    expect(screen.queryByTestId('add-share')).toBeNull()
    expect(screen.queryByRole('button', { name: /Remove/ })).toBeNull()
  })

  it('shows a teammate nothing when it is not shared', async () => {
    listProjectShares.mockResolvedValue([])
    const { container } = render(
      <ProjectShares detail={{ may_edit: false } as never} workspace="dimagi" handle="x" onChanged={() => {}} />,
    )
    await waitFor(() => expect(listProjectShares).toHaveBeenCalled())
    expect(container.textContent).toBe('')
  })

  it('offers the workspaces of its own tree it does not reach already, and the teams', async () => {
    listProjectShares.mockResolvedValue([])
    listWorkspaces.mockResolvedValue(TREE)
    render(<ProjectShares detail={{ may_edit: true } as never} workspace="dimagi" handle="x" onChanged={() => {}} />)
    expect(await shareChoice('Add workspace CONNECT')).toBeTruthy()
    expect(await shareChoice('Add workspace LABS')).toBeTruthy()
    expect(await shareChoice('Add team DIMAGI-BOARD-1A2B')).toBeTruthy()
    expect(screen.getByText('Teams')).toBeTruthy()
    expect(queryShareChoice('Add workspace DIMAGI')).toBeNull()
    expect(queryShareChoice('Add workspace OUTSIDER')).toBeNull()
  })

  it("says a team's project is not shared out", async () => {
    listProjectShares.mockResolvedValue([])
    listWorkspaces.mockResolvedValue(TREE)
    render(
      <ProjectShares detail={{ may_edit: true } as never} workspace="dimagi-board-1a2b" handle="x" onChanged={() => {}} />,
    )
    expect((await screen.findByText(/stays in the team/)).dataset.testid).toBe('add-share-empty')
  })

  it('shares with the one picked, and says who a revoke removed', async () => {
    const changed = vi.fn()
    listProjectShares.mockResolvedValue([share])
    listWorkspaces.mockResolvedValue(TREE)
    addProjectShare.mockResolvedValue({ ...share, id: 3, workspace: 'dimagi-board-1a2b', kind: 'team', member_agents: [] })
    removeProjectShare.mockResolvedValue({ workspace: 'connect', removed_agents: ['hal'] })
    render(<ProjectShares detail={{ may_edit: true } as never} workspace="dimagi" handle="x" onChanged={changed} />)
    fireEvent.click(await shareChoice('Add team DIMAGI-BOARD-1A2B'))
    await waitFor(() => expect(addProjectShare).toHaveBeenCalledWith('dimagi', 'x', 'dimagi-board-1a2b'))

    fireEvent.click(await enabled(await screen.findByRole('button', { name: 'Remove Connect' })))
    await waitFor(() => expect(removeProjectShare).toHaveBeenCalledWith('dimagi', 'x', 'connect', 1))
    expect((await screen.findByText(/Removed from the project: hal/)).textContent).toContain('hal')
    expect(changed).toHaveBeenCalled()
  })

  it('stops a share with a team the person is not in by its id', async () => {
    listProjectShares.mockResolvedValue([elsewhere])
    listWorkspaces.mockResolvedValue(TREE)
    removeProjectShare.mockResolvedValue({ workspace: 'elsewhere', removed_agents: [] })
    render(<ProjectShares detail={{ may_edit: true } as never} workspace="dimagi" handle="x" onChanged={() => {}} />)
    fireEvent.click(await screen.findByRole('button', { name: 'Remove a team elsewhere' }))
    await waitFor(() => expect(removeProjectShare).toHaveBeenCalledWith('dimagi', 'x', 'elsewhere', 2))
  })
})

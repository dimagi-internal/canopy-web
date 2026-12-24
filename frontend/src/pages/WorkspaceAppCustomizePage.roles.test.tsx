// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi, beforeEach } from 'vitest'
import { cleanup, render, screen, waitFor, fireEvent } from '@testing-library/react'

const api = vi.hoisted(() => ({
  listGrants: vi.fn<typeof WorkspaceAppsApi.listGrants>(),
  addGrant: vi.fn<typeof WorkspaceAppsApi.addGrant>(),
  addTeamGrant: vi.fn<typeof WorkspaceAppsApi.addTeamGrant>(),
  removeGrant: vi.fn<typeof WorkspaceAppsApi.removeGrant>(),
}))
const ws = vi.hoisted(() => ({ listMembers: vi.fn<typeof WorkspacesApi.listMembers>(), listWorkspaces: vi.fn<typeof WorkspacesApi.listWorkspaces>() }))
vi.mock(import('@/api/workspaceApps'), async (orig) => ({ ...(await orig()), ...api }))
vi.mock(import('@/api/workspaces'), async (orig) => ({ ...(await orig()), ...ws }))

import { enabled, queryShareChoice, shareChoice } from '@/testing/interact'
import { Maintainers } from './WorkspaceAppCustomizePage'
import type * as WorkspaceAppsApi from '@/api/workspaceApps'
import type * as WorkspacesApi from '@/api/workspaces'
import { makeWorkspace } from '@/testing/factories'
import { partial } from '@/testing/partial'

const app = { key: 'lib', name: 'Library', manifest: { roles: { editor: {}, viewer: {} } } } as never
const TREE = [
  makeWorkspace({ slug: 'connect', root: 'dimagi', kind: 'workspace', display_name: 'Connect' }),
  makeWorkspace({ slug: 'connect-board-1a2b', root: 'dimagi', kind: 'team', display_name: 'Board' }),
  makeWorkspace({ slug: 'else-crew-3c4d', root: 'else', kind: 'team', display_name: 'Crew' }),
]

afterEach(cleanup)

describe('Who has which role in this app', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    api.listGrants.mockResolvedValue(partial([{ id: 6, kind: 'person', email: 'ace@dimagi-ai.com', role: 'editor', granted_at: '' }]))
    api.addGrant.mockResolvedValue(partial({}))
    api.addTeamGrant.mockResolvedValue(partial({}))
    api.removeGrant.mockResolvedValue(undefined)
    ws.listMembers.mockResolvedValue(partial([{ user_id: 1, email: 'ace@dimagi-ai.com' }, { user_id: 2, email: 'bo@dimagi.com' }]))
    ws.listWorkspaces.mockResolvedValue(TREE)
  })

  it('changes a role in place: gives the new role, then takes the old one back', async () => {
    render(<Maintainers workspace="connect" app={app} />)
    const select = await screen.findByLabelText('Role for ace@dimagi-ai.com')
    fireEvent.change(select, { target: { value: 'viewer' } })
    await waitFor(() => expect(api.removeGrant).toHaveBeenCalledWith('connect', 'lib', 6))
    expect(api.addGrant).toHaveBeenCalledWith('connect', 'lib', 'ace@dimagi-ai.com', 'viewer')
    expect(api.addGrant.mock.invocationCallOrder[0]).toBeLessThan(api.removeGrant.mock.invocationCallOrder[0])
  })

  it('keeps the old role and says why when the new one is refused', async () => {
    api.addGrant.mockRejectedValue(new Error('app roles go only to members of the workspace'))
    render(<Maintainers workspace="connect" app={app} />)
    fireEvent.change(await screen.findByLabelText('Role for ace@dimagi-ai.com'), { target: { value: 'viewer' } })
    expect(await screen.findByText('app roles go only to members of the workspace')).toBeTruthy()
    expect(api.removeGrant).not.toHaveBeenCalled()
  })

  it('offers the members without the role and the teams of this organisation the admin is in', async () => {
    render(<Maintainers workspace="connect" app={app} />)
    expect(await shareChoice('Add team Board')).toBeTruthy()
    expect(await shareChoice('Add person bo@dimagi.com')).toBeTruthy()
    expect(queryShareChoice('Add person ace@dimagi-ai.com')).toBeNull() // has editor already
    expect(queryShareChoice('Add team Crew')).toBeNull() // another organisation
  })

  it('gives the chosen role to a team', async () => {
    render(<Maintainers workspace="connect" app={app} />)
    fireEvent.change(await screen.findByLabelText('Role to give'), { target: { value: 'viewer' } })
    fireEvent.click(await shareChoice('Add team Board'))
    await waitFor(() => expect(api.addTeamGrant).toHaveBeenCalledWith('connect', 'lib', 'connect-board-1a2b', 'viewer'))
    await waitFor(() => expect(api.listGrants).toHaveBeenCalledTimes(2))
  })

  it('lists a team the admin is not in as a team elsewhere, which they may take back', async () => {
    api.listGrants.mockResolvedValue([
      { id: 9, kind: 'team', email: '', team: 'elsewhere', name: 'a team elsewhere', role: 'viewer', granted_at: '' },
    ])
    render(<Maintainers workspace="connect" app={app} />)
    const row = await screen.findByTestId('app-grants-team-9')
    expect(row.textContent).toContain('a team elsewhere')
    expect(screen.queryByLabelText('Role for a team elsewhere')).toBeNull()
    fireEvent.click(await enabled(screen.getByRole('button', { name: 'Remove a team elsewhere' })))
    await waitFor(() => expect(api.removeGrant).toHaveBeenCalledWith('connect', 'lib', 9))
  })
})

// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi, beforeEach } from 'vitest'
import { cleanup, render, screen, waitFor, fireEvent } from '@testing-library/react'

const api = vi.hoisted(() => ({
  listGrants: vi.fn(),
  addGrant: vi.fn(),
  addTeamGrant: vi.fn(),
  removeGrant: vi.fn(),
}))
const ws = vi.hoisted(() => ({ listMembers: vi.fn(), listWorkspaces: vi.fn() }))
vi.mock('@/api/workspaceApps', async (orig) => ({ ...(await orig<object>()), ...api }))
vi.mock('@/api/workspaces', async (orig) => ({ ...(await orig<object>()), ...ws }))

import { enabled } from '@/testing/interact'
import { Maintainers } from './WorkspaceAppCustomizePage'

const app = { key: 'lib', name: 'Library', manifest: { roles: { editor: {}, viewer: {} } } } as never
const TREE = [
  { slug: 'connect', root: 'dimagi', kind: 'workspace', display_name: 'Connect' },
  { slug: 'connect-board-1a2b', root: 'dimagi', kind: 'team', display_name: 'Board' },
  { slug: 'else-crew-3c4d', root: 'else', kind: 'team', display_name: 'Crew' },
]

afterEach(cleanup)

describe('Who has which role in this app', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    api.listGrants.mockResolvedValue([{ id: 6, kind: 'person', email: 'ace@dimagi-ai.com', role: 'editor', granted_at: '' }])
    api.addGrant.mockResolvedValue({})
    api.addTeamGrant.mockResolvedValue({})
    api.removeGrant.mockResolvedValue(undefined)
    ws.listMembers.mockResolvedValue([{ user_id: 1, email: 'ace@dimagi-ai.com' }, { user_id: 2, email: 'bo@dimagi.com' }])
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
    expect(await screen.findByRole('button', { name: 'Add team Board' })).toBeTruthy()
    expect(screen.getByRole('button', { name: 'Add person bo@dimagi.com' })).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Add person ace@dimagi-ai.com' })).toBeNull() // has editor already
    expect(screen.queryByRole('button', { name: 'Add team Crew' })).toBeNull() // another organisation
  })

  it('gives the chosen role to a team', async () => {
    render(<Maintainers workspace="connect" app={app} />)
    fireEvent.change(await screen.findByLabelText('Role to give'), { target: { value: 'viewer' } })
    fireEvent.click(await enabled(await screen.findByRole('button', { name: 'Add team Board' })))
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

// @vitest-environment jsdom
import { describe, expect, it, vi, beforeEach } from 'vitest'
import { render, screen, waitFor, fireEvent } from '@testing-library/react'

const api = vi.hoisted(() => ({
  listGrants: vi.fn(),
  addGrant: vi.fn(),
  removeGrant: vi.fn(),
}))
vi.mock('@/api/workspaceApps', async (orig) => ({ ...(await orig<object>()), ...api }))
vi.mock('@/api/workspaces', async (orig) => ({ ...(await orig<object>()), listMembers: vi.fn().mockResolvedValue([]) }))

import { Maintainers } from './WorkspaceAppCustomizePage'

const app = { key: 'lib', name: 'Library', manifest: { roles: { editor: {}, viewer: {} } } } as never

describe('Who has which role in this app', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    api.listGrants.mockResolvedValue([{ id: 6, email: 'ace@dimagi-ai.com', role: 'editor', granted_at: '' }])
    api.addGrant.mockResolvedValue({})
    api.removeGrant.mockResolvedValue(undefined)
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
})

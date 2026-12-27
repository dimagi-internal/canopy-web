// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi, beforeEach } from 'vitest'
import { cleanup, render, screen, waitFor, fireEvent, within } from '@testing-library/react'

const api = vi.hoisted(() => ({
  listMembers: vi.fn<typeof WorkspacesApi.listMembers>(),
  listInvites: vi.fn<typeof WorkspacesApi.listInvites>(),
  createInvite: vi.fn<typeof WorkspacesApi.createInvite>(),
  setAppMemberApp: vi.fn<typeof WorkspacesApi.setAppMemberApp>(),
  removeAppMemberApp: vi.fn<typeof WorkspacesApi.removeAppMemberApp>(),
  revokeInvite: vi.fn<typeof WorkspacesApi.revokeInvite>(),
}))
vi.mock(import('@/api/workspaces'), async (orig) => ({ ...(await orig()), ...api }))

import { AppMembers } from './WorkspaceAppMembers'
import type * as WorkspacesApi from '@/api/workspaces'
import { partial } from '@/testing/partial'

const app = { key: 'home', name: 'Home', app_member_roles: ['family', 'household'] } as never
const future = new Date(Date.now() + 5 * 86_400_000).toISOString()

describe('App members of one app', () => {
  afterEach(cleanup)
  beforeEach(() => {
    vi.clearAllMocks()
    api.listMembers.mockResolvedValue(partial([
      { user_id: 9, email: 'sav@example.com', display_name: 'Savannah', role: 'app_member',
        scope: { apps: { home: 'household' } }, label: 'App member: Home (household)', joined_at: '' },
      { user_id: 3, email: 'other@example.com', display_name: '', role: 'app_member',
        scope: { apps: { garden: 'helper' } }, label: 'App member: Garden (helper)', joined_at: '' },
      { user_id: 1, email: 'gina@example.com', display_name: 'Gina', role: 'editor', scope: {}, label: '', joined_at: '' },
    ]))
    api.listInvites.mockResolvedValue([
      { id: 4, email: 'new@example.com', role: 'app_member', scope: { apps: { home: 'household' } }, token: 't',
        expires_at: future, accepted_at: null, revoked_at: null },
      { id: 5, email: 'viewer@example.com', role: 'viewer', scope: {}, token: 't2',
        expires_at: future, accepted_at: null, revoked_at: null },
    ])
    api.createInvite.mockResolvedValue({ id: 7, email: 'amy@example.com', role: 'app_member', token: 'tok',
      scope: { apps: { home: 'family' } }, expires_at: future, email_status: 'sent' })
    api.setAppMemberApp.mockResolvedValue(partial({}))
    api.removeAppMemberApp.mockResolvedValue(null)
  })

  it('lists only this app\'s app members and invites, not members or other apps', async () => {
    render(<AppMembers workspace="marshellis" app={app} />)
    expect(await screen.findByText('Savannah')).toBeTruthy()
    expect(screen.getByText('new@example.com')).toBeTruthy()
    expect(screen.queryByText('other@example.com')).toBeNull()
    expect(screen.queryByText('Gina')).toBeNull()
    expect(screen.queryByText('viewer@example.com')).toBeNull()
  })

  it('invites someone to this app at the app role chosen', async () => {
    render(<AppMembers workspace="marshellis" app={app} />)
    await screen.findByText('Savannah')
    fireEvent.change(screen.getByLabelText('Email'), { target: { value: 'amy@example.com' } })
    const roles = within(screen.getByRole('group', { name: 'App roles' }))
    expect((roles.getByLabelText('family') as HTMLInputElement).disabled).toBe(true) // at least one stays
    fireEvent.click(roles.getByLabelText('household'))
    fireEvent.click(screen.getByRole('button', { name: 'Invite to Home' }))
    await waitFor(() => expect(api.createInvite).toHaveBeenCalledWith('marshellis', 'amy@example.com', 'app_member',
      { home: ['family', 'household'] }))
    expect(await screen.findByText(/Emailed the invite to amy@example.com/)).toBeTruthy()
  })

  it('gives a second app role, takes one away, and takes someone out of the app, warning when it is their only one', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(true)
    render(<AppMembers workspace="marshellis" app={app} />)
    const held = async () => within(await screen.findByRole('group', { name: 'App roles for sav@example.com' }))
    api.listMembers.mockResolvedValue(partial([{ user_id: 9, email: 'sav@example.com', display_name: 'Savannah', role: 'app_member',
      scope: { apps: { home: ['family', 'household'] } }, label: '', joined_at: '' }]))
    fireEvent.click((await held()).getByLabelText('family'))
    await waitFor(() => expect(api.setAppMemberApp).toHaveBeenCalledWith('marshellis', 9, 'home', ['family', 'household']))
    await waitFor(async () => expect(((await held()).getByLabelText('household') as HTMLInputElement).disabled).toBe(false))
    fireEvent.click((await held()).getByLabelText('household'))
    await waitFor(() => expect(api.setAppMemberApp).toHaveBeenLastCalledWith('marshellis', 9, 'home', ['family']))
    fireEvent.click(screen.getByRole('button', { name: 'Remove from Home' }))
    expect(confirm.mock.calls[0][0]).toMatch(/only app, so they leave the workspace/)
    await waitFor(() => expect(api.removeAppMemberApp).toHaveBeenCalledWith('marshellis', 9, 'home'))
  })
})

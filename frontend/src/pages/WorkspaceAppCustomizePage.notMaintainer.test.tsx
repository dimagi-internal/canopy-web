// @vitest-environment jsdom
import { describe, expect, it, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'

vi.mock('@/api/workspaces', async (orig) => ({
  ...(await orig<object>()),
  listMembers: vi.fn().mockResolvedValue([
    { user_id: 1, email: 'owner@example.org', display_name: 'Olive Owner', role: 'owner' },
    { user_id: 2, email: 'ed@example.org', display_name: 'Ed Editor', role: 'editor' },
  ]),
}))

import { NotAMaintainer } from './WorkspaceAppCustomizePage'

const app = { key: 'lib', name: 'Library', manifest: {} } as never

describe('Customize, for a member who is not a maintainer', () => {
  it('names the page, the admins who can give the role, and the way back', async () => {
    render(
      <MemoryRouter initialEntries={['/w/connect/apps/lib/customize']}>
        <Routes><Route path="/w/:workspace/apps/:appKey/customize" element={<NotAMaintainer workspace="connect" app={app} />} /></Routes>
      </MemoryRouter>,
    )
    expect(screen.getByRole('heading', { level: 1 }).textContent).toBe('Customize Library')
    expect(await screen.findByText('Olive Owner')).toBeTruthy()
    expect(screen.queryByText('Ed Editor')).toBeNull()
    expect(screen.getByRole('link', { name: 'Open Library' })).toBeTruthy()
  })
})

// @vitest-environment jsdom
import { describe, expect, it, vi } from 'vitest'
import { screen } from '@testing-library/react'
import { renderWithRouter } from '@/testing/render'

vi.mock(import('@/api/workspaces'), async (orig) => ({
  ...(await orig()),
  listMembers: vi.fn<typeof WorkspacesApi.listMembers>(async () => partial([
    { user_id: 1, email: 'owner@example.org', display_name: 'Olive Owner', role: 'owner' },
    { user_id: 2, email: 'ed@example.org', display_name: 'Ed Editor', role: 'editor' },
  ])),
}))

import type * as WorkspacesApi from '@/api/workspaces'
import { partial } from '@/testing/partial'
import { NotAMaintainer } from './WorkspaceAppCustomizePage'

const app = { key: 'lib', name: 'Library', manifest: {} } as never

describe('Customize, for a member who is not a maintainer', () => {
  it('names the page, the admins who can give the role, and the way back', async () => {
    renderWithRouter(
      <NotAMaintainer workspace="connect" app={app} />,
      { at: '/w/connect/apps/lib/customize', path: '/w/:workspace/apps/:appKey/customize' },
    )
    expect(screen.getByRole('heading', { level: 1 }).textContent).toBe('Customize Library')
    expect(await screen.findByText('Olive Owner')).toBeTruthy()
    expect(screen.queryByText('Ed Editor')).toBeNull()
    expect(screen.getByRole('link', { name: 'Open Library' })).toBeTruthy()
  })
})

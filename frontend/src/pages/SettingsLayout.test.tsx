// @vitest-environment jsdom
// Profile says who you are, once: above your workspaces, not in the rail header too
// (canopy-web#2991 §6).
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen, within } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'

vi.mock('@/auth/AuthProvider', () => ({
  useAuth: () => ({
    status: 'authenticated',
    user: { name: 'Ada Lovelace', email: 'ada@example.org', avatar_url: 'https://img.example/ada.png', user_id: 7 },
  }),
}))
vi.mock('@/auth/memoryRollout', () => ({ useMemoryVisible: () => false }))
vi.mock('@/workspace/WorkspaceProvider', () => ({
  useWorkspace: () => ({ workspaces: [{ slug: 'dimagi', display_name: 'Dimagi', role: 'editor' }] }),
}))

const { SettingsLayout, ProfileSection } = await import('./SettingsLayout')

afterEach(cleanup)

describe('Settings › Profile', () => {
  it('shows your name, picture and address above your workspaces, and only there', () => {
    const { container } = render(
      <MemoryRouter initialEntries={['/settings/profile']}>
        <Routes>
          <Route element={<SettingsLayout />}>
            <Route path="/settings/profile" element={<ProfileSection />} />
          </Route>
        </Routes>
      </MemoryRouter>,
    )
    const who = screen.getByTestId('profile-identity')
    expect(within(who).getByText('Ada Lovelace')).toBeTruthy()
    expect(within(who).getByText('ada@example.org')).toBeTruthy()
    expect(who.querySelector('img')?.getAttribute('src')).toBe('https://img.example/ada.png')
    // Identity comes before the workspaces table...
    const heading = screen.getByRole('heading', { name: 'Your workspaces' })
    expect(who.compareDocumentPosition(heading) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    // ...and is said once on the page.
    expect(screen.getAllByText('Ada Lovelace')).toHaveLength(1)
    expect(container.textContent).toContain('Dimagi')
  })
})

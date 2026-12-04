// @vitest-environment jsdom
import { cleanup, render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { SHARED } from './__fixtures__/recipes'

const shared = vi.fn()
vi.mock('@/api/recipes', () => ({ getSharedRecipeRun: (t: string, ws: string) => shared(t, ws) }))
vi.mock('@/auth/AuthProvider', () => ({ useAuth: () => ({ status: 'anonymous', user: null }) }))

import { ThemeProvider } from '@/theme/ThemeProvider'
import RecipeSharePage from './RecipeSharePage'

function page() {
  return render(
    <ThemeProvider>
      <MemoryRouter initialEntries={['/w/connect/recipe-share/tok123']}>
        <Routes>
          <Route path="/w/:workspace/recipe-share/:token" element={<RecipeSharePage />} />
        </Routes>
      </MemoryRouter>
    </ThemeProvider>,
  )
}

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('RecipeSharePage', () => {
  it('reads the run by its token in its workspace and shows the three blocks', async () => {
    shared.mockResolvedValue(SHARED)
    page()
    expect((await screen.findByTestId('request-bubble')).textContent).toBe(SHARED.request_as_sent)
    expect(shared).toHaveBeenCalledWith('tok123', 'connect')
    expect(screen.getByText('Open data first')).toBeTruthy()
    expect(screen.getByText('79 rows')).toBeTruthy()
    expect(screen.getByRole('heading', { name: SHARED.title })).toBeTruthy()
    expect(screen.getByTestId('request-source').textContent).toBe('Slack DM to ACE, 3 Dec 2026')
    expect(screen.getByRole('link', { name: 'Combined list and scores' })).toBeTruthy()
    expect(screen.getByText('Recall vs reference', { selector: 'dt' })).toBeTruthy()
    expect(screen.getByText('47%', { selector: 'dd' })).toBeTruthy()
    expect(screen.getByText(/Harvest member lists first/)).toBeTruthy()
  })

  it('links no session, shows no prompt and offers no action', async () => {
    shared.mockResolvedValue(SHARED)
    page()
    await screen.findByTestId('request-bubble')
    expect(screen.queryByRole('link', { name: 'Open session' })).toBeNull()
    expect(screen.queryByText('Session')).toBeNull()
    expect(screen.queryByText(/Exact prompt/)).toBeNull()
    expect(screen.queryByText(/Prompt/)).toBeNull()
    for (const name of ['Run again', 'Share', 'Delete']) expect(screen.queryByRole('button', { name })).toBeNull()
    expect(document.querySelectorAll('a[href*="/sessions/"]')).toHaveLength(0)
  })

  it('says the run is not available for a wrong or revoked token', async () => {
    shared.mockRejectedValue(Object.assign(new Error('not found'), { status: 404 }))
    page()
    expect(await screen.findByText('This run isn’t available.')).toBeTruthy()
  })
})

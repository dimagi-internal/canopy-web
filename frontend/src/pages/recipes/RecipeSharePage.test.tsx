// @vitest-environment jsdom
import { cleanup, screen } from '@testing-library/react'
import { renderApp } from '@/testing/render'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { SHARED } from './__fixtures__/recipes'

const shared = vi.fn<typeof RecipesApi.getSharedRecipeRun>()
vi.mock(import('@/api/recipes'), () => ({ getSharedRecipeRun: (...a) => shared(...a) }))

import { ThemeProvider } from '@/theme/ThemeProvider'
import RecipeSharePage from './RecipeSharePage'
import type * as RecipesApi from '@/api/recipes'

function page() {
  return renderApp(
    <ThemeProvider><RecipeSharePage /></ThemeProvider>,
    { at: '/w/connect/recipe-share/tok123', path: '/w/:workspace/recipe-share/:token', me: null },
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

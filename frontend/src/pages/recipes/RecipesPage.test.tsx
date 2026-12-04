// @vitest-environment jsdom
import { cleanup, render, screen, within } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { RECIPE } from './__fixtures__/recipes'

const list = vi.fn()
vi.mock('@/api/recipes', () => ({ listRecipes: () => list() }))

import RecipesPage from './RecipesPage'

function page() {
  return render(
    <MemoryRouter initialEntries={['/w/connect/recipes']}>
      <Routes>
        <Route path="/w/:workspace/recipes" element={<RecipesPage />} />
      </Routes>
    </MemoryRouter>,
  )
}

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('RecipesPage', () => {
  it('lists each recipe with its scope, latest version, run count and newest run', async () => {
    const row = { ...RECIPE, versions: undefined }
    list.mockResolvedValue([
      { ...row, last_run: { ext_id: 'rfi-outreach-2026-12-03-001', title: '', version: 2, status: 'complete', headline: { recall: 0.47, grounded: { value: 0.92, scope: 'Benin+Liberia' } }, created_at: '2026-12-03T10:00:00Z' } },
      { ...row, slug: 'quiet', title: 'Quiet one', access_scope: 'workspace', project: null, run_count: 0, last_run: null, latest_version: 1 },
      { ...row, slug: 'elsewhere', title: 'In another workspace', workspace: 'other' },
    ])
    page()
    const link = await screen.findByRole('link', { name: 'RFI outreach list' })
    expect(link.getAttribute('href')).toBe('/w/connect/recipes/rfi-outreach')
    const row1 = link.closest('tr')!
    expect(within(row1).getByText('Project outreach')).toBeTruthy()
    expect(within(row1).getByText('v2')).toBeTruthy()
    expect(within(row1).getByText('2')).toBeTruthy()
    // The recipe's labels and formats, in its order; a metric the run lacks reads "—".
    expect(within(row1).getByRole('link', { name: 'Run 2 · v2' })).toBeTruthy()
    const metrics = row1.querySelectorAll('dt')
    expect([...metrics].map((d) => d.textContent)).toEqual(['Recall vs reference', 'Grounded', 'Rows'])
    expect(within(row1).getByText('47%')).toBeTruthy()
    expect(within(row1).getByText('Benin+Liberia')).toBeTruthy()
    expect(within(row1).getByText('Recall vs reference').getAttribute('title')).toBe('share of the reference rows the run found')
    expect(row1.querySelector('[data-metric="rows"] dd')?.textContent).toBe('—')
    const row2 = screen.getByRole('link', { name: 'Quiet one' }).closest('tr')!
    expect(within(row2).getByText('Workspace')).toBeTruthy()
    expect(within(row2).getByText('not run yet')).toBeTruthy()
    expect(screen.queryByText('In another workspace')).toBeNull()
  })

  it('says how a recipe comes to be when there is none', async () => {
    list.mockResolvedValue([])
    page()
    expect(await screen.findByText(/No recipes yet/)).toBeTruthy()
  })
})

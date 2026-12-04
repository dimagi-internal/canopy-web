// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { NEW_RUN, OLD_RUN, RECIPE } from './__fixtures__/recipes'

const get = vi.fn()
const runs = vi.fn()
vi.mock('@/api/recipes', () => ({ getRecipe: (s: string) => get(s), listRecipeRuns: (s: string) => runs(s) }))

import RecipePage, { diffLines } from './RecipePage'

function page() {
  return render(
    <MemoryRouter initialEntries={['/w/connect/recipes/rfi-outreach']}>
      <Routes>
        <Route path="/w/:workspace/recipes/:slug" element={<RecipePage />} />
      </Routes>
    </MemoryRouter>,
  )
}

beforeEach(() => {
  get.mockResolvedValue(RECIPE)
  runs.mockResolvedValue([NEW_RUN, OLD_RUN])
})
afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('RecipePage', () => {
  it('shows the purpose and what it was made from', async () => {
    page()
    expect(await screen.findByText('Build a grounded outreach list per country')).toBeTruthy()
    expect(screen.getByRole('link', { name: 'https://docs.google.com/spreadsheets/d/1' })).toBeTruthy()
    expect(screen.getByText('every row needs a source')).toBeTruthy()
  })

  it('draws the runs newest first, each fresh or building on earlier runs', async () => {
    page()
    const strip = await screen.findByRole('list', { name: 'Runs, newest first' })
    const cards = within(strip).getAllByRole('listitem')
    expect(cards).toHaveLength(2)
    expect(within(cards[0]).getByText(NEW_RUN.ext_id)).toBeTruthy()
    expect(within(cards[0]).getByText('Builds on 1 run')).toBeTruthy()
    expect(within(cards[0]).getByText('open data beat search on applicants')).toBeTruthy()
    expect(within(cards[1]).getByText('Fresh')).toBeTruthy()
    expect(within(cards[1]).getByText('0.89')).toBeTruthy()
    expect(within(cards[0]).getByRole('link', { name: NEW_RUN.ext_id }).getAttribute('href'))
      .toBe(`/w/connect/recipes/rfi-outreach/runs/${NEW_RUN.ext_id}`)
  })

  it('curves a headline metric across runs, oldest first, and can switch metric', async () => {
    page()
    const curve = await screen.findByTestId('metric-curve')
    expect(curve.querySelector('desc')?.textContent).toMatch(/recall across 2 runs: from 0.4 .* to 0.47/)
    fireEvent.click(screen.getByRole('radio', { name: 'grounded' }))
    expect(screen.getByTestId('metric-curve').querySelector('desc')?.textContent).toMatch(/grounded across 2 runs/)
  })

  it('lists versions with their changes, prompts and a diff from the one before', async () => {
    page()
    expect(await screen.findByText('open data before search')).toBeTruthy()
    expect(screen.getByText('first capture')).toBeTruthy()
    expect(screen.getByText('Changes from v1')).toBeTruthy()
    expect(diffLines('a\nb\nc', 'a\nx\nc')).toEqual([
      { kind: ' ', text: 'a' },
      { kind: '-', text: 'b' },
      { kind: '+', text: 'x' },
      { kind: ' ', text: 'c' },
    ])
  })
})

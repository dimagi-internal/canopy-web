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
  it('says what it is for and where it stands, then the latest run and what is next', async () => {
    page()
    expect(await screen.findByText('Build a grounded outreach list per country')).toBeTruthy()
    expect(screen.getByRole('heading', { name: 'Where it stands' })).toBeTruthy()
    expect(screen.getByText(RECIPE.standing)).toBeTruthy()
    const latest = screen.getByTestId('latest-run')
    expect(within(latest).getByRole('link', { name: NEW_RUN.title }).getAttribute('href'))
      .toBe(`/w/connect/recipes/rfi-outreach/runs/${NEW_RUN.ext_id}`)
    expect(within(latest).getByText('47%')).toBeTruthy()
    // What's next: its first sentence, the rest behind "more".
    expect(within(latest).getByText('Harvest member lists first.')).toBeTruthy()
    expect(within(latest).getByText('more')).toBeTruthy()
    // The latest run comes before what the recipe was made from.
    const made = screen.getByRole('heading', { name: 'Made from' })
    expect(latest.compareDocumentPosition(made) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
  })

  it('shows what it was made from as readable lines, never raw JSON', async () => {
    page()
    expect(await screen.findByRole('link', { name: 'https://docs.google.com/spreadsheets/d/1' })).toBeTruthy()
    expect(screen.getByText('every row needs a source')).toBeTruthy()
    const session = screen.getByRole('link', { name: 'lex’s session' })
    expect(session.getAttribute('href')).toBe('/w/connect/sessions/sess-abc')
    expect(session.closest('li')?.textContent).toBe('lex’s session · covers: the email passes')
    expect(screen.getByText(/3 Dec 08:49/).closest('li')?.textContent)
      .toBe('3 Dec 08:49 · Lilianna Bagnoli · import of the 12-country swarm')
    expect(document.body.textContent).not.toContain('{"')
  })

  it('draws the runs newest first by title, each with the same metrics in the same order', async () => {
    page()
    const strip = await screen.findByRole('list', { name: 'Runs, newest first' })
    const cards = within(strip).getAllByRole('listitem')
    expect(cards).toHaveLength(2)
    expect(within(cards[0]).getByRole('link', { name: NEW_RUN.title }).getAttribute('href'))
      .toBe(`/w/connect/recipes/rfi-outreach/runs/${NEW_RUN.ext_id}`)
    expect(within(cards[0]).getByText(`${NEW_RUN.ext_id} · v2`)).toBeTruthy()
    // An untitled run is named by its number and version.
    expect(within(cards[1]).getByRole('link', { name: 'Run 1 · v1' })).toBeTruthy()
    expect(within(cards[0]).getByText('Builds on 1 run')).toBeTruthy()
    const fresh = within(cards[1]).getByText('Started fresh')
    expect(fresh.closest('[title]')?.getAttribute('title')).toBe('no earlier runs were given to this run')
    for (const card of cards) {
      expect([...card.querySelectorAll('dt')].map((d) => d.textContent)).toEqual(['Recall vs reference', 'Grounded', 'Rows'])
    }
    expect(cards[1].querySelector('[data-metric="recall"] dd')?.textContent).toBe('40%Benin+Liberia')
    expect(cards[0].querySelector('[data-metric="rows"] dd')?.textContent).toBe('—')
    expect(within(cards[0]).queryByText('New rows')).toBeNull()
  })

  it('curves a metric across runs by its label, reading {value} entries, and can switch metric', async () => {
    page()
    const curve = await screen.findByTestId('metric-curve')
    expect(curve.querySelector('desc')?.textContent).toMatch(/Recall vs reference across 2 runs: from 40% .* to 47%/)
    fireEvent.click(screen.getByRole('radio', { name: 'Grounded' }))
    expect(screen.getByTestId('metric-curve').querySelector('desc')?.textContent).toMatch(/Grounded across 2 runs/)
  })

  it('explains in one line when fewer than two runs report the metric', async () => {
    runs.mockResolvedValue([NEW_RUN])
    page()
    expect((await screen.findByTestId('metric-curve-empty')).textContent)
      .toBe('Only one run reports recall vs reference so far; the curve needs two.')
  })

  it('lists versions with the first sentence of their changes, the template labelled as one, and a diff', async () => {
    page()
    expect(await screen.findByText('open data before search')).toBeTruthy()
    expect(screen.getByText('First capture.')).toBeTruthy()
    expect(screen.queryByText(/One agent per country, all four tabs/)?.closest('details')).toBeTruthy()
    expect(screen.getByText('How someone might ask for this')).toBeTruthy()
    expect(screen.getByText('A template, not a message anyone sent.')).toBeTruthy()
    expect(screen.queryByText('Request template')).toBeNull()
    expect(screen.getByText('Changes from v1')).toBeTruthy()
    expect(diffLines('a\nb\nc', 'a\nx\nc')).toEqual([
      { kind: ' ', text: 'a' },
      { kind: '-', text: 'b' },
      { kind: '+', text: 'x' },
      { kind: ' ', text: 'c' },
    ])
  })
})

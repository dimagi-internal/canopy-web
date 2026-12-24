// @vitest-environment jsdom
import { cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react'
import { renderWithRouter } from '@/testing/render'
import { openMenu } from '@/testing/interact'
import { Route, Routes } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { NEW_RUN, OLD_RUN, RECIPE, RUN } from './__fixtures__/recipes'

const getRun = vi.fn<typeof RecipesApi.getRecipeRun>()
const copy = vi.fn<typeof RecipesApi.copyRecipeRun>()
const share = vi.fn<typeof RecipesApi.shareRecipeRun>()
const del = vi.fn<typeof RecipesApi.deleteRecipeRun>()
vi.mock(import('@/api/recipes'), () => ({
  getRecipeRun: (...a) => getRun(...a),
  getRecipe: () => Promise.resolve(RECIPE),
  listRecipeRuns: () => Promise.resolve([NEW_RUN, OLD_RUN]),
  copyRecipeRun: (...a) => copy(...a),
  shareRecipeRun: (...a) => share(...a),
  deleteRecipeRun: (...a) => del(...a),
}))

import RecipeRunPage from './RecipeRunPage'
import type * as RecipesApi from '@/api/recipes'

function page() {
  return renderWithRouter(
    <Routes>
      <Route path="/w/:workspace/recipes/:slug/runs/:extId" element={<RecipeRunPage />} />
      <Route path="/w/:workspace/recipes/:slug" element={<p>recipe page</p>} />
    </Routes>,
    { at: `/w/connect/recipes/rfi-outreach/runs/${RUN.ext_id}` },
  )
}

async function openMore() {
  await openMenu(await screen.findByTestId('run-more'))
  await waitFor(() => expect(screen.getByRole('menuitem', { name: 'Delete…' })).toBeTruthy())
}

beforeEach(() => {
  getRun.mockImplementation((ext: string) => Promise.resolve(ext === RUN.ext_id ? RUN : { ...RUN, ext_id: ext, start: 'fresh', builds_on: [] }))
})
afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('RecipeRunPage', () => {
  it('reads top-down: its title, the ext id small, one line of what it found, then its metrics', async () => {
    page()
    const h1 = await screen.findByRole('heading', { level: 1 })
    expect(h1.textContent).toBe(NEW_RUN.title)
    expect(screen.getByTestId('run-ext-id').textContent).toBe(RUN.ext_id)
    expect(screen.getByTestId('run-summary').textContent).toBe(RUN.summary_line)
    const metrics = document.querySelector('dl[aria-label="Metrics"]')!
    // The recipe's metrics in its order, then what the run reports beyond them.
    expect([...metrics.querySelectorAll('dt')].map((d) => d.textContent)).toEqual(['Recall vs reference', 'Grounded', 'Rows', 'New rows'])
    expect(metrics.querySelector('[data-metric="grounded"] dd')?.textContent).toBe('92%')
    expect(metrics.querySelector('[data-metric="rows"] dd')?.textContent).toBe('—')
  })

  it('names an untitled run by its number and version', async () => {
    getRun.mockResolvedValue({ ...RUN, title: '' })
    page()
    expect((await screen.findByRole('heading', { level: 1 })).textContent).toBe('Run 2 · v2')
  })

  it('shows the message exactly as sent with where it was sent, and the exact prompt the agent received', async () => {
    page()
    expect((await screen.findByTestId('request-bubble')).textContent).toBe('Can you list partners in Benin?')
    expect(screen.getByText('Sent by Lilianna')).toBeTruthy()
    expect(screen.getByTestId('request-source').textContent).toBe('Slack DM to ACE, 3 Dec 2026')
    const exact = screen.getByTestId('run-prompt')
    expect(within(exact).getByText('Exact prompt')).toBeTruthy()
    expect(within(exact).getByText('The exact text the agent received.')).toBeTruthy()
    expect(exact.querySelector('pre')?.textContent).toBe('EXACT PROMPT the orchestrator sent')
    // The version's prompt template is never shown as what was sent.
    expect(document.body.textContent).not.toContain(RECIPE.versions[1].prompt)
    expect(screen.queryByTestId('composed-prompt')).toBeNull()
    expect(screen.getByText(/"country": "Benin"/)).toBeTruthy()
    expect(screen.getByRole('link', { name: OLD_RUN.ext_id }).getAttribute('href'))
      .toBe(`/w/connect/recipes/rfi-outreach/runs/${OLD_RUN.ext_id}`)
    expect(screen.getAllByText('Builds on 1 run').length).toBeGreaterThan(0)
  })

  it('says no message was recorded rather than inventing one, and labels a composed prompt as composed', async () => {
    getRun.mockResolvedValue({ ...RUN, request_as_sent: '', request_as_sent_by: '', request_source: '', prompt_exact: false, prompt: 'Find partners.\nOpen data first.' })
    page()
    expect((await screen.findByTestId('request-bubble')).textContent).toBe('No person’s message recorded for this run.')
    expect(screen.queryByText(/Sent by/)).toBeNull()
    expect(screen.queryByTestId('run-prompt')).toBeNull()
    expect(screen.getByText('Prompt composed from version 2')).toBeTruthy()
    expect(screen.getByText(/Not recorded as the text the agent received/)).toBeTruthy()
  })

  it('shows each unit with its tools, its own files, its session and its exact prompt', async () => {
    page()
    expect(await screen.findByText('Open data first')).toBeTruthy()
    expect(screen.getByText('Tools and skills used')).toBeTruthy()
    const unit = screen.getByText('Benin', { selector: 'td' }).closest('tr')!
    expect(within(unit).getByText('79 rows')).toBeTruthy()
    expect(within(unit).getByText('×3')).toBeTruthy()
    expect(within(unit).getByRole('link', { name: 'Open session' }).getAttribute('href')).toBe('/w/connect/sessions/sess-123')
    expect(within(unit).getByRole('link', { name: 'v2 Benin' }).getAttribute('href')).toBe('https://docs.google.com/spreadsheets/d/2')
    expect(within(unit).getByTestId('unit-prompt-Benin').querySelector('pre')?.textContent).toBe('Benin unit prompt, exactly')
    // "Niger" is not "Nigeria": that file is no unit's, and Niger recorded no prompt.
    const niger = screen.getByText('Niger', { selector: 'td' }).closest('tr')!
    expect(within(niger).queryByRole('link')).toBeNull()
    expect(within(niger).queryByText('Exact prompt')).toBeNull()
  })

  it('shows the combined output as Results, the other files folded, and scores by metric name', async () => {
    page()
    const results = await screen.findByTestId('run-results')
    expect(within(results).getByRole('link', { name: 'Combined list and scores' })).toBeTruthy()
    const more = within(results).getByText('Per-unit files (1)')
    expect(more.closest('details')?.open).toBe(false)
    expect(within(results).getByRole('link', { name: 'v2 Nigeria' })).toBeTruthy()
    expect(document.body.textContent).not.toContain('unit-output')
    const scores = screen.getByRole('table', { name: 'Scores' })
    expect([...scores.querySelectorAll('th')].map((t) => t.textContent)).toEqual(['Metric', 'Score', 'Why'])
    const rows = [...scores.querySelectorAll('tbody tr')].map((r) => [...r.querySelectorAll('td')].map((c) => c.textContent))
    expect(rows).toEqual([
      ['Recall vs reference', '47%', 'recall vs reference'],
      ['Universe estimate', '—', 'about 2,000 applicants'],
    ])
    expect(screen.getByText(/Harvest member lists first/)).toBeTruthy()
  })

  it('hides the actions when the API says the viewer may not write or delete', async () => {
    getRun.mockResolvedValue({ ...RUN, may_write: false, may_delete: false })
    page()
    await screen.findByTestId('request-bubble')
    for (const name of ['Run again', 'Share', 'Delete', 'More actions']) expect(screen.queryByRole('button', { name })).toBeNull()
  })

  it('keeps Delete in the overflow menu, never beside Run again and Share', async () => {
    page()
    await screen.findByRole('button', { name: 'Run again' })
    expect(screen.getByRole('button', { name: 'Share' })).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Delete' })).toBeNull()
    expect(screen.queryByRole('menuitem', { name: 'Delete…' })).toBeNull()
    await openMore()
    expect(screen.getByRole('menuitem', { name: 'Delete…' })).toBeTruthy()
  })

  it('offers the overflow menu without run again when only deleting is allowed', async () => {
    getRun.mockResolvedValue({ ...RUN, may_write: false, may_delete: true })
    page()
    expect(await screen.findByRole('button', { name: 'More actions' })).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Run again' })).toBeNull()
  })

  it('runs again building on this run by default, and opens the new run', async () => {
    copy.mockResolvedValue({ ...RUN, ext_id: 'rfi-outreach-2026-12-04-001' })
    page()
    fireEvent.click(await screen.findByRole('button', { name: 'Run again' }))
    const dialog = await screen.findByRole('dialog')
    expect((within(dialog).getByRole('checkbox', { name: new RegExp(RUN.ext_id) }) as HTMLInputElement).checked).toBe(true)
    fireEvent.click(within(dialog).getByRole('checkbox', { name: new RegExp(OLD_RUN.ext_id) }))
    fireEvent.click(within(dialog).getByRole('checkbox', { name: /Start now/ }))
    fireEvent.click(within(dialog).getByRole('button', { name: 'Create the run' }))
    await waitFor(() => expect(copy).toHaveBeenCalled())
    expect(copy).toHaveBeenCalledWith(RUN.ext_id, {
      start: 'builds_on',
      builds_on: [RUN.ext_id, OLD_RUN.ext_id],
      inputs: {},
      dispatch: true,
    })
    await waitFor(() => expect(getRun).toHaveBeenLastCalledWith('rfi-outreach-2026-12-04-001'))
  })

  it('starts fresh with an edited request and inputs, and refuses inputs that are not an object', async () => {
    copy.mockResolvedValue({ ...RUN, ext_id: 'rfi-outreach-2026-12-04-002' })
    page()
    fireEvent.click(await screen.findByRole('button', { name: 'Run again' }))
    const dialog = await screen.findByRole('dialog')
    fireEvent.click(within(dialog).getByRole('radio', { name: 'Start fresh' }))
    expect(within(dialog).queryByRole('checkbox', { name: new RegExp(RUN.ext_id) })).toBeNull()
    fireEvent.change(within(dialog).getByLabelText('Request'), { target: { value: 'Now Liberia, please' } })
    const inputs = within(dialog).getByLabelText(/Inputs/)
    fireEvent.change(inputs, { target: { value: '[1]' } })
    fireEvent.click(within(dialog).getByRole('button', { name: 'Create the run' }))
    expect(await within(dialog).findByRole('alert')).toBeTruthy()
    expect(copy).not.toHaveBeenCalled()
    fireEvent.change(inputs, { target: { value: '{"country": "Liberia"}' } })
    fireEvent.click(within(dialog).getByRole('button', { name: 'Create the run' }))
    await waitFor(() =>
      expect(copy).toHaveBeenCalledWith(RUN.ext_id, {
        start: 'fresh',
        request_as_sent: 'Now Liberia, please',
        inputs: { country: 'Liberia' },
        dispatch: false,
      }),
    )
  })

  it('creates a share link to the public viewer', async () => {
    share.mockResolvedValue({ shared: true, share_token: 'tok123', api_url: null, page_url: null })
    page()
    fireEvent.click(await screen.findByRole('button', { name: 'Share' }))
    const dialog = await screen.findByRole('dialog')
    fireEvent.click(within(dialog).getByRole('button', { name: 'Create a link' }))
    const link = (await within(dialog).findByLabelText('Share link')) as HTMLInputElement
    expect(share).toHaveBeenCalledWith(RUN.ext_id, 'rotate')
    expect(link.value).toMatch(/\/w\/connect\/recipe-share\/tok123$/)
  })

  it('deletes after a confirmation and returns to the recipe', async () => {
    del.mockResolvedValue(undefined)
    page()
    await openMore()
    fireEvent.click(screen.getByRole('menuitem', { name: 'Delete…' }))
    const dialog = await screen.findByRole('dialog')
    expect(del).not.toHaveBeenCalled()
    fireEvent.click(within(dialog).getByRole('button', { name: 'Delete the run' }))
    await waitFor(() => expect(del).toHaveBeenCalledWith(RUN.ext_id))
    expect(await screen.findByText('recipe page')).toBeTruthy()
  })
})

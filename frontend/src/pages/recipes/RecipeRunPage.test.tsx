// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { NEW_RUN, OLD_RUN, RECIPE, RUN } from './__fixtures__/recipes'

const getRun = vi.fn()
const copy = vi.fn()
const share = vi.fn()
const del = vi.fn()
vi.mock('@/api/recipes', () => ({
  getRecipeRun: (e: string) => getRun(e),
  getRecipe: () => Promise.resolve(RECIPE),
  listRecipeRuns: () => Promise.resolve([NEW_RUN, OLD_RUN]),
  copyRecipeRun: (e: string, b: unknown) => copy(e, b),
  shareRecipeRun: (e: string, a: string) => share(e, a),
  deleteRecipeRun: (e: string) => del(e),
}))

import RecipeRunPage from './RecipeRunPage'

function page() {
  return render(
    <MemoryRouter initialEntries={[`/w/connect/recipes/rfi-outreach/runs/${RUN.ext_id}`]}>
      <Routes>
        <Route path="/w/:workspace/recipes/:slug/runs/:extId" element={<RecipeRunPage />} />
        <Route path="/w/:workspace/recipes/:slug" element={<p>recipe page</p>} />
      </Routes>
    </MemoryRouter>,
  )
}

beforeEach(() => {
  getRun.mockImplementation((ext: string) => Promise.resolve(ext === RUN.ext_id ? RUN : { ...RUN, ext_id: ext, start: 'fresh', builds_on: [] }))
})
afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('RecipeRunPage', () => {
  it('shows the request as sent, with inputs, the version prompt and the runs it built on folded beneath', async () => {
    page()
    expect((await screen.findByTestId('request-bubble')).textContent).toBe('Can you list partners in Benin?')
    expect(screen.getByText('Sent by Lilianna')).toBeTruthy()
    expect(screen.getByTestId('version-prompt').textContent).toBe(RECIPE.versions[1].prompt)
    expect(screen.getByText(/"country": "Benin"/)).toBeTruthy()
    expect(screen.getByRole('link', { name: OLD_RUN.ext_id }).getAttribute('href'))
      .toBe(`/w/connect/recipes/rfi-outreach/runs/${OLD_RUN.ext_id}`)
    expect(screen.getAllByText('Builds on 1 run').length).toBeGreaterThan(0)
  })

  it('shows the steps, each unit with its skills and session, and the output', async () => {
    page()
    expect(await screen.findByText('Open data first')).toBeTruthy()
    const unit = screen.getByText('benin').closest('tr')!
    expect(within(unit).getByText('79 rows')).toBeTruthy()
    expect(within(unit).getByText('×3')).toBeTruthy()
    expect(within(unit).getByRole('link', { name: 'Open session' }).getAttribute('href')).toBe('/w/connect/sessions/sess-123')
    expect(screen.getByRole('link', { name: 'Benin list' }).getAttribute('href')).toBe('https://docs.google.com/spreadsheets/d/2')
    expect(within(screen.getByRole('table', { name: 'Verdicts' })).getByText('passed')).toBeTruthy()
    expect(screen.getByText('harvest member lists')).toBeTruthy()
  })

  it('hides the actions when the API says the viewer may not write or delete', async () => {
    getRun.mockResolvedValue({ ...RUN, may_write: false, may_delete: false })
    page()
    await screen.findByTestId('request-bubble')
    for (const name of ['Run again', 'Share', 'Delete']) expect(screen.queryByRole('button', { name })).toBeNull()
  })

  it('offers delete without run again when only deleting is allowed', async () => {
    getRun.mockResolvedValue({ ...RUN, may_write: false, may_delete: true })
    page()
    expect(await screen.findByRole('button', { name: 'Delete' })).toBeTruthy()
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
    fireEvent.click(await screen.findByRole('button', { name: 'Delete' }))
    const dialog = await screen.findByRole('dialog')
    expect(del).not.toHaveBeenCalled()
    fireEvent.click(within(dialog).getByRole('button', { name: 'Delete the run' }))
    await waitFor(() => expect(del).toHaveBeenCalledWith(RUN.ext_id))
    expect(await screen.findByText('recipe page')).toBeTruthy()
  })
})

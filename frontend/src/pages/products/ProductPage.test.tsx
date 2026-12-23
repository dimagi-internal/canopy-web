// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { ProductProblemOut, ProductProblemsOut } from '@/api/products'
import { ProductPage, shortType, trend } from './ProductPage'

const api = vi.hoisted(() => ({ getProductProblems: vi.fn(), decideProblem: vi.fn(), setProductAgent: vi.fn() }))
vi.mock('@/api/products', () => api)
vi.mock('@/api/agents', () => ({ listAgents: vi.fn(async () => ({ items: [{ slug: 'keeper', name: 'Keeper' }] })) }))
vi.mock('@/pages/pulse/ProductConnection', () => ({ ProductConnection: () => null }))

const PROBLEM: ProductProblemOut = {
  id: 4, kind: 'error', source: 'worker', type: 'vendor.AuthenticationError', file: 'shop/ai.py', function: 'ask', line: 7, area: 'reviews',
  frames: [{ file: 'shop/jobs.py', function: 'nightly', line: 3 }, { file: 'shop/ai.py', function: 'ask', line: 7 }],
  request_id: 'req-0001', count: 1204, days: {}, first_seen_at: '2026-12-01T00:00:00Z', last_seen_at: '2026-12-22T00:00:00Z',
  first_release: 'r1', last_release: 'r2', status: 'open', why: 'returned', returns: 1, decided_at: null, decided_by: '',
  decided_note: '', waits_for_release: false, investigation: 9, investigation_status: 'open', held_by: 'Keeper',
  with_person: false, asked_for: '',
}
const PAGE: ProductProblemsOut = {
  product: 'shop', name: 'Shop', workspace: 'acme', may_manage: true, state: 'reporting', built_in: false, parts: [],
  last_report_at: '2026-12-22T00:00:00Z', last_test_at: null, release: 'r2', responder: { slug: 'keeper', name: 'Keeper' },
  responder_chosen: true, open: 1, fixed: 2, ignored: 0, problems: [PROBLEM],
}

function show(page: Partial<ProductProblemsOut> = {}) {
  api.getProductProblems.mockResolvedValue({ ...PAGE, ...page })
  render(
    <MemoryRouter initialEntries={['/w/acme/products/shop']}>
      <Routes><Route path="/w/:workspace/products/:slug" element={<ProductPage />} /></Routes>
    </MemoryRouter>)
}

describe('ProductPage', () => {
  beforeEach(() => { api.decideProblem.mockResolvedValue(undefined) })
  afterEach(() => { cleanup(); vi.clearAllMocks() })

  it('lists a problem with who has it, and shows its code path when opened', async () => {
    show()
    const row = await screen.findByTestId('problem-4')
    expect(within(row).getByText('Keeper')).toBeTruthy()
    expect(within(row).getByText('1,204')).toBeTruthy()
    expect(within(row).getByText('Came back after it was fixed')).toBeTruthy()
    fireEvent.click(within(row).getByRole('button', { name: 'AuthenticationError' }))
    expect(screen.getByTestId('problem-details-4').textContent).toContain('shop/jobs.py:3 nightly')
  })

  it('marks it fixed, fixed in the next release, or ignored, and reads again', async () => {
    show()
    const row = await screen.findByTestId('problem-4')
    fireEvent.click(within(row).getByRole('button', { name: 'Fixed in next release' }))
    await waitFor(() => expect(api.decideProblem).toHaveBeenCalledWith('shop', 4, 'fixed', true))
    await waitFor(() => expect(api.getProductProblems).toHaveBeenCalledTimes(2))
    await waitFor(() => expect(within(row).getByRole<HTMLButtonElement>('button', { name: 'Ignore' }).disabled).toBe(false))
    fireEvent.click(within(row).getByRole('button', { name: 'Ignore' }))
    await waitFor(() => expect(api.decideProblem).toHaveBeenCalledWith('shop', 4, 'ignored', false))
  })

  it('never calls a silent product healthy', async () => {
    show({ state: 'stopped', open: 0, problems: [] })
    expect(await screen.findByText('Stopped reporting')).toBeTruthy()
    expect(screen.queryByText('No open problems.')).toBeNull()
    expect(screen.getByTestId('product-state').textContent).toContain('heard nothing since')
  })

  it('says which part stopped while the rest still reports', async () => {
    const at = '2026-12-22T00:00:00Z'
    show({
      open: 1, parts: [{ source: 'web', state: 'reporting', last_report_at: at }, { source: 'worker', state: 'stopped', last_report_at: at }],
      problems: [{ ...PROBLEM, kind: 'silence', type: '', file: '', function: '', area: '' }],
    })
    expect(within(await screen.findByTestId('problem-4')).getByRole('button', { name: 'The background worker stopped reporting' })).toBeTruthy()
    expect(screen.queryByText('Reporting')).toBeNull()
    expect(screen.getByTestId('product-state').textContent).toContain('nothing from the background worker since')
  })

  it('opens the steps for a product that never reported, and says an empty list means nothing', async () => {
    show({ state: 'never', open: 0, problems: [], last_report_at: null, release: '' })
    expect(await screen.findByText('Not connected')).toBeTruthy()
    expect(screen.getByTestId('product-state').textContent).toContain('never reported')
    expect(screen.getByTestId('product-connect').hasAttribute('open')).toBe(true)
    expect(screen.getByTestId('product-connect').textContent).toContain('canopy_test_error')
  })

  it('has nothing to connect for Canopy itself', async () => {
    show({ built_in: true })
    await screen.findByTestId('problem-4')
    expect(screen.queryByTestId('product-connect')).toBeNull()
  })

  it('shows a member the problems and no way to change them', async () => {
    show({ may_manage: false })
    const row = await screen.findByTestId('problem-4')
    expect(within(row).queryByRole('button', { name: 'Fixed' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Change' })).toBeNull()
    expect(screen.queryByTestId('product-connect')).toBeNull()
  })

  it('changes the responsible agent', async () => {
    show({ responder: null, responder_chosen: false })
    fireEvent.click(await screen.findByRole('button', { name: 'Change' }))
    fireEvent.change(await screen.findByRole('combobox'), { target: { value: 'keeper' } })
    await waitFor(() => expect(api.setProductAgent).toHaveBeenCalledWith('shop', 'keeper'))
  })
})

describe('trend', () => {
  it('has one number per day, oldest first, with the quiet days', () => {
    expect(trend({ '2026-12-20': 3, '2026-12-22': 9, '2026-11-01': 5 }, new Date('2026-12-22T10:00:00Z'), 4))
      .toEqual([0, 3, 0, 9])
    expect(shortType('a.b.CError')).toBe('CError')
  })
})

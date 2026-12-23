// @vitest-environment jsdom
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import type { PulseProductsOut } from '@/api/products'
import { renderWithRouter } from '@/testing/render'

const WEEKS = [
  { start: '2026-12-07', end: '2026-12-14', partial: false },
  { start: '2026-12-14', end: '2026-12-21', partial: true },
]
const RULE = { baseline_weeks: 4, spike_ratio: 2, min_change: 30, min_people: 1, growth_weeks: 3 }
const usage = {
  unit: 'requests', work: [142, 11], by_people: [30, null], by_agents: [112, null], people: [4, 1], errors: [3, 0], top_share_pct: [60, 100], error_classes: {},
  sources: ['product'], flags: [{ week: '2026-12-07', kind: 'spike' as const, value: 142, baseline: 25 }],
}
const report = (week_start: string, state: 'complete' | 'partial' | 'none') => ({
  week_start, state, source: 'product' as const, counted_at: null, received_at: null, counted_from: [], areas_version: '',
  versions: {},
})
const DATA: PulseProductsOut = {
  workspace: 'connect', weeks: WEEKS, rule: RULE, may_add: true,
  products: [{
    slug: 'connect-labs', name: 'Connect Labs', workspace: 'connect', repos: [], description: 'Labs.',
    may_manage: true, unmapped: null,
    reports: [report('2026-12-07', 'complete'), report('2026-12-14', 'partial')],
    metrics: [
      { metric: 'requests', kind: 'sum', adds_up: true, better: 'up', means: 'Web requests and agent calls.', version: 1 },
      { metric: 'people', kind: 'distinct', adds_up: false, better: 'up', means: 'Different people.', version: 1 },
    ],
    areas: [
      { key: 'cea', name: 'CEA', description: 'Cost per outcome.', kind: 'feature', provenance: 'manifest',
        evidence: [], entity: 'area:connect-labs/cea', usage },
      { key: 'sign-in', name: 'Sign-in', description: '', kind: 'foundation', provenance: 'manifest', evidence: [],
        entity: 'area:connect-labs/sign-in', usage: { ...usage, flags: [{ week: '2026-12-07', kind: 'failing', value: 2, baseline: 0.5 }] } },
    ],
  }],
}

const getPulseProducts = vi.fn(async () => DATA)
const editArea = vi.fn<(p: string, k: string, b: object) => Promise<void>>(async () => {})
const CHANGE = { area_key: 'cea', action: 'edited', via: 'edit', by: 'Owner', agent: '', by_for: '', at: '2026-12-21T00:00:00Z',
  before: { name: 'Cost', kind: 'feature' }, after: { name: 'CEA', kind: 'feature' } }
const createProduct = vi.fn<(b: object) => Promise<void>>(async () => {})
const linkProductSite = vi.fn<(p: string, s: string) => Promise<void>>(async () => {})
const mintProductKey = vi.fn<(p: string, l: string) => Promise<object>>(async () => ({ ...KEY, key: 'cprk_once' }))
const revokeProductKey = vi.fn<(p: string, id: number) => Promise<void>>(async () => {})
const KEY = { id: 7, product: 'connect-labs', label: 'prod', created_by: 'Owner', created_at: '2026-12-21T00:00:00Z',
  last_used_at: null, revoked_at: null }
vi.mock('@/api/products', async (orig) => ({
  ...(await orig<typeof import('@/api/products')>()),
  getPulseProducts: () => getPulseProducts(),
  createProduct: (b: object) => createProduct(b),
  getProductConnection: async () => ({ product: 'connect-labs', built_in: false, site: '', sites: ['labs-site'], keys: 1,
    last_report_at: null, last_report_via: '' }),
  linkProductSite: (p: string, s: string) => linkProductSite(p, s),
  listProductKeys: async () => [KEY],
  mintProductKey: (p: string, l: string) => mintProductKey(p, l),
  revokeProductKey: (p: string, id: number) => revokeProductKey(p, id),
  editArea: (p: string, k: string, b: object) => editArea(p, k, b),
  listAreaChanges: async () => [CHANGE, { ...CHANGE, action: 'created', via: 'import:new', by: '', before: null }],
}))

const { ProductsView } = await import('./ProductsView')

afterEach(() => { cleanup(); vi.clearAllMocks() })

describe('ProductsView', () => {
  it('shows each area’s last whole week, its power-user share and flag', async () => {
    renderWithRouter(<ProductsView slug="connect" weeks={8} />)
    const row = await screen.findByTestId('pulse-product-area-cea')
    expect(row.textContent).toContain('142')
    expect(row.textContent).toContain('60%')
    expect(row.textContent).toContain('Spike')
  })

  it('reads a foundation by whether it works, not by who uses it', async () => {
    renderWithRouter(<ProductsView slug="connect" weeks={8} />)
    const group = await screen.findByTestId('pulse-areas-connect-labs-foundation')
    expect(group.textContent).not.toContain('Top share')
    const row = screen.getByTestId('pulse-product-area-sign-in')
    expect(row.textContent).toContain('2.1%')          // 3 errors in 142 uses
    expect(row.textContent).toContain('Failing more')
    expect(row.textContent).not.toContain('60%')
  })

  it('lets an owner change an area, sending only what changed', async () => {
    renderWithRouter(<ProductsView slug="connect" weeks={8} />)
    fireEvent.click(await screen.findByRole('button', { name: 'Edit CEA' }))
    fireEvent.change(screen.getByLabelText('Judged by'), { target: { value: 'foundation' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(editArea).toHaveBeenCalledWith('connect-labs', 'cea', { kind: 'foundation' }))
    await waitFor(() => expect(getPulseProducts).toHaveBeenCalledTimes(2))
  })

  it('says what changed in the list, and who or what changed it', async () => {
    renderWithRouter(<ProductsView slug="connect" weeks={8} />)
    fireEvent.click(await screen.findByRole('button', { name: 'What changed in this list' }))
    const log = await screen.findByTestId('area-history-connect-labs')
    expect(log.textContent).toContain('CEA changed (name, was “Cost”) by Owner')
    expect(log.textContent).toContain('CEA added by the product’s own list')
  })

  it('says how much of the use was agents, and what each number counts', async () => {
    renderWithRouter(<ProductsView slug="connect" weeks={8} />)
    expect((await screen.findByTestId('pulse-product-area-cea')).textContent).toContain('79%')
    expect(screen.getByText('Web requests and agent calls.')).toBeTruthy()
    expect(screen.getByText(/Different people. Not to be added up/)).toBeTruthy()
  })

  it('does not show a week nobody reported as a week of no use', async () => {
    const [p] = DATA.products
    getPulseProducts.mockResolvedValueOnce({ ...DATA, products: [{ ...p, areas: [
      { ...p.areas[0], usage: { ...usage, work: [0, 0], by_people: [null, null], by_agents: [null, null],
        top_share_pct: [null, null], people: [null, null], errors: [null, null], flags: [] } }],
      reports: [report('2026-12-07', 'none'), report('2026-12-14', 'none')] }] })
    renderWithRouter(<ProductsView slug="connect" weeks={8} />)
    expect((await screen.findByTestId('pulse-product-connect-labs')).textContent).toContain('has not reported that week')
    expect(screen.getByTestId('pulse-product-area-cea').textContent).not.toMatch(/\d/)
  })

  it('lets a manager link the host site the product signs with', async () => {
    renderWithRouter(<ProductsView slug="connect" weeks={8} />)
    fireEvent.click(await screen.findByRole('button', { name: 'How it reports' }))
    fireEvent.change(await screen.findByLabelText('Host site'), { target: { value: 'labs-site' } })
    await waitFor(() => expect(linkProductSite).toHaveBeenCalledWith('connect-labs', 'labs-site'))
  })

  it('shows a new key once and revokes one', async () => {
    renderWithRouter(<ProductsView slug="connect" weeks={8} />)
    fireEvent.click(await screen.findByRole('button', { name: 'How it reports' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Make a key' }))
    expect(await screen.findByText('cprk_once')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Revoke' }))
    await waitFor(() => expect(revokeProductKey).toHaveBeenCalledWith('connect-labs', 7))
    expect(screen.getByText('cprk_once')).toBeTruthy()       // reading the keys again must not lose the one shown once
  })

  it('adds a product to the workspace', async () => {
    renderWithRouter(<ProductsView slug="connect" weeks={8} />)
    fireEvent.change(await screen.findByLabelText('Name'), { target: { value: 'My Shop!' } })
    fireEvent.click(screen.getByRole('button', { name: 'Add product' }))
    await waitFor(() => expect(createProduct).toHaveBeenCalledWith(
      { workspace: 'connect', slug: 'my-shop', name: 'My Shop!', description: '' }))
  })
})

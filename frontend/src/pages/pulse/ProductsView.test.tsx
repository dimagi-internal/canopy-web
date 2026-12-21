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
  unit: 'requests', work: [142, 11], people: [4, 1], errors: [3, 0], top_share_pct: [60, 100], error_classes: {},
  sources: ['product'], flags: [{ week: '2026-12-07', kind: 'spike' as const, value: 142, baseline: 25 }],
}
const DATA: PulseProductsOut = {
  workspace: 'connect', weeks: WEEKS, rule: RULE, may_add: true,
  products: [{
    slug: 'connect-labs', name: 'Connect Labs', workspace: 'connect', repos: [], description: 'Labs.',
    may_manage: true, proposals: 1, unmapped: null,
    areas: [
      { key: 'cea', name: 'CEA', description: 'Cost per outcome.', status: 'confirmed', provenance: 'manifest',
        evidence: [], proposal: false, pending: null, entity: 'area:connect-labs/cea', usage },
      { key: 'maps', name: 'Maps', description: '', status: 'proposed', provenance: 'manifest', evidence: [],
        proposal: true, pending: null, entity: 'area:connect-labs/maps', usage: null },
    ],
  }],
}

const getPulseProducts = vi.fn(async () => DATA)
const decideArea = vi.fn<(p: string, k: string, d: string) => Promise<void>>(async () => {})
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
  getProductConnection: async () => ({ product: 'connect-labs', site: '', sites: ['labs-site'], keys: 1,
    last_report_at: null, last_report_via: '' }),
  linkProductSite: (p: string, s: string) => linkProductSite(p, s),
  listProductKeys: async () => [KEY],
  mintProductKey: (p: string, l: string) => mintProductKey(p, l),
  revokeProductKey: (p: string, id: number) => revokeProductKey(p, id),
  decideArea: (p: string, k: string, d: string) => decideArea(p, k, d),
}))

const { ProductsView } = await import('./ProductsView')

afterEach(() => { cleanup(); vi.clearAllMocks() })

describe('ProductsView', () => {
  it('shows each area’s last whole week, its power-user share and flag, and lets an owner confirm a proposal', async () => {
    renderWithRouter(<ProductsView slug="connect" weeks={8} />)
    const row = await screen.findByTestId('pulse-product-area-cea')
    expect(row.textContent).toContain('142')
    expect(row.textContent).toContain('60%')
    expect(row.textContent).toContain('Spike')
    fireEvent.click(screen.getByRole('button', { name: 'Confirm' }))
    await waitFor(() => expect(decideArea).toHaveBeenCalledWith('connect-labs', 'maps', 'confirm'))
    await waitFor(() => expect(getPulseProducts).toHaveBeenCalledTimes(2))
  })

  it('lets a manager link the connected site the product signs with', async () => {
    renderWithRouter(<ProductsView slug="connect" weeks={8} />)
    fireEvent.click(await screen.findByRole('button', { name: 'How it reports' }))
    fireEvent.change(await screen.findByLabelText('Connected site'), { target: { value: 'labs-site' } })
    await waitFor(() => expect(linkProductSite).toHaveBeenCalledWith('connect-labs', 'labs-site'))
  })

  it('shows a new key once and revokes one', async () => {
    renderWithRouter(<ProductsView slug="connect" weeks={8} />)
    fireEvent.click(await screen.findByRole('button', { name: 'How it reports' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Make a key' }))
    expect(await screen.findByText('cprk_once')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Revoke' }))
    await waitFor(() => expect(revokeProductKey).toHaveBeenCalledWith('connect-labs', 7))
  })

  it('adds a product to the workspace', async () => {
    renderWithRouter(<ProductsView slug="connect" weeks={8} />)
    fireEvent.change(await screen.findByLabelText('Name'), { target: { value: 'My Shop!' } })
    fireEvent.click(screen.getByRole('button', { name: 'Add product' }))
    await waitFor(() => expect(createProduct).toHaveBeenCalledWith(
      { workspace: 'connect', slug: 'my-shop', name: 'My Shop!', description: '' }))
  })
})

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
  workspace: 'connect', weeks: WEEKS, rule: RULE,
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
const decideArea = vi.fn(async (_p: string, _k: string, _d: string) => {})
vi.mock('@/api/products', async (orig) => ({
  ...(await orig<typeof import('@/api/products')>()),
  getPulseProducts: () => getPulseProducts(),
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
})

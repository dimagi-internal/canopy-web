// @vitest-environment jsdom
import { cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import type { PulseProductsOut } from '@/api/products'
import { renderWithRouter } from '@/testing/render'
import type * as ProductsApi from '@/api/products'

const WEEKS = [
  { start: '2026-12-07', end: '2026-12-14', partial: false },
  { start: '2026-12-14', end: '2026-12-21', partial: true },
]
const RULE = { baseline_weeks: 4, spike_ratio: 2, min_change: 30, min_people: 1, growth_weeks: 3 }
const usage = {
  unit: 'requests', work: [142, 11], by_people: [30, null], by_agents: [112, null], people: [4, 1], errors: [3, 0], top_share_pct: [60, 100], error_classes: {},
  items: [{}, {}],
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

const getPulseProducts = vi.fn<typeof ProductsApi.getPulseProducts>(async () => DATA)
const editArea = vi.fn<typeof ProductsApi.editArea>(async () => {})
const CHANGE = { area_key: 'cea', action: 'edited', via: 'edit', by: 'Owner', agent: '', by_for: '', at: '2026-12-21T00:00:00Z',
  before: { name: 'Cost', kind: 'feature' }, after: { name: 'CEA', kind: 'feature' } }
const CHANGES = [CHANGE, { ...CHANGE, action: 'created', via: 'import:new', by: '', before: null }]
const listAreaChanges = vi.fn<typeof ProductsApi.listAreaChanges>(async () => CHANGES)
const createProduct = vi.fn<typeof ProductsApi.createProduct>(async () => {})
const linkProductSite = vi.fn<typeof ProductsApi.linkProductSite>(async () => {})
const mintProductKey = vi.fn<typeof ProductsApi.mintProductKey>(async (_, label) => ({ ...KEY, label, key: 'cprk_once' }))
const revokeProductKey = vi.fn<typeof ProductsApi.revokeProductKey>(async () => {})
const KEY = { id: 7, product: 'connect-labs', label: 'prod', created_by: 'Owner', created_at: '2026-12-21T00:00:00Z',
  last_used_at: null, revoked_at: null }
vi.mock(import('@/api/products'), async (orig) => ({
  ...(await orig()),
  getPulseProducts: (...a) => getPulseProducts(...a),
  createProduct: (...a) => createProduct(...a),
  getProductConnection: async () => ({ product: 'connect-labs', built_in: false, site: '', sites: ['labs-site'], keys: 1,
    last_report_at: null, last_report_via: '' }),
  linkProductSite: (...a) => linkProductSite(...a),
  listProductKeys: async () => [KEY],
  mintProductKey: (...a) => mintProductKey(...a),
  revokeProductKey: (...a) => revokeProductKey(...a),
  editArea: (...a) => editArea(...a),
  listAreaChanges: (...a) => listAreaChanges(...a),
}))

const { ProductsView } = await import('./ProductsView')

afterEach(() => { cleanup(); vi.clearAllMocks() })

describe('ProductsView', () => {
  it('shows each area’s last whole week, its power-user share and flag', async () => {
    renderWithRouter(<ProductsView slug="connect" weeks={8} />)
    const row = await screen.findByTestId('pulse-product-area-cea')
    expect(row.textContent).toContain('142')
    expect(row.textContent).toContain('60%')
    expect(row.textContent).toContain('requests')
    expect(row.textContent).toMatch(/Spike, .*142 vs 25/)
  })

  it('reads a foundation by whether it works, not by who uses it', async () => {
    renderWithRouter(<ProductsView slug="connect" weeks={8} />)
    const group = await screen.findByTestId('pulse-areas-connect-labs-foundation')
    expect(group.textContent).not.toContain('Top share')
    const row = screen.getByTestId('pulse-product-area-sign-in')
    expect(row.textContent).toContain('2.1%')          // 3 errors in 142 uses
    expect(row.textContent).toMatch(/Failing more, .*2 vs 0.5 errors per 100 uses/)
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

  it('adds an edit made on this page to the history that is open', async () => {
    renderWithRouter(<ProductsView slug="connect" weeks={8} />)
    fireEvent.click(await screen.findByRole('button', { name: 'What changed in this list' }))
    const log = await screen.findByTestId('area-history-connect-labs')
    listAreaChanges.mockResolvedValueOnce([{ ...CHANGE, action: 'retired' }, ...CHANGES])
    fireEvent.click(screen.getByRole('button', { name: 'Edit CEA' }))
    fireEvent.change(within(screen.getByRole('dialog')).getByLabelText('Name'), { target: { value: 'Cost' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(log.textContent).toContain('CEA retired by Owner'))
  })

  it('says how much of the use was agents, and what each number counts', async () => {
    renderWithRouter(<ProductsView slug="connect" weeks={8} />)
    expect((await screen.findByTestId('pulse-product-area-cea')).textContent).toContain('79%')
    expect(screen.getByText('Web requests and agent calls.')).toBeTruthy()
    expect(screen.getByText(/Different people. Not to be added up/)).toBeTruthy()
  })

  it('lists what people pick from in an area, the most opened first, and leaves out a count not reported', async () => {
    const [p] = DATA.products
    getPulseProducts.mockResolvedValueOnce({ ...DATA, products: [{ ...p, areas: [
      { ...p.areas[0], usage: { ...usage, items: [
        { 'plain-letter': { opened: 0 }, 'wide-table': { opened: 1400, stayed: 9, blocked: 0 } }, { other: { opened: 3 } }] } },
      p.areas[1],
    ] }] })
    renderWithRouter(<ProductsView slug="connect" weeks={8} />)
    const list = await screen.findByLabelText('Items of CEA')
    expect(within(list).getAllByRole('listitem', { hidden: true }).map((li) => li.textContent)).toEqual([
      'wide-table 1,400 opened, 9 stayed, 0 blocked', 'plain-letter 0 opened'])
    expect(screen.getByText('2 items')).toBeTruthy()
    expect(screen.queryByLabelText('Items of Sign-in')).toBeNull()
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
    expect(within(screen.getByTestId('pulse-product-area-cea')).queryByRole('img')).toBeNull()
  })

  it('breaks the line at a week nobody reported, instead of drawing it as zero', async () => {
    const weeks = ['2026-11-23', '2026-11-30', '2026-12-07'].map((start) => ({ start, end: start, partial: false }))
    const [p] = DATA.products
    const nobody = [null, null, null]
    getPulseProducts.mockResolvedValueOnce({ ...DATA, weeks, products: [{ ...p,
      reports: [report('2026-11-23', 'complete'), report('2026-11-30', 'none'), report('2026-12-07', 'complete')],
      areas: [{ ...p.areas[0], usage: { ...usage, work: [50, 0, 60], by_people: nobody, by_agents: nobody,
        people: nobody, errors: nobody, top_share_pct: nobody, flags: [] } }] }] })
    renderWithRouter(<ProductsView slug="connect" weeks={8} />)
    const line = within(await screen.findByTestId('pulse-product-area-cea')).getByRole('img')
    expect(line.querySelectorAll('polyline')).toHaveLength(2)
  })

  it('explains a product with no areas, and leaves out what would explain numbers it does not have', async () => {
    getPulseProducts.mockResolvedValueOnce({ ...DATA, products: [{ ...DATA.products[0], areas: [] }] })
    renderWithRouter(<ProductsView slug="connect" weeks={8} />)
    expect(await screen.findByText('No areas yet.')).toBeTruthy()
    expect(screen.getByRole('link', { name: 'Setup guide' })).toBeTruthy()
    expect(screen.queryByText('What these numbers count')).toBeNull()
    expect(screen.queryByRole('button', { name: 'What changed in this list' })).toBeNull()
  })

  it('says there are no products, and that one can be added', async () => {
    getPulseProducts.mockResolvedValueOnce({ ...DATA, products: [] })
    renderWithRouter(<ProductsView slug="connect" weeks={8} />)
    expect(await screen.findByText('No products here yet.')).toBeTruthy()
    expect(screen.getByText(/Add the first one below/)).toBeTruthy()
  })

  it('lets a manager link the host site the product signs with', async () => {
    renderWithRouter(<ProductsView slug="connect" weeks={8} />)
    fireEvent.click(await screen.findByRole('button', { name: 'How it reports' }))
    fireEvent.change(await screen.findByLabelText('Host site'), { target: { value: 'labs-site' } })
    await waitFor(() => expect(linkProductSite).toHaveBeenCalledWith('connect-labs', 'labs-site'))
  })

  describe('product keys', () => {
    const openKeys = async () => {
      renderWithRouter(<ProductsView slug="connect" weeks={8} />)
      fireEvent.click(await screen.findByRole('button', { name: 'How it reports' }))
      return screen.findByLabelText('Where the key will live')
    }

    it('makes a key only once it says where the key will live', async () => {
      const where = await openKeys()
      expect(screen.getByRole<HTMLButtonElement>('button', { name: 'Make a key' }).disabled).toBe(true)
      fireEvent.change(where, { target: { value: 'Shop secrets' } })
      fireEvent.click(screen.getByRole('button', { name: 'Make a key' }))
      expect((await screen.findByTestId('new-product-key')).textContent).toContain('The new key for Shop secrets')
      expect(mintProductKey).toHaveBeenCalledWith('connect-labs', 'Shop secrets')
    })

    it('keeps a new key on screen until the person has stored it', async () => {
      fireEvent.change(await openKeys(), { target: { value: 'Shop secrets' } })
      fireEvent.click(screen.getByRole('button', { name: 'Make a key' }))
      await screen.findByText('cprk_once')
      fireEvent.click(screen.getByRole('button', { name: 'How it reports' }))
      expect(screen.queryByLabelText('Host site')).toBeNull()
      expect(screen.getByText('cprk_once')).toBeTruthy()
      fireEvent.click(screen.getByRole('button', { name: 'I have stored it' }))
      expect(screen.queryByText('cprk_once')).toBeNull()
    })

    it('revokes a key only after asking about it by name', async () => {
      const asked = vi.spyOn(window, 'confirm').mockReturnValue(false)
      await openKeys()
      fireEvent.click(screen.getByRole('button', { name: 'Revoke prod' }))
      expect(asked.mock.lastCall?.[0]).toContain('Revoke prod?')
      expect(revokeProductKey).not.toHaveBeenCalled()
      asked.mockReturnValue(true)
      fireEvent.click(screen.getByRole('button', { name: 'Revoke prod' }))
      await waitFor(() => expect(revokeProductKey).toHaveBeenCalledWith('connect-labs', 7))
    })
  })

  it('adds a product to the workspace', async () => {
    renderWithRouter(<ProductsView slug="connect" weeks={8} />)
    fireEvent.change(await screen.findByLabelText('Name'), { target: { value: 'My Shop!' } })
    fireEvent.click(screen.getByRole('button', { name: 'Add product' }))
    await waitFor(() => expect(createProduct).toHaveBeenCalledWith(
      { workspace: 'connect', slug: 'my-shop', name: 'My Shop!', description: '' }))
  })
})

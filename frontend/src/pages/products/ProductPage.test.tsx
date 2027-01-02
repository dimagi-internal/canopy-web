// @vitest-environment jsdom
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { ProductProblemOut, ProductProblemsOut } from '@/api/products'
import { ProductPage } from './ProductPage'
import type * as BrainApi from '@/api/brain'
import type * as ProductsApi from '@/api/products'
import type * as AgentsApi from '@/api/agents'
import { openMenu } from '@/testing/interact'
import { partial, type DeepPartial } from '@/testing/partial'

const api = vi.hoisted(() => ({
  getProductProblems: vi.fn<typeof ProductsApi.getProductProblems>(),
  decideProblem: vi.fn<typeof ProductsApi.decideProblem>(), setProductAgent: vi.fn<typeof ProductsApi.setProductAgent>(),
  setProductOwner: vi.fn<typeof ProductsApi.setProductOwner>(),
}))
const listFindingsOn = vi.hoisted(() => vi.fn<typeof BrainApi.listFindingsOn>())
vi.mock(import('@/api/brain'), async (orig) => ({ ...(await orig()), listFindingsOn }))
vi.mock(import('@/workspace/WorkspaceProvider'), async (orig) => ({ ...(await orig()), useWorkspace: () => partial({
  loading: false, workspaces: [{ slug: 'acme', parent: 'org' }, { slug: 'org', parent: null }] }) }))
vi.mock(import('@/components/work/useDirectory'), async (orig) => ({ ...(await orig()), useDirectory: () => partial({
  people: [{ user_id: 1, email: 'sam@example.com' }] }) }))
vi.mock(import('@/api/products'), () => api)
vi.mock(import('@/api/agents'), () => ({ listAgents: vi.fn<typeof AgentsApi.listAgents>(async () => partial({ items: [{ slug: 'keeper', name: 'Keeper' }] })) }))
vi.mock('@/pages/pulse/ProductConnection', () => ({ ProductConnection: () => null }))

const PROBLEM: ProductProblemOut = {
  id: 4, kind: 'error', source: 'worker', type: 'vendor.AuthenticationError', file: 'shop/ai.py', function: 'ask', line: 7, area: 'reviews',
  frames: [{ file: 'shop/jobs.py', function: 'nightly', line: 3 }, { file: 'shop/ai.py', function: 'ask', line: 7 }],
  request_id: 'req-0001', count: 1204, days: {}, first_seen_at: '2026-12-01T00:00:00Z', last_seen_at: '2026-12-22T00:00:00Z',
  first_release: 'r1', last_release: 'r2', status: 'open', why: 'returned', returns: 1, decided_at: null, decided_by: '',
  decided_note: '', waits_for_release: false, investigation: 9, investigation_status: 'open', held_by: 'Keeper',
  with_person: false, asked_for: '',
}
const SECOND: ProductProblemOut = { ...PROBLEM, id: 5, type: 'KeyError', function: 'total', why: 'new' }
const PAGE: ProductProblemsOut = {
  product: 'shop', name: 'Shop', workspace: 'acme', may_manage: true, state: 'reporting', built_in: false, parts: [],
  last_report_at: '2026-12-22T00:00:00Z', last_test_at: null, release: 'r2', responder: { slug: 'keeper', name: 'Keeper' },
  responder_chosen: true, owner: '', open: 1, fixed: 2, ignored: 0, full: false, quiet_days: [], problems: [PROBLEM],
}

/** An answer the test gives when it chooses. */
function held<T = ProductProblemsOut>() {
  let give!: (page: T) => void, fail!: (e: Error) => void
  const answer = new Promise<T>((resolve, reject) => { give = resolve; fail = reject })
  return { answer, give: (page: T) => act(async () => give(page)), fail: (e: Error) => act(async () => fail(e)) }
}

function Address() {
  const { pathname, search } = useLocation()
  return <p data-testid="address">{pathname + search}</p>
}

function open(at = '') {
  render(
    <MemoryRouter initialEntries={[`/w/acme/products/shop${at}`]}>
      <Routes>
        <Route path="/w/:workspace/products/:slug" element={<ProductPage />} />
        <Route path="/w/:workspace/products/:slug/learning" element={<ProductPage tab="learning" />} />
      </Routes>
      <Address />
    </MemoryRouter>)
}

function show(page: Partial<ProductProblemsOut> = {}) {
  api.getProductProblems.mockResolvedValue({ ...PAGE, ...page })
  open()
}

const tab = (name: RegExp) => screen.getByRole('tab', { name })
const button = (name: string) => screen.getByRole<HTMLButtonElement>('button', { name })

describe('ProductPage', () => {
  beforeEach(() => { api.decideProblem.mockResolvedValue(undefined); api.setProductAgent.mockResolvedValue(undefined) })
  afterEach(() => { cleanup(); vi.resetAllMocks(); vi.useRealTimers() })

  it('lists a problem with who has it, and shows its code path when opened', async () => {
    show()
    const row = await screen.findByTestId('problem-4')
    expect(within(row).getAllByText('Keeper').length).toBeGreaterThan(0)
    expect(within(row).getByText('1,204')).toBeTruthy()
    expect(within(row).getByText('Came back after it was fixed')).toBeTruthy()
    fireEvent.click(within(row).getByRole('button', { name: 'AuthenticationError' }))
    expect(screen.getByTestId('problem-details-4').textContent).toContain('shop/jobs.py:3 nightly')
  })

  describe('its tabs', () => {
    it('never shows one tab’s rows, or an empty list, while another tab loads', async () => {
      const fixed = held()
      api.getProductProblems.mockImplementation((_, status) => (status === 'open' ? Promise.resolve(PAGE) : fixed.answer))
      open()
      await screen.findByTestId('problem-4')
      fireEvent.click(tab(/^Fixed/))
      expect(await screen.findByText('Loading…')).toBeTruthy()
      expect(screen.queryByTestId('problem-4')).toBeNull()
      expect(screen.queryByText('Nothing has been fixed yet.')).toBeNull()
      expect(screen.getByRole('heading', { name: 'Shop' })).toBeTruthy()
      expect(tab(/^Fixed 2$/)).toBeTruthy()

      await fixed.give({ ...PAGE, problems: [{ ...SECOND, status: 'fixed' }] })
      expect(await screen.findByTestId('problem-5')).toBeTruthy()
      expect(screen.getByTestId('address').textContent).toBe('/w/acme/products/shop?status=fixed')
    })

    it('shows the failure in place of the rows, and loads again when asked', async () => {
      api.getProductProblems.mockResolvedValueOnce(PAGE).mockRejectedValueOnce(new Error('No connection'))
        .mockResolvedValue({ ...PAGE, problems: [{ ...SECOND, status: 'fixed' }] })
      open()
      await screen.findByTestId('problem-4')
      fireEvent.click(tab(/^Fixed/))
      expect((await screen.findByRole('alert')).textContent).toContain('No connection')
      expect(screen.queryByTestId('problem-4')).toBeNull()
      expect(tab(/^Fixed 2$/)).toBeTruthy()
      fireEvent.click(button('Try again'))
      expect(await screen.findByTestId('problem-5')).toBeTruthy()
    })

    it('opens at the tab the address names, and links back to the products', async () => {
      api.getProductProblems.mockResolvedValue({ ...PAGE, ignored: 0, problems: [] })
      open('?status=ignored')
      expect(await screen.findByText('Nothing is ignored.')).toBeTruthy()
      expect(tab(/^Ignored/).getAttribute('aria-selected')).toBe('true')
      expect(screen.getByRole('link', { name: 'Products' }).getAttribute('href')).toBe('/w/acme/pulse?view=products')
    })
  })

  it('keeps the page’s name when nothing loads, and offers another try', async () => {
    api.getProductProblems.mockRejectedValueOnce(new Error('No connection')).mockResolvedValue(PAGE)
    open()
    expect(await screen.findByText('No connection')).toBeTruthy()
    expect(screen.getByRole('heading', { name: 'shop' })).toBeTruthy()
    fireEvent.click(button('Try again'))
    expect(await screen.findByRole('heading', { name: 'Shop' })).toBeTruthy()
  })

  it('says by itself that a test error arrived, without emptying the page in between', async () => {
    vi.useFakeTimers()
    const never = { ...PAGE, state: 'never' as const, open: 0, problems: [], last_report_at: null }
    api.getProductProblems.mockResolvedValueOnce(never).mockResolvedValue({ ...never, last_test_at: new Date().toISOString() })
    open()
    await act(() => vi.advanceTimersByTimeAsync(0))
    expect(screen.getByTestId('product-state').textContent).not.toContain('test error')
    await act(() => vi.advanceTimersByTimeAsync(5_000))
    expect(screen.getByTestId('product-state').textContent).toContain('A test error arrived just now.')
  })

  describe('deciding', () => {
    const TWO = { ...PAGE, open: 2, problems: [PROBLEM, SECOND] }

    it('keeps the row shut until the list is read again, then says what was done and moves to the next row', async () => {
      const after = held()
      api.getProductProblems.mockResolvedValueOnce(TWO).mockReturnValue(after.answer)
      open()
      await screen.findByTestId('problem-4')
      fireEvent.click(button('Fixed: AuthenticationError in ask'))
      expect(await screen.findByText('AuthenticationError in ask marked fixed.')).toBeTruthy()
      expect(screen.getByRole('status').textContent).toContain('marked fixed')
      expect(button('Fixed: AuthenticationError in ask').disabled).toBe(true)
      expect(button('Ignore: AuthenticationError in ask').disabled).toBe(true)
      expect(button('Fixed: KeyError in total').disabled).toBe(false)

      await after.give({ ...TWO, open: 1, problems: [SECOND] })
      await waitFor(() => expect(screen.queryByTestId('problem-4')).toBeNull())
      await waitFor(() => expect(document.activeElement).toBe(button('KeyError')))
    })

    it('gives the keyboard to the list itself when the last problem leaves it', async () => {
      api.getProductProblems.mockResolvedValueOnce(PAGE).mockResolvedValue({ ...PAGE, open: 0, problems: [] })
      open()
      await screen.findByTestId('problem-4')
      fireEvent.click(button('Ignore: AuthenticationError in ask'))
      expect(await screen.findByText('No open problems.')).toBeTruthy()
      await waitFor(() => expect(document.activeElement).toBe(screen.getByRole('tabpanel')))
    })

    it('opens the row again and says why when the decision is refused', async () => {
      api.decideProblem.mockRejectedValue(new Error('Not yours to decide'))
      show()
      await screen.findByTestId('problem-4')
      fireEvent.click(button('Fixed: AuthenticationError in ask'))
      expect((await screen.findByRole('alert')).textContent).toBe('Not yours to decide')
      expect(button('Fixed: AuthenticationError in ask').disabled).toBe(false)
    })

    it('can wait for the next release, and explains the difference on the page', async () => {
      show()
      await screen.findByTestId('problem-4')
      expect(screen.getByText(/is only counted\s+until the product runs a new release/)).toBeTruthy()
      fireEvent.click(button('Fixed, not live yet: AuthenticationError in ask'))
      expect(await screen.findByText('AuthenticationError in ask marked fixed, from the next release.')).toBeTruthy()
      expect(api.decideProblem).toHaveBeenCalledWith('shop', 4, 'fixed', true)
    })
  })

  describe('who has a problem', () => {
    const row = async () => (await screen.findByTestId('problem-4')).textContent

    it('is nobody until an agent takes it, whoever it waits for', async () => {
      show({ problems: [{ ...PROBLEM, held_by: '' }] })
      expect(await row()).toContain('Nobody yetWaiting for Keeper to start')
    })

    it('is nobody when no agent is responsible', async () => {
      show({ responder: null, problems: [{ ...PROBLEM, held_by: '' }] })
      expect(await row()).toContain('Nobody yet')
      expect(await row()).not.toContain('Waiting for')
    })
  })

  it('says how many of the problems it lists, and that a new kind may be missing', async () => {
    show({ open: 340, full: true })
    expect(await screen.findByText('Showing the latest 1 of 340.')).toBeTruthy()
    expect(screen.getByText(/already holds as many problems of this product as it keeps/)).toBeTruthy()
  })

  it('says neither when everything is listed', async () => {
    show()
    await screen.findByTestId('problem-4')
    expect(screen.queryByText(/Showing the latest/)).toBeNull()
    expect(screen.queryByText(/as many problems/)).toBeNull()
  })

  it('never calls a silent product healthy', async () => {
    show({ state: 'stopped', open: 0, problems: [] })
    expect(await screen.findByText('Stopped reporting')).toBeTruthy()
    expect(screen.queryByText('No open problems.')).toBeNull()
  })

  it('speaks of a silence that is over in the past', async () => {
    api.getProductProblems.mockResolvedValue({ ...PAGE, problems: [
      { ...PROBLEM, kind: 'silence', type: '', file: '', function: '', area: '', status: 'fixed' }] })
    open('?status=fixed')
    const text = (await screen.findByTestId('problem-4')).textContent
    expect(text).toContain('The background worker stopped reporting')
    expect(text).toContain('No report had arrived')
    expect(text).not.toContain('has arrived')
  })

  it('opens the steps for a product that never reported, and says an empty list means nothing', async () => {
    show({ state: 'never', open: 0, problems: [], last_report_at: null, release: '' })
    expect(await screen.findByText('Not connected')).toBeTruthy()
    expect(screen.getByTestId('product-state').textContent).toContain('never reported')
    expect(screen.getByTestId('product-connect').hasAttribute('open')).toBe(true)
  })

  it('has nothing to connect for Canopy itself', async () => {
    show({ built_in: true })
    await screen.findByTestId('problem-4')
    expect(screen.queryByTestId('product-connect')).toBeNull()
  })

  it('shows a member the problems and no way to change them', async () => {
    show({ may_manage: false })
    await screen.findByTestId('problem-4')
    expect(screen.queryByRole('button', { name: /^Fixed/ })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Change' })).toBeNull()
    expect(screen.queryByTestId('product-connect')).toBeNull()
  })

  describe('the responsible agent', () => {
    const NONE = { responder: null, responder_chosen: false }
    const choose = async () => {
      fireEvent.click(await screen.findByRole('button', { name: 'Change' }))
      fireEvent.change(await screen.findByRole('combobox', { name: 'Responsible agent' }), { target: { value: 'keeper' } })
    }

    it('changes only when saved', async () => {
      const saving = held<void>()
      api.setProductAgent.mockReturnValue(saving.answer)
      api.getProductProblems.mockResolvedValueOnce({ ...PAGE, ...NONE }).mockResolvedValue(PAGE)
      open()
      await choose()
      expect(api.setProductAgent).not.toHaveBeenCalled()
      fireEvent.click(button('Save'))
      expect(button('Save').disabled).toBe(true)
      expect(screen.getByRole<HTMLSelectElement>('combobox').disabled).toBe(true)
      await saving.give()
      await waitFor(() => expect(screen.getByTestId('product-responsible').textContent).toContain('Keeper'))
      expect(api.setProductAgent).toHaveBeenCalledWith('shop', 'keeper')
      await waitFor(() => expect(screen.queryByRole('combobox')).toBeNull())
    })

    it('stays as it was when cancelled', async () => {
      show(NONE)
      await choose()
      fireEvent.click(button('Cancel'))
      expect(screen.queryByRole('combobox')).toBeNull()
      expect(screen.getByTestId('product-responsible').textContent).toContain('None: new problems wait here')
      expect(api.setProductAgent).not.toHaveBeenCalled()
      expect(document.activeElement).toBe(button('Change'))
    })
  })

  describe('what was learned about it', () => {
    const list = { object: 'product:shop', workspace: 'acme', name: 'Shop', url: '/w/acme/products/shop' }
    const finding = (id: number, title: string, over: DeepPartial<BrainApi.BrainOutput> = {}) => partial<BrainApi.BrainOutput>({
      id, title, subject_type: 'project', subject: '3', may_set_status: true, kind: 'task', needs: 'do', status: 'open', workspace: 'acme', body: {}, created_at: '2026-12-20T00:00:00Z', rank: 1, concerns: [],
      fix_in: { type: 'area', object: 'area:shop/reports', name: 'Shop: Reports', url: '', said: false, list }, ...over,
    } as DeepPartial<BrainApi.BrainOutput>)

    it('is listed by part though nobody owns it, read from the top of the organisation', async () => {
      listFindingsOn.mockResolvedValue([finding(1, 'Export stops'), finding(2, 'Slow everywhere', { fix_in: null }),
        finding(3, 'Names a part', { fix_in: null, concerns: [{ type: 'area', object: 'area:shop/sign-in', name: 'Shop: Sign-in', url: '' }] }),
        finding(4, 'Water’s own to fix', { fix_in: { object: 'project:7', list: { ...list, object: 'project:7', name: 'Water', url: '/w/acme/projects/water' } } })])
      api.getProductProblems.mockResolvedValue(PAGE)
      open('/learning')
      expect(within(await screen.findByRole('region', { name: 'Reports' })).getByText('Export stops')).toBeTruthy()
      expect(within(screen.getByRole('region', { name: 'Sign-in' })).getByText('Names a part')).toBeTruthy()
      expect(within(screen.getByRole('region', { name: 'The whole product' })).getByText('Slow everywhere')).toBeTruthy()
      expect(screen.queryByText('Water’s own to fix')).toBeNull()
      expect(listFindingsOn).toHaveBeenCalledWith('org', 'product:shop', 'live')
      expect(screen.getByTestId('product-owner').textContent).toContain('Nobody')
      fireEvent.click(tab(/^Handled elsewhere/))
      expect((await screen.findByRole('link', { name: 'Water' })).getAttribute('href')).toBe('/w/acme/projects/water/learning?finding=4')
      expect(screen.queryByRole('button', { name: /^Decide it here/ })).toBeNull()
    })

    it('can be given an owner', async () => {
      listFindingsOn.mockResolvedValue([])
      api.setProductOwner.mockResolvedValue(undefined)
      api.getProductProblems.mockResolvedValueOnce(PAGE).mockResolvedValue({ ...PAGE, owner: 'sam@example.com' })
      open('/learning')
      await openMenu(within(await screen.findByTestId('product-owner')).getByRole('button'))
      fireEvent.click(await screen.findByRole('menuitem', { name: /sam@example.com/ }))
      await waitFor(() => expect(screen.getByTestId('product-owner').textContent).toContain('is asked the questions below'))
      expect(api.setProductOwner).toHaveBeenCalledWith('shop', 'sam@example.com')
    })
  })
})

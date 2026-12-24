// @vitest-environment jsdom
import { cleanup, fireEvent, screen, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import type { PulseLensOut, WorkspacePulseOut } from '@/api/pulse'
import { renderWithRouter } from '@/testing/render'
import type * as PulseApi from '@/api/pulse'
import type * as BrainApi from '@/api/brain'
import type { BrainOutput } from '@/api/brain'
import type { PulseOpportunitiesOut } from '@/api/pulse'
import { partial } from '@/testing/partial'

const WEEKS = [
  { start: '2026-11-30', end: '2026-12-07', partial: false },
  { start: '2026-12-07', end: '2026-12-14', partial: false },
  { start: '2026-12-14', end: '2026-12-21', partial: true },
]

const measure = (key: string, label: string, values: (number | null)[], over = {}) => ({
  key, label, values, unit: 'count' as const, better: 'up' as const, help: `${label}.`, headline: false, href: '', agents: [], trend: null, ...over,
})

const ORG: PulseLensOut = {
  key: 'org', lead: 'people_regular', label: 'Adoption', question: 'Is it spreading and sticking — and what got done?',
  measures: [measure('people_regular', 'People on 3+ days', [4, 6, 2], { headline: true, href: 'settings/members',
    trend: { verdict: 'rising', tone: 'good', recent: 6, before: 4, span: 1 } }),
    measure('failed_pct', 'Runs that failed', [5, 3.5, 1], { unit: 'percent', better: 'down', headline: true,
      trend: { verdict: 'rising', tone: 'bad', recent: 5, before: 3.5, span: 1 },
      agents: [{ agent: 'hal', name: 'Hal', href: '/w/dimagi/agents/hal', recent: 4, before: 2 }] })],
}
const YOU: PulseLensOut = {
  key: 'you', lead: 'you_messages', label: 'You', question: 'Is it doing more for you?',
  measures: [measure('you_messages', 'Messages you sent', [10, 12, 3], { better: '' })],
}
const MEMBER: WorkspacePulseOut = {
  workspace: 'dimagi', name: 'Dimagi', weeks: WEEKS, lenses: [ORG, YOU], tables: null,
  scope: { workspaces: 1, admin_workspaces: 0 },
}

const getWorkspacePulse = vi.fn<typeof PulseApi.getWorkspacePulse>(async () => MEMBER)
vi.mock(import('@/api/pulse'), async (orig) => ({
  ...(await orig()),
  getWorkspacePulse: (...a) => getWorkspacePulse(...a),
  getPulseOpportunities: (...a) => getPulseOpportunities(...a),
}))

vi.mock('./ProductsView', () => ({ ProductsView: () => <p>Products here</p> }))

const finding = (over: Partial<BrainOutput> = {}) => partial<BrainOutput>({
  id: 7, title: 'Hal loses its login', status: 'open', may_set_status: true, may_request_fix: true,
  fixer: { slug: 'ada', name: 'Ada' }, fix_session: null,
  body: { what_happened: 'The token expired.', suggested_fix: 'Renew it.', fix_belongs: { repo: 'shop' } }, ...over,
})
const NEXT: PulseOpportunitiesOut = {
  workspace: 'dimagi', open: 9, places: [{ repo: 'shop', open: 8 }, { repo: '', open: 1 }],
  opportunities: [{ finding: finding(), measure: 'runs_failed', because: 'About Hal, which had 6 of the 9 failed runs.' }],
}
const getPulseOpportunities = vi.fn<typeof PulseApi.getPulseOpportunities>(async () => NEXT)
const askFix = vi.fn<typeof BrainApi.askFix>(async () => partial({ output: finding({ status: 'accepted', fix_agent: { slug: 'ada', name: 'Ada' }, fix_session: '/w/dimagi/sessions/s1' }) }))
const setOutputStatus = vi.fn<typeof BrainApi.setOutputStatus>(async (_ws, _id, status) => finding({ status }))
vi.mock(import('@/api/brain'), async (orig) => ({
  ...(await orig()),
  askFix: (...a) => askFix(...a), setOutputStatus: (...a) => setOutputStatus(...a),
}))

const { PulsePage } = await import('./PulsePage')

afterEach(() => { cleanup(); vi.clearAllMocks() })

function renderPage(query = '') {
  renderWithRouter(<PulsePage />, { at: `/w/dimagi/pulse${query}`, path: '/w/:workspace/pulse' })
}

async function renderAll() {
  renderPage()
  await screen.findByTestId('pulse-trends')
  fireEvent.click(screen.getByRole('radio', { name: 'All measures' }))
}

describe('the pulse page', () => {
  it('opens on how it is going: each lens, the word the server gives it, and the agents behind it', async () => {
    renderPage()
    const org = await screen.findByTestId('pulse-trend-org')
    expect(within(org).getByText('Rising').className).toContain('text-success')
    expect(within(org).getByText(/Last week: 6, against 4 the week before/)).toBeTruthy()
    expect(within(screen.getByTestId('pulse-trend-you')).getByText(/Not enough whole weeks/)).toBeTruthy()
    const summary = screen.getByTestId('pulse-summary')
    expect(within(summary).getByText('Getting better').parentElement?.textContent).toContain('People on 3+ days')
    expect(within(summary).getByText('Getting worse').parentElement?.textContent).toContain('Runs that failed')
    expect(screen.queryByTestId('pulse-lens-org')).toBeNull()
  })

  it('shows any other measure of a lens, and which agents it came from', async () => {
    renderPage()
    const org = await screen.findByTestId('pulse-trend-org')
    fireEvent.change(within(org).getByLabelText('Adoption measure'), { target: { value: 'failed_pct' } })
    const behind = await screen.findByTestId('pulse-behind-org')
    expect(behind.textContent).toBe('Mostly Hal 4 a week (was 2)')
    expect(within(behind).getByRole('link').getAttribute('href')).toBe('/w/dimagi/agents/hal')
  })

  it('opens on the measure, range and place its address names', async () => {
    renderPage('?org=failed_pct&weeks=13&repo=')
    expect(await screen.findByTestId('pulse-behind-org')).toBeTruthy()
    expect(getWorkspacePulse).toHaveBeenLastCalledWith('dimagi', 13)
    expect(getPulseOpportunities).toHaveBeenLastCalledWith('dimagi', { repo: '', limit: undefined })
  })

  it('reads any week by tapping it or with the arrow keys', async () => {
    renderPage()
    const org = await screen.findByTestId('pulse-trend-org')
    const chart = within(org).getByRole('slider')
    expect(chart.getAttribute('aria-valuetext')).toMatch(/: 6$/)            // the last whole week
    fireEvent.click(within(org).getByTestId('pulse-week-people_regular-0'))
    expect(chart.getAttribute('aria-valuetext')).toMatch(/: 4$/)
    fireEvent.keyDown(chart, { key: 'ArrowRight' })
    fireEvent.keyDown(chart, { key: 'ArrowRight' })
    expect(chart.getAttribute('aria-valuetext')).toMatch(/: 6$/)            // the growing week is said, never drawn
    expect(within(org).queryByTestId('pulse-week-people_regular-2')).toBeNull()
    expect(within(org).getByText(/This week so far: 2\./)).toBeTruthy()
  })

  it('offers what to do next, and asks for a fix in one tap', async () => {
    renderPage()
    const next = await screen.findByTestId('pulse-opportunities')
    expect(within(next).getByText('About Hal, which had 6 of the 9 failed runs.')).toBeTruthy()
    expect(within(next).getByText('Renew it.')).toBeTruthy()
    expect(within(next).getByText('Details').getAttribute('href')).toBe('/w/dimagi/brain?tab=findings&finding=7')
    fireEvent.click(within(next).getByRole('button', { name: 'Ask Ada to fix this' }))
    expect((await within(next).findByRole('link', { name: 'Open the conversation' })).getAttribute('href')).toBe('/w/dimagi/sessions/s1')
    expect(askFix).toHaveBeenCalledWith('dimagi', 7)
  })

  it('closes one that is not worth it, and takes that back', async () => {
    renderPage()
    const next = await screen.findByTestId('pulse-opportunities')
    fireEvent.click(within(next).getByRole('button', { name: 'Not worth fixing' }))
    const undo = await within(next).findByRole('button', { name: 'Undo' })
    expect(within(next).queryByRole('button', { name: 'Not worth fixing' })).toBeNull()       // gone, not greyed
    fireEvent.click(undo)
    await within(next).findByRole('button', { name: 'Not worth fixing' })
    expect(setOutputStatus.mock.calls.map((c) => c[2])).toEqual(['dismissed', 'open'])
  })

  it('says why when a decision is refused, and keeps the card', async () => {
    setOutputStatus.mockRejectedValueOnce(new Error('Not yours to set'))
    renderPage()
    const next = await screen.findByTestId('pulse-opportunities')
    fireEvent.click(within(next).getByRole('button', { name: 'Not worth fixing' }))
    expect((await within(next).findByRole('alert')).textContent).toBe('Not yours to set')
    expect(within(next).getByText('Hal loses its login')).toBeTruthy()
  })

  it('narrows to one place, and shows more', async () => {
    renderPage()
    const next = await screen.findByTestId('pulse-opportunities')
    fireEvent.change(within(next).getByLabelText('Fix belongs in'), { target: { value: 'shop' } })
    await vi.waitFor(() => expect(getPulseOpportunities).toHaveBeenLastCalledWith('dimagi', { repo: 'shop', limit: undefined }))
    fireEvent.click(await within(next).findByRole('button', { name: 'Show more' }))
    await vi.waitFor(() => expect(getPulseOpportunities).toHaveBeenLastCalledWith('dimagi', { repo: 'shop', limit: 20 }))
  })

  it('shows nothing to do to someone with nothing to decide', async () => {
    getPulseOpportunities.mockResolvedValueOnce({ workspace: 'dimagi', open: 0, places: [], opportunities: [] })
    renderPage()
    await screen.findByTestId('pulse-trends')
    expect(screen.queryByTestId('pulse-opportunities')).toBeNull()
  })

  it('opens Products without waiting for the pulse', async () => {
    renderPage('?view=products')
    expect(await screen.findByText('Products here')).toBeTruthy()
    expect(getWorkspacePulse).not.toHaveBeenCalled()
  })

  it('says which measures have nothing yet instead of drawing empty rows', async () => {
    getWorkspacePulse.mockResolvedValueOnce({ ...MEMBER, lenses: [{ ...ORG, measures: [...ORG.measures,
      measure('merged', 'Changes merged', [null, null, null])] }] })
    await renderAll()
    expect((await screen.findByTestId('pulse-empty-org')).textContent).toBe('Nothing counted yet for Changes merged.')
    expect(screen.queryByTestId('pulse-measure-merged')).toBeNull()
  })

  it('shows every measure a tap away', async () => {
    await renderAll()
    expect(await screen.findByTestId('pulse-lens-org')).toBeTruthy()
    expect(screen.queryByTestId('pulse-trends')).toBeNull()
  })

  it('draws the lenses it is sent, with the change the overview says', async () => {
    await renderAll()
    const org = await screen.findByTestId('pulse-lens-org')
    expect(within(org).getByText('Is it spreading and sticking — and what got done?')).toBeTruthy()
    expect(screen.queryByTestId('pulse-lens-builder')).toBeNull()
    const regular = within(org).getByTestId('pulse-measure-people_regular')
    expect(within(regular).getByText('+2').className).toContain('text-success')
    const failed = within(org).getByTestId('pulse-measure-failed_pct')
    expect(within(failed).getByText('+1.5 pts').className).toContain('text-destructive')   // the same word as the overview
    expect(screen.getAllByText('So far').length).toBeGreaterThan(0)
    expect(screen.queryByTestId('pulse-agents')).toBeNull()
  })

  it('reads again for another range', async () => {
    await renderAll()
    await screen.findByTestId('pulse-lens-org')
    fireEvent.click(screen.getByRole('radio', { name: 'Quarter' }))
    await vi.waitFor(() => expect(getWorkspacePulse).toHaveBeenLastCalledWith('dimagi', 13))
  })

  it('shows who did the work to someone who runs the workspace', async () => {
    getWorkspacePulse.mockResolvedValueOnce({
      ...MEMBER, scope: { workspaces: 2, admin_workspaces: 2 },
      tables: {
        week: '2026-12-07',
        agents: [{ agent: 'hal', turns: 9, failed: 1, sessions: 0, messages: 0, settings: 0, mcp_calls: 0, tasks_done: 4,
          people: 2, active_days: 5, input_tokens: 0, output_tokens: 0, cache_read_tokens: 0, cache_creation_tokens: 0,
          last_at: null }],
        people: [],
      },
    })
    await renderAll()
    const agents = await screen.findByTestId('pulse-agents')
    expect(within(agents).getByText('hal')).toBeTruthy()
    expect(screen.getByTestId('pulse-scope').textContent).toContain('you run 2')
    expect(screen.getByText('Nobody did anything that week.')).toBeTruthy()
  })

  it('flags busy areas to someone who runs the workspace, and says when no learner is aimed', async () => {
    getWorkspacePulse.mockResolvedValueOnce({
      ...MEMBER, scope: { workspaces: 2, admin_workspaces: 2 },
      areas: {
        baseline_weeks: 4, spike_ratio: 2, min_change: 30, min_people: 1, growth_weeks: 3,
        areas: [
          { kind: 'agent', key: 'labsdata', label: 'Labs data', href: '/w/labs/agents/labsdata', learners: [],
            work: [25, 142, 11], people: [2, 4, 2], failed: [0, 3, 0],
            flags: [{ week: '2026-12-07', kind: 'spike', value: 142, baseline: 25 }] },
          { kind: 'tool', key: 'kb', label: 'kb tools', href: '/w/dimagi/activity', learners: null,
            work: [10, 60, 0], people: [1, 3, 0], failed: [0, 0, 0],
            flags: [{ week: '2026-12-07', kind: 'spike', value: 60, baseline: 8 }] },
        ],
      },
    })
    await renderAll()
    const card = await screen.findByTestId('pulse-areas')
    expect(within(card).getByText(/at least 2× the mean of the 4 before it/)).toBeTruthy()
    const row = within(card).getByTestId('pulse-area-agent-labsdata')
    expect(within(row).getByText('Labs data').closest('a')?.getAttribute('href')).toBe('/w/labs/agents/labsdata')
    expect(within(row).getByText('142')).toBeTruthy()                    // the flagged week's runs, not this week's
    expect(within(row).getByText('No learner aimed')).toBeTruthy()
    expect(within(row).getByText(/Spike/)).toBeTruthy()
    expect(within(within(card).getByTestId('pulse-area-tool-kb')).getByText('—')).toBeTruthy()
  })

  it('shows no busy areas to a member', async () => {
    await renderAll()
    await screen.findByTestId('pulse-lens-org')
    expect(screen.queryByTestId('pulse-areas')).toBeNull()
  })
})

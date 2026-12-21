// @vitest-environment jsdom
import { cleanup, fireEvent, screen, within } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import type { PulseLensOut, WorkspacePulseOut } from '@/api/pulse'
import { renderWithRouter } from '@/testing/render'

const WEEKS = [
  { start: '2026-11-30', end: '2026-12-07', partial: false },
  { start: '2026-12-07', end: '2026-12-14', partial: false },
  { start: '2026-12-14', end: '2026-12-21', partial: true },
]

const measure = (key: string, label: string, values: (number | null)[], over = {}) => ({
  key, label, values, unit: 'count' as const, better: 'up' as const, help: `${label}.`, headline: false, href: '', ...over,
})

const ORG: PulseLensOut = {
  key: 'org', label: 'Adoption', question: 'Is it spreading and sticking — and what got done?',
  measures: [measure('people_regular', 'People on 3+ days', [4, 6, 2], { headline: true, href: 'settings/members' }),
    measure('failed_pct', 'Runs that failed', [5, 3.5, 1], { unit: 'percent', better: 'down' })],
}
const YOU: PulseLensOut = {
  key: 'you', label: 'You', question: 'Is it doing more for you?',
  measures: [measure('you_messages', 'Messages you sent', [10, 12, 3], { better: '' })],
}
const MEMBER: WorkspacePulseOut = {
  workspace: 'dimagi', name: 'Dimagi', weeks: WEEKS, lenses: [ORG, YOU], tables: null,
  scope: { workspaces: 1, admin_workspaces: 0 },
}

const getWorkspacePulse = vi.fn<(slug: string, weeks: number) => Promise<WorkspacePulseOut>>(async () => MEMBER)
vi.mock('@/api/pulse', async (orig) => ({
  ...(await orig<typeof import('@/api/pulse')>()),
  getWorkspacePulse: (slug: string, weeks: number) => getWorkspacePulse(slug, weeks),
}))

const { PulsePage } = await import('./PulsePage')

afterEach(() => { cleanup(); vi.clearAllMocks() })

function renderPage() {
  renderWithRouter(<PulsePage />, { at: '/w/dimagi/pulse', path: '/w/:workspace/pulse' })
}

async function renderAll() {
  renderPage()
  await screen.findByTestId('pulse-trends')
  fireEvent.click(screen.getByRole('radio', { name: 'All measures' }))
}

describe('the pulse page', () => {
  it('opens on trends: one line per lens, the way it is heading, and nothing else', async () => {
    renderPage()
    const org = await screen.findByTestId('pulse-trend-org')
    expect(within(org).getByText('People on 3+ days').closest('a')?.getAttribute('href')).toBe('/w/dimagi/settings/members')
    expect(within(org).getByText('Rising').className).toContain('text-success')     // 4 → 6 whole weeks, more is better
    expect(within(org).getByText(/Last week: 6 on average, against 4 the week before/)).toBeTruthy()
    expect(screen.queryByTestId('pulse-trend-you')).toBeNull()                     // activity alone has no way to be better
    expect(screen.queryByTestId('pulse-lens-org')).toBeNull()
    expect(screen.queryByTestId('pulse-moved')).toBeNull()
  })

  it('shows every measure a tap away', async () => {
    await renderAll()
    expect(await screen.findByTestId('pulse-lens-org')).toBeTruthy()
    expect(screen.queryByTestId('pulse-trends')).toBeNull()
  })

  it('draws the lenses it is sent, with the headline from the last whole week and its change', async () => {
    await renderAll()
    const org = await screen.findByTestId('pulse-lens-org')
    expect(within(org).getByText('Is it spreading and sticking — and what got done?')).toBeTruthy()
    expect(screen.queryByTestId('pulse-lens-builder')).toBeNull()
    const regular = within(org).getByTestId('pulse-measure-people_regular')
    expect(within(regular).getByText('+2')).toBeTruthy()             // 6 last week vs 4 the week before
    const failed = within(org).getByTestId('pulse-measure-failed_pct')
    expect(within(failed).getByText('−1.5 pts').className).toContain('text-success')   // fewer failures is good
    expect(screen.getAllByText('so far').length).toBeGreaterThan(0)
    expect(screen.queryByTestId('pulse-agents')).toBeNull()
  })

  it('leads with what moved most, linked to where to look into it', async () => {
    await renderAll()
    const moved = await screen.findByTestId('pulse-moved')
    const better = within(moved).getByText('People on 3+ days')
    expect(better.closest('a')?.getAttribute('href')).toBe('/w/dimagi/settings/members')
    expect(within(moved).getByText('+2')).toBeTruthy()
    expect(within(moved).getByText('Runs that failed')).toBeTruthy()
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
        baseline_weeks: 4, spike_ratio: 2, min_change: 30, min_people: 3, growth_weeks: 3,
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

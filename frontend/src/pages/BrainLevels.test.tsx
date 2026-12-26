// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react'
import { renderWithRouter } from '@/testing/render'
import type * as BrainApi from '@/api/brain'
import type { BrainLevels } from '@/api/brain'
import { partial } from '@/testing/partial'

const getBrainLevels = vi.fn<typeof BrainApi.getBrainLevels>()
const getBrainAutonomy = vi.fn<typeof BrainApi.getBrainAutonomy>()
const getBrainAudits = vi.fn<typeof BrainApi.getBrainAudits>()
vi.mock(import('@/api/brain'), () => ({ getBrainLevels, getBrainAutonomy, getBrainAudits }))

const { BrainPage } = await import('./BrainPage')

const learner = (slug: string, enabled: boolean, targets = 0) => ({
  slug, name: slug, purpose_class: 'system', enabled, targets, operators: ['ada'], target_operators: targets ? ['ada'] : [],
})

const LEVELS = partial<BrainLevels>({
  workspace: 'dimagi', workspaces: ['connect', 'dimagi'], days: 28, since: new Date().toISOString(), small: 3,
  stale_days: 21,
  levels: [
    {
      level: 'system', title: 'System', question: 'Does canopy learn where its agents and tools fail?', learning: true,
      rows: [
        {
          key: 'system-learning', label: 'System learning', learning: true, gap: '', note: '',
          learners: [learner('system-learning', true, 1)],
          coverage: { sessions_read: 42, people: 5, effective_people: 2.3, consent_class: 'system', consented: 7 },
          output: { raised: 9, by_kind: { finding: 120 } },
          loop: { total: 120, decided: 6, done: 4, open: 50, open_stale: 30, median_days_to_decide: 3, median_days_to_fix: 8,
            ever_decided: true },
          quality: { predictions_checked: 4, predictions_held: 3, audits_labelled: 0, audit_precision: null },
        },
        {
          key: 'system-patterns', label: 'System patterns', learning: false, gap: 'Not learning: learner switched off',
          note: '', learners: [learner('system-patterns', false)],
          coverage: { sessions_read: null, people: null, effective_people: null, consent_class: 'aggregate', consented: null },
          output: null, loop: null, quality: null,
        },
      ],
    },
    {
      level: 'team', title: 'Team', question: 'Does Brain learn about teams?', learning: false,
      rows: [{ key: 'team', label: 'Teams', learning: false, gap: 'Not learning: no learner exists', note: '', learners: [],
        coverage: null, output: null, loop: null, quality: null }],
    },
  ],
})

afterEach(() => { cleanup(); vi.clearAllMocks() })

describe('Brain by level', () => {
  it('shows each level, its figures, and the gaps in words', async () => {
    getBrainLevels.mockResolvedValue(LEVELS)
    renderWithRouter(<BrainPage />, { at: '/w/dimagi/brain?tab=levels', path: '/w/:workspace/brain' })
    const system = await screen.findByRole('region', { name: 'System' })
    const learning = within(system).getByTestId('level-row-system-learning')
    expect(learning.textContent).toMatch(/42 sessions read · 5 people \(effective 2.3\)/)
    expect(learning.textContent).toMatch(/30 over 21d/)
    expect(learning.textContent).toMatch(/3\/4 predictions held/)
    expect(learning.textContent).toMatch(/no audits labelled yet/)
    const patterns = within(system).getByTestId('level-row-system-patterns')
    expect(patterns.textContent).toMatch(/Not learning: learner switched off/)
    expect(patterns.textContent).toMatch(/<3 agreed to aggregate/)
    expect(patterns.textContent).not.toMatch(/0 raised/)
    const team = screen.getByRole('region', { name: 'Team' })
    expect(team.textContent).toMatch(/Not learning: no learner exists/)
    expect(team.textContent).toMatch(/not learning/)
    expect(getBrainLevels).toHaveBeenCalledWith('dimagi', 28)
  })

  it('reads again over a longer window', async () => {
    getBrainLevels.mockResolvedValue(LEVELS)
    renderWithRouter(<BrainPage />, { at: '/w/dimagi/brain?tab=levels', path: '/w/:workspace/brain' })
    fireEvent.change(await screen.findByLabelText('Window'), { target: { value: '91' } })
    await waitFor(() => expect(getBrainLevels).toHaveBeenLastCalledWith('dimagi', 91))
    expect(await screen.findByTestId('level-row-system-learning')).toBeTruthy()
  })

  it('says why when the server refuses', async () => {
    getBrainLevels.mockRejectedValue(new Error("Only dimagi's owners and admins (or an ancestor's) see how Brain is doing there"))
    renderWithRouter(<BrainPage />, { at: '/w/dimagi/brain?tab=levels', path: '/w/:workspace/brain' })
    expect(await screen.findByText(/owners and admins/)).toBeTruthy()
  })
})

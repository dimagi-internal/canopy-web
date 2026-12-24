// @vitest-environment jsdom
//
// A manager sync is a periodic self-review of the agent's work with its own
// grades. "Sync" does not say that (a data sync? a repo sync?), so it is
// "Status reports" — a section on the Turns page, at `#status-reports`.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, screen, waitFor, within } from '@testing-library/react'
import type * as AgentsApi from '@/api/agents'
import { partial } from '@/testing/partial'

const { listAgentTurns, listAgentSyncs } = vi.hoisted(() => ({
  listAgentTurns: vi.fn<typeof AgentsApi.listAgentTurns>(),
  listAgentSyncs: vi.fn<typeof AgentsApi.listAgentSyncs>(),
}))
vi.mock(import('@/api/agents'), async (orig) => ({
  ...(await orig()),
  listAgentTurns, listAgentSyncs,
}))
vi.mock('react-router-dom', async (orig) => ({
  ...(await orig<typeof import('react-router-dom')>()),
  useOutletContext: () => ({ agent: { slug: 'echo', name: 'Echo', workspace: 'connect' } }),
}))

const { AgentTurnsSection } = await import('./AgentTurnsSection')
const { renderWithRouter } = await import('@/testing/render')

afterEach(() => { cleanup(); vi.clearAllMocks() })

function renderTurns(hash = '') {
  renderWithRouter(
    <AgentTurnsSection />,
    { at: `/w/connect/agents/echo/turns${hash}`, path: '/w/:workspace/agents/:slug/turns' },
  )
}

describe('AgentTurnsSection status reports', () => {
  it('shows status reports in a #status-reports section', async () => {
    listAgentTurns.mockResolvedValue(partial({ items: [] }))
    listAgentSyncs.mockResolvedValue(partial({ items: [
      { id: 9, title: 'September review', summary: 'went fine', doc_url: 'https://d/9',
        period_start: '2026-09-01T00:00:00Z', period_end: '2026-09-30T00:00:00Z',
        self_grades: { work: 'B' }, source: 'manager-sync', agent_slug: 'echo' },
    ] }))
    renderTurns()
    const reports = await screen.findByRole('region', { name: 'Status reports' })
    expect(reports.id).toBe('status-reports')
    await waitFor(() => expect(within(reports).getByText(/September review/)).toBeTruthy())
    expect(reports.textContent).not.toContain('Sync')
  })

  it('says so when there are no status reports, rather than hiding the section', async () => {
    listAgentTurns.mockResolvedValue(partial({ items: [] }))
    listAgentSyncs.mockResolvedValue(partial({ items: [] }))
    renderTurns()
    await waitFor(() => expect(screen.getByText('No status reports yet.')).toBeTruthy())
  })

  it('scrolls to the element named by the hash on mount (a turn id, and #status-reports)', async () => {
    const scroll = vi.fn()
    Element.prototype.scrollIntoView = scroll
    listAgentTurns.mockResolvedValue(partial({ items: [{
      id: 'abc-123', agent_slug: 'echo', title: 'A turn', summary: '', status: 'completed',
      task_ext_ids: [], work_product_urls: [], session_slug: '', share_token: '',
    }] }))
    listAgentSyncs.mockResolvedValue(partial({ items: [] }))
    renderTurns('#abc-123')
    await waitFor(() => expect(document.getElementById('abc-123')).toBeTruthy())
    await waitFor(() => expect(scroll).toHaveBeenCalled())
    expect(scroll.mock.instances.some((el) => (el as Element).id === 'abc-123')).toBe(true)
    cleanup()
    scroll.mockClear()
    renderTurns('#status-reports')
    await waitFor(() => expect(scroll.mock.instances.some((el) => (el as Element).id === 'status-reports')).toBe(true))
  })
})

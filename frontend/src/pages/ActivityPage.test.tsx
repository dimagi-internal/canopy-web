// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, screen } from '@testing-library/react'
import { Route, Routes } from 'react-router-dom'
import type * as TurnsApi from '@/api/turns'
import { partial, type DeepPartial } from '@/testing/partial'
import type { Turn } from '@/components/activity/turnLog'
import type * as LogsApi from '@/api/logs'

const turn = (over: DeepPartial<Turn> = {}) => partial<Turn>({
  id: 't1', agent_slug: 'hal', project: '', target: 'hal', workspace_slug: 'connect',
  origin: 'api', status: 'done', routing: 'any', prompt: '', origin_ref: {},
  claimed_by_name: 'cloud', claimed_by_location: 'cloud', claimed_by_owner_name: '', enqueued_by_email: null, initiator: {}, session_id: '',
  result_note: '', content_hidden: true, created_at: new Date().toISOString(),
  ...over,
})
const turns = { current: [turn()] }
// Event log, MCP calls and where a run ran are operator machinery.
const operator = { current: true }
// Every workspace the page asked about (undefined: "any of mine").
const asked: (string | null | undefined)[] = []
vi.mock('@/workspace/useOperatorCheck', () => ({
  useOperatorCheck: () => (slug?: string | null) => { asked.push(slug); return operator.current },
}))
vi.mock(import('@/api/turns'), () => ({
  listTurns: vi.fn<typeof TurnsApi.listTurns>(async () => turns.current),
  listTurnEvents: vi.fn<typeof TurnsApi.listTurnEvents>(async () => []),
}))
vi.mock(import('@/api/logs'), () => ({
  listEvents: vi.fn<typeof LogsApi.listEvents>(async () => [{
    id: 1, workspace: 'connect', source: 'runner', kind: 'offline', level: 'error', key: 'k',
    summary: 'cloud-ec2-1 went offline', payload: {}, count: 3,
    first_seen_at: new Date().toISOString(), last_seen_at: new Date().toISOString(),
  }]),
  listMcpCalls: vi.fn<typeof LogsApi.listMcpCalls>(async () => []),
}))

const { default: ActivityPage } = await import('./ActivityPage')
const { renderWithRouter } = await import('@/testing/render')

afterEach(() => {
  cleanup()
  operator.current = true
  turns.current = [turn()]
  asked.length = 0
})

function at(url: string) {
  renderWithRouter(<ActivityPage />, { at: url })
}

describe('ActivityPage logs', () => {
  it('opens the event log from ?log=events', async () => {
    at('/w/connect/activity?log=events')
    expect(await screen.findByText('cloud-ec2-1 went offline')).toBeTruthy()
  })

  it('says who can see MCP calls when there are none', async () => {
    at('/w/connect/activity?log=mcp')
    expect(await screen.findByTestId('mcp-calls-empty')).toBeTruthy()
  })

  it('shows the turn log by default', async () => {
    at('/w/connect/activity')
    // A member reads where it ran; the runner's name is the cell's tooltip.
    // It says so twice: the Runs in column, and a phone's line under the agent.
    const both = await screen.findAllByText('Canopy cloud')
    expect(both).toHaveLength(2)
    const phone = both.find((el) => el.closest('[data-testid^="phone-line-"]'))
    const cell = both.find((el) => el !== phone)!
    expect(phone).toBeTruthy()
    expect(cell.getAttribute('title')).toBe('Runner: cloud')
  })
})

describe('ActivityPage for a member', () => {
  it('shows no runner, no Runs in column, and no operator logs', async () => {
    operator.current = false
    at('/w/connect/activity?log=events')
    // ?log=events falls back to Runs: the tab is not theirs.
    expect(await screen.findAllByText('hal')).toBeTruthy()
    expect(screen.queryByText('cloud-ec2-1 went offline')).toBeNull()
    expect(screen.queryByRole('navigation', { name: 'Logs' })).toBeNull()
    expect(screen.queryByText('Runs in')).toBeNull()
    expect(screen.queryByText('Canopy cloud')).toBeNull()
    expect(document.querySelector('[title^="Runner:"]')).toBeNull()
  })
})

describe('ActivityPage — a run links to its session', () => {
  it('opens the session the run ran in', async () => {
    turns.current = [turn({
      content_hidden: false,
      canopy_session_id: 's1',
      canopy_session_url: 'https://canopy.example/w/connect/sessions/s1',
    })]
    at('/w/connect/activity')
    const link = await screen.findByTestId('run-session-t1')
    expect(link.getAttribute('href')).toBe('/w/connect/sessions/s1')
  })

  it('does not link a run whose details are hidden from the viewer, or one with no session', async () => {
    turns.current = [
      turn({ canopy_session_url: 'https://canopy.example/w/connect/sessions/s1' }),
      turn({ id: 't2', content_hidden: false, canopy_session_url: null }),
    ]
    at('/w/connect/activity')
    await screen.findAllByText('Canopy cloud')
    expect(screen.queryByTestId('run-session-t1')).toBeNull()
    expect(screen.queryByTestId('run-session-t2')).toBeNull()
  })
})

describe('ActivityPage — whose operator view', () => {
  function mounted(url: string) {
    renderWithRouter(
      <Routes>
        <Route path="/activity" element={<ActivityPage />} />
        <Route path="/w/:workspace/activity" element={<ActivityPage />} />
      </Routes>,
      { at: url },
    )
  }

  it("asks about the page's own workspace under /w/:workspace", async () => {
    mounted('/w/connect/activity')
    await screen.findAllByText('Canopy cloud')
    expect(asked).toContain('connect')
    expect(asked).not.toContain(undefined)
  })

  it('asks about any of your workspaces only on the unscoped /activity', async () => {
    mounted('/activity')
    await screen.findAllByText('Canopy cloud')
    expect(asked[0]).toBeUndefined()
  })

  it("shows a run's status in a person's word", async () => {
    turns.current = [turn({ status: 'lost' })]
    mounted('/w/connect/activity')
    // The chip, and the Status filter's option, both say it in words.
    const shown = await screen.findAllByText('Interrupted')
    expect(shown.some((el) => el.getAttribute('data-status') === 'lost')).toBe(true)
    expect(screen.queryByText('lost')).toBeNull()
  })
})

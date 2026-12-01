// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

const turn = (over: Record<string, unknown> = {}) => ({
  id: 't1', agent_slug: 'hal', project: '', target: 'hal', workspace_slug: 'connect',
  origin: 'api', status: 'done', routing: 'any', prompt: '', origin_ref: {},
  claimed_by_name: 'cloud', claimed_by_location: 'cloud', claimed_by_owner_name: '', enqueued_by_email: null, initiator: {}, session_id: '',
  result_note: '', content_hidden: true, created_at: new Date().toISOString(),
  ...over,
})
const turns = { current: [turn()] }
// Event log, MCP calls and where a run ran are operator machinery.
const operator = { current: true }
vi.mock('@/workspace/useOperatorCheck', () => ({ useOperatorCheck: () => () => operator.current }))
vi.mock('@/api/turns', () => ({
  listTurns: vi.fn(async () => turns.current),
  listTurnEvents: vi.fn(async () => []),
}))
vi.mock('@/api/logs', () => ({
  listEvents: vi.fn(async () => [{
    id: 1, workspace: 'connect', source: 'runner', kind: 'offline', level: 'error', key: 'k',
    summary: 'cloud-ec2-1 went offline', payload: {}, count: 3,
    first_seen_at: new Date().toISOString(), last_seen_at: new Date().toISOString(),
  }]),
  listMcpCalls: vi.fn(async () => []),
}))

const { default: ActivityPage } = await import('./ActivityPage')

afterEach(() => {
  cleanup()
  operator.current = true
  turns.current = [turn()]
})

function at(url: string) {
  render(<MemoryRouter initialEntries={[url]}><ActivityPage /></MemoryRouter>)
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

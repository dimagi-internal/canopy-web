// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'

const { listTasks, listSessions, createSession, sendMessage, agent, waiting } = vi.hoisted(() => ({
  listTasks: vi.fn(),
  listSessions: vi.fn(),
  createSession: vi.fn(),
  sendMessage: vi.fn(),
  agent: {
    current: {
      slug: 'hal', name: 'Hal', workspace: 'dimagi',
      description: 'A tech advisor and contributor for Jonathan.',
      owner: { user_id: 1, name: 'Jonathan Jackson', email: 'jj@example.com' },
    } as Record<string, unknown>,
  },
  waiting: { current: undefined as number | undefined },
}))
vi.mock('@/api/agents', () => ({}))
vi.mock('@/api/work', () => ({ listTasks }))
vi.mock('@/api/chat', () => ({ listSessions, createSession, sendMessage }))
vi.mock('@/components/work/useDirectory', () => ({ useDirectory: () => ({ people: [], agents: [] }) }))
vi.mock('react-router-dom', async (orig) => ({
  ...(await orig<typeof import('react-router-dom')>()),
  useOutletContext: () => ({ agent: agent.current, waiting: waiting.current }),
}))

const { AgentOverviewSection } = await import('./AgentOverviewSection')

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  waiting.current = undefined
})

const now = new Date().toISOString()

function Where() {
  const loc = useLocation()
  return <span data-testid="where">{loc.pathname + loc.search}</span>
}

function renderPage(entry = '/w/dimagi/agents/hal/overview') {
  return render(
    <MemoryRouter initialEntries={[entry]}>
      <Routes>
        <Route path="/w/:workspace/agents/:slug/overview" element={<><AgentOverviewSection /><Where /></>} />
        <Route path="/w/:workspace/sessions/:id" element={<Where />} />
      </Routes>
    </MemoryRouter>,
  )
}

describe('AgentOverviewSection', () => {
  it('says what the agent is for and who owns it', async () => {
    listTasks.mockResolvedValue([])
    listSessions.mockResolvedValue([])
    renderPage()
    expect(screen.getByRole('heading', { level: 1, name: 'Hal' })).toBeTruthy()
    expect(screen.getByText('A tech advisor and contributor for Jonathan.')).toBeTruthy()
    // The owner is a chip with their name; the email is only its tooltip.
    expect(screen.getByText('Jonathan Jackson').closest('[title]')?.getAttribute('title')).toBe('jj@example.com')
    await waitFor(() => expect(screen.getByText('Nothing from Hal is waiting on you.')).toBeTruthy())
    expect(screen.getByText(/No sessions with Hal yet/)).toBeTruthy()
  })

  it('lists the agent’s recent sessions and what waits on you, with the same query as the rail', async () => {
    // The number is the rail's own count (the outlet's `waiting`); the rows are
    // the first few of that list, pinned to the agent's workspace.
    waiting.current = 7
    listTasks.mockResolvedValue([{ key: 'T7', title: 'Approve the deploy', workspace: 'dimagi' }])
    listSessions.mockResolvedValue([
      { id: 's1', workspace: 'dimagi', title: 'Fix the agents page', last_activity_at: now, agent_slug: 'hal' },
    ])
    renderPage()
    await waitFor(() => expect(screen.getByRole('link', { name: 'Approve the deploy' })).toBeTruthy())
    expect(listTasks).toHaveBeenCalledWith({ agent: 'hal', waiting: 'me', limit: 5 }, 'dimagi')
    expect(screen.getByRole('region', { name: 'Waiting on you' }).querySelector('h2')?.textContent).toBe('Waiting on you7')
    // An absolute link to the agent's Tasks tab, at "Waiting on you" — not a
    // path relative to /overview, which landed on /overview/tasks.
    expect(screen.getByRole('link', { name: 'Open in Tasks →' }).getAttribute('href'))
      .toBe('/w/dimagi/agents/hal/tasks?tab=waiting')
    expect(listSessions).toHaveBeenCalledWith('all', { workspace: 'dimagi', agent: 'hal', limit: 5 })
    expect(screen.getByRole('link', { name: 'Approve the deploy' }).getAttribute('href')).toBe('/w/dimagi/tasks/T7')
    expect(screen.getByRole('link', { name: 'Fix the agents page' }).getAttribute('href')).toBe('/w/dimagi/sessions/s1')
  })

  it('Ask Hal starts a session with the words as its first message, then opens it', async () => {
    listTasks.mockResolvedValue([])
    listSessions.mockResolvedValue([])
    createSession.mockResolvedValue({ id: 'new1', workspace: 'dimagi' })
    sendMessage.mockResolvedValue({})
    renderPage()
    fireEvent.change(screen.getByLabelText('Ask Hal'), { target: { value: 'Review my open PRs' } })
    fireEvent.click(screen.getByRole('button', { name: 'Ask Hal' }))
    await waitFor(() => expect(screen.getByTestId('where').textContent).toBe('/w/dimagi/sessions/new1'))
    expect(createSession).toHaveBeenCalledWith({ agentSlug: 'hal', workspace: 'dimagi', title: 'Review my open PRs' })
    expect(sendMessage).toHaveBeenCalledWith('new1', 'Review my open PRs')
  })

  it('when the message does not send, says so and links to the session it made', async () => {
    listTasks.mockResolvedValue([])
    listSessions.mockResolvedValue([])
    createSession.mockResolvedValue({ id: 'new2', workspace: 'dimagi' })
    sendMessage.mockRejectedValue(new Error('runner offline'))
    renderPage()
    fireEvent.change(screen.getByLabelText('Ask Hal'), { target: { value: 'Hello' } })
    fireEvent.click(screen.getByRole('button', { name: 'Ask Hal' }))
    await waitFor(() => expect(screen.getByRole('alert').textContent).toContain('runner offline'))
    expect(screen.getByRole('link', { name: 'Open the session' }).getAttribute('href')).toBe('/w/dimagi/sessions/new2')
  })

  it('?ask=1 focuses the box and drops the param', async () => {
    listTasks.mockResolvedValue([])
    listSessions.mockResolvedValue([])
    renderPage('/w/dimagi/agents/hal/overview?ask=1')
    expect(document.activeElement).toBe(screen.getByLabelText('Ask Hal'))
    await waitFor(() => expect(screen.getByTestId('where').textContent).toBe('/w/dimagi/agents/hal/overview'))
  })
})

// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'

const listAgentRoster = vi.hoisted(() => vi.fn())
const role = vi.hoisted(() => ({ current: 'member' }))
vi.mock('@/api/agents', () => ({ listAgentRoster }))
vi.mock('@/workspace/WorkspaceProvider', () => ({
  useWorkspaceRole: () => role.current,
  useActiveWorkspace: () => 'dimagi',
  useWorkspaceList: () => [{ slug: 'dimagi', display_name: 'Dimagi', role: role.current }],
}))

const { AgentsPage } = await import('./AgentsPage')

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  role.current = 'member'
})

function agent(over: Record<string, unknown> = {}) {
  return {
    slug: 'hal', name: 'Hal', description: 'A tech advisor.', workspace: 'dimagi', avatar_url: '', email: '',
    owner_email: null, turn_mode: 'manual', url: '/w/dimagi/agents/hal', last_turn_at: null, last_turn_status: '',
    turns_7d: 0, failed_7d: 0, open_tasks: 0, waiting_on_you: 0, active_projects: 0,
    ...over,
  }
}

function show() {
  return render(
    <MemoryRouter initialEntries={['/w/dimagi/agents']}>
      <Routes><Route path="/w/:workspace/agents" element={<AgentsPage />} /></Routes>
    </MemoryRouter>,
  )
}

describe('AgentsPage', () => {
  it('each row has an Ask that opens the agent’s Overview with the box focused', async () => {
    listAgentRoster.mockResolvedValue([agent()])
    show()
    const ask = await screen.findByRole('link', { name: 'Ask Hal' })
    expect(ask.getAttribute('href')).toBe('/w/dimagi/agents/hal/overview?ask=1')
  })

  it('the filter box narrows the list by name, description or owner', async () => {
    listAgentRoster.mockResolvedValue([
      agent(),
      agent({ slug: 'eva', name: 'Eva', description: 'Chief of staff.', url: '/w/dimagi/agents/eva', owner_email: 'jo@x.org' }),
    ])
    show()
    const box = await screen.findByRole('searchbox', { name: 'Filter agents' })
    fireEvent.change(box, { target: { value: 'staff' } })
    expect(screen.queryByRole('link', { name: 'Ask Hal' })).toBeNull()
    expect(screen.getByRole('link', { name: 'Ask Eva' })).toBeTruthy()
    fireEvent.change(box, { target: { value: 'nobody' } })
    expect(screen.getByText(/No agents match/)).toBeTruthy()
  })

  it('About is two lines with the whole description on hover; none says so', async () => {
    const long = 'Hal is a tech advisor. '.repeat(20).trim()
    listAgentRoster.mockResolvedValue([agent({ description: long }), agent({ slug: 'bo', name: 'Bo', description: '', url: '/w/dimagi/agents/bo' })])
    show()
    const about = (await screen.findAllByTitle(long)).find((el) => el.className.includes('line-clamp-2'))
    expect(about).toBeTruthy()
    expect(screen.getByText('No description yet')).toBeTruthy()
  })

  it('a member sees when an agent last ran, not that it failed', async () => {
    listAgentRoster.mockResolvedValue([agent({ last_turn_at: new Date().toISOString(), last_turn_status: 'failed', failed_7d: 3 })])
    show()
    await screen.findByRole('link', { name: 'Ask Hal' })
    expect(screen.queryByText(/failed/)).toBeNull()
    expect(screen.queryByRole('columnheader', { name: /Failed/ })).toBeNull()
  })

  it('an operator sees the failure and the week’s counts', async () => {
    role.current = 'admin'
    listAgentRoster.mockResolvedValue([agent({ last_turn_at: new Date().toISOString(), last_turn_status: 'failed', failed_7d: 3 })])
    show()
    await screen.findByRole('link', { name: 'Ask Hal' })
    expect(screen.getAllByText(/· failed/).length).toBeGreaterThan(0)
    const table = screen.getByRole('table')
    expect(within(table).getByRole('columnheader', { name: /Failed/ })).toBeTruthy()
    expect(within(table).getByText('3')).toBeTruthy()
  })
})

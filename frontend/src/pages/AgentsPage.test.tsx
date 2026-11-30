// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'

const listAgentRoster = vi.hoisted(() => vi.fn())
vi.mock('@/api/agents', () => ({ listAgentRoster }))
vi.mock('@/workspace/WorkspaceProvider', () => ({
  useWorkspaceRole: () => 'member',
  useActiveWorkspace: () => 'dimagi',
  useWorkspaceList: () => [{ slug: 'dimagi', display_name: 'Dimagi' }],
}))

const { AgentsPage } = await import('./AgentsPage')

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('AgentsPage', () => {
  it('each row has an Ask that opens the agent’s Overview with the box focused', async () => {
    listAgentRoster.mockResolvedValue([{
      slug: 'hal', name: 'Hal', description: 'A tech advisor.', workspace: 'dimagi', avatar_url: '', email: '',
      owner_email: null, turn_mode: 'manual', url: '/w/dimagi/agents/hal', last_turn_at: null, last_turn_status: '',
      turns_7d: 0, failed_7d: 0, open_tasks: 0, waiting_tasks: 0, active_projects: 0,
    }])
    render(
      <MemoryRouter initialEntries={['/w/dimagi/agents']}>
        <Routes><Route path="/w/:workspace/agents" element={<AgentsPage />} /></Routes>
      </MemoryRouter>,
    )
    const ask = await screen.findByRole('link', { name: 'Ask Hal' })
    expect(ask.getAttribute('href')).toBe('/w/dimagi/agents/hal/overview?ask=1')
  })
})

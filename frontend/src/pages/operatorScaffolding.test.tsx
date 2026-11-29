// @vitest-environment jsdom
// Operator scaffolding is shown by role (canopy-web#2991 §4): someone who runs the
// workspace (admin and up) sees the machinery, a member (editor, viewer) sees the work.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'

const m = vi.hoisted(() => ({ role: { current: 'editor' as string } }))
vi.mock('@/workspace/WorkspaceProvider', async (orig) => ({
  ...(await orig<typeof import('@/workspace/WorkspaceProvider')>()),
  useWorkspaceRole: () => m.role.current,
  useWorkspaceList: () => [{ slug: 'connect', role: m.role.current }, { slug: 'dimagi', role: m.role.current }],
}))
vi.mock('@/api/agents', async (orig) => ({
  ...(await orig<typeof import('@/api/agents')>()),
  listAgentRoster: vi.fn(async () => [{
    slug: 'hal', name: 'Hal', url: '/w/dimagi/agents/hal', description: 'Tech advisor', avatar_url: '',
    last_turn_at: null, last_turn_status: '', turns_7d: 4, failed_7d: 1, open_tasks: 2,
    waiting_on_you: 0, active_projects: 1, turn_mode: 'manual', owner_email: null,
  }]),
}))

const { AgentsPage } = await import('./AgentsPage')

afterEach(cleanup)

function agents() {
  render(
    <MemoryRouter initialEntries={['/w/dimagi/agents']}>
      <Routes><Route path="/w/:workspace/agents" element={<AgentsPage />} /></Routes>
    </MemoryRouter>,
  )
}

describe('Agents', () => {
  it('shows fleet-health columns to an operator', async () => {
    m.role.current = 'owner'
    agents()
    await screen.findByText('Hal')
    for (const h of ['Runs (7 days)', 'Failed', 'Approval mode']) expect(screen.getByRole('columnheader', { name: h })).toBeTruthy()
  })

  it('leaves them off a member\'s table', async () => {
    m.role.current = 'editor'
    agents()
    await screen.findByText('Hal')
    for (const h of ['Runs (7 days)', 'Failed', 'Approval mode']) expect(screen.queryByRole('columnheader', { name: h })).toBeNull()
    expect(screen.getByRole('columnheader', { name: 'Owner' })).toBeTruthy()
  })
})

describe('Agent rail', () => {
  const agent = { slug: 'hal', name: 'Hal', email: '', avatar_url: '', workspace: 'dimagi', is_admin: false, definition: null }

  async function rail(path = '/w/dimagi/agents/hal/projects') {
    const { AgentLeftNav } = await import('@/components/agents/AgentLeftNav')
    render(
      <MemoryRouter initialEntries={[path]}>
        <AgentLeftNav agent={agent as never} />
      </MemoryRouter>,
    )
  }

  it('keeps Triggers, Capabilities and Settings in the rail for an operator', async () => {
    m.role.current = 'admin'
    await rail()
    for (const t of ['Triggers', 'Capabilities', 'Settings']) expect(screen.getByText(t)).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Details' })).toBeNull()
  })

  it('puts them behind Details for a member', async () => {
    m.role.current = 'editor'
    await rail()
    expect(screen.queryByText('Triggers')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Details' }))
    for (const t of ['Triggers', 'Capabilities', 'Settings']) expect(screen.getByText(t)).toBeTruthy()
  })

  it('shows them to a member who deep-links to one', async () => {
    m.role.current = 'editor'
    await rail('/w/dimagi/agents/hal/settings/security')
    expect(screen.getByText('Settings')).toBeTruthy()
    expect(screen.queryByRole('button', { name: 'Details' })).toBeNull()
  })
})

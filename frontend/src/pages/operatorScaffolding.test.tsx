// @vitest-environment jsdom
// Operator scaffolding is shown by role: someone who runs the
// workspace (admin and up) sees the machinery, a member (editor, viewer) sees the work.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, screen } from '@testing-library/react'
import { makeWorkspace } from '@/testing/factories'
import { renderApp } from '@/testing/render'
import type * as AgentsApi from '@/api/agents'
import { partial } from '@/testing/partial'

const m = { role: { current: 'editor' as string } }
vi.mock(import('@/api/agents'), async (orig) => ({
  ...(await orig()),
  listAgentRoster: vi.fn<typeof AgentsApi.listAgentRoster>(async () => partial([{
    slug: 'hal', name: 'Hal', url: '/w/dimagi/agents/hal', description: 'Tech advisor', avatar_url: '',
    last_turn_at: null, last_turn_status: '', turns_7d: 4, failed_7d: 1, open_tasks: 2,
    waiting_on_you: 0, active_projects: 1, turn_mode: 'manual', owner_email: null,
  }])),
}))

const { AgentsPage } = await import('./AgentsPage')

/** The caller, holding `m.role.current` in both of their workspaces, on a `dimagi` page. */
const inWorkspaces = () => ({
  workspaces: ['connect', 'dimagi'].map((slug) => makeWorkspace({ slug, role: m.role.current })),
  active: 'dimagi',
})

afterEach(cleanup)

function agents() {
  renderApp(<AgentsPage />, { at: '/w/dimagi/agents', path: '/w/:workspace/agents', ...inWorkspaces() })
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
    renderApp(<AgentLeftNav agent={agent as never} />, { at: path, ...inWorkspaces() })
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

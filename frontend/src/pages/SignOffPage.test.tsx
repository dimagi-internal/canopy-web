// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { leavePage } from '@/lib/leavePage'
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react'
import { renderWithRouter } from '@/testing/render'

import type { SignOffOut } from '@/api/signOffs'
import type * as SignOffsApi from '@/api/signOffs'

vi.mock('@/lib/leavePage')

const getSignOff = vi.fn<typeof SignOffsApi.getSignOff>()
const decideSignOff = vi.fn<typeof SignOffsApi.decideSignOff>()

vi.mock(import('@/api/signOffs'), () => ({ getSignOff, decideSignOff }))

const { SignOffPage } = await import('./SignOffPage')

const ROW: SignOffOut = {
  id: 'so_1',
  site: 'connect-labs',
  workspace: 'connect',
  subject: 'ace@dimagi-ai.com',
  action_key: 'labs.mcp_token.full',
  action_title: 'Create a full-access labs MCP token',
  action_detail: '',
  approvers: 'agent_admins',
  agent_slug: 'ace',
  agent_name: 'ACE',
  state: 'open',
  created_at: '2026-10-27T12:00:00Z',
  expires_at: '2026-10-28T12:00:00Z',
}

function renderPage() {
  return renderWithRouter(<SignOffPage />, { at: '/w/connect/sign-offs/so_1', path: '/w/:workspace/sign-offs/:signOffId' })
}

describe('SignOffPage', () => {
  afterEach(() => {
    cleanup()
    vi.clearAllMocks()
  })

  it('names the site, the action and the agent it is for', async () => {
    getSignOff.mockResolvedValue(ROW)
    renderPage()
    expect((await screen.findByTestId('sign-off-title')).textContent).toContain('Create a full-access labs MCP token')
    expect((screen.getByTestId('sign-off-for')).textContent).toContain('ACE, an agent you own or administer')
  })

  it('approving sends the browser back to the site', async () => {
    getSignOff.mockResolvedValue(ROW)
    decideSignOff.mockResolvedValue({ ...ROW, state: 'approved', redirect_url: 'https://labs.example.org/back?sign_off=x' })
    const assign = vi.mocked(leavePage)
    assign.mockClear()
    renderPage()
    fireEvent.click(await screen.findByRole('button', { name: 'Approve' }))
    await waitFor(() => expect(assign).toHaveBeenCalledWith('https://labs.example.org/back?sign_off=x'))
    expect(decideSignOff).toHaveBeenCalledWith('so_1', true)
  })

  it('an expired request offers no buttons', async () => {
    getSignOff.mockResolvedValue({ ...ROW, state: 'expired' })
    renderPage()
    expect((await screen.findByTestId('sign-off-state')).textContent).toContain('expired')
    expect(screen.queryByRole('button', { name: 'Approve' })).toBeNull()
  })
})

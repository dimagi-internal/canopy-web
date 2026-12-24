// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react'

import type { BetaRequestOut } from '@/api/betaRequests'
import { ApiError } from '@/api/problem'
import { makeWorkspace } from '@/testing/factories'
import { renderApp } from '@/testing/render'
import type * as BetaRequestsApi from '@/api/betaRequests'

const getBetaRequest = vi.fn<typeof BetaRequestsApi.getBetaRequest>()
const inviteBetaRequest = vi.fn<typeof BetaRequestsApi.inviteBetaRequest>()
const declineBetaRequest = vi.fn<typeof BetaRequestsApi.declineBetaRequest>()

vi.mock(import('@/api/betaRequests'), () => ({
  getBetaRequest, inviteBetaRequest, declineBetaRequest, listBetaRequests: vi.fn<typeof BetaRequestsApi.listBetaRequests>(),
}))

const { BetaRequestPage } = await import('./BetaRequestsPage')

function request(over: Partial<BetaRequestOut> = {}): BetaRequestOut {
  return {
    id: 3, email: 'mhayto@dimagi.com', reason: 'Test for SureAdhere!', created_at: '2026-10-07T10:00:00Z',
    status: 'pending', workspace: null, workspace_name: null, role: '', decided_by: null,
    decided_at: null, email_status: null, ...over,
  }
}

function renderPage() {
  return renderApp(<BetaRequestPage />, {
    at: '/beta-requests/3', path: '/beta-requests/:requestId',
    workspaces: [
      makeWorkspace({ slug: 'acme', display_name: 'Acme', role: 'viewer' }),
      makeWorkspace({ slug: 'partners', display_name: 'Partners', role: 'owner' }),
    ],
    active: 'acme',
  })
}

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('BetaRequestPage', () => {
  it('offers only workspaces you can invite into, and invites there', async () => {
    getBetaRequest.mockResolvedValue(request())
    inviteBetaRequest.mockResolvedValue(request({
      status: 'invited', workspace: 'partners', workspace_name: 'Partners', role: 'editor', email_status: 'sent',
    }))
    renderPage()
    expect(await screen.findByText('Test for SureAdhere!')).toBeTruthy()

    const ws = screen.getByLabelText('Invite them to') as HTMLSelectElement
    expect(Array.from(ws.options).map((o) => o.value)).toEqual(['partners'])
    fireEvent.change(screen.getByLabelText('as'), { target: { value: 'editor' } })
    fireEvent.click(screen.getByRole('button', { name: 'Approve and invite' }))

    await waitFor(() => expect(inviteBetaRequest).toHaveBeenCalledWith(3, 'partners', 'editor'))
    expect(await screen.findByText(/Invited to Partners as editor/)).toBeTruthy()
    expect(screen.getByText(/emailed the invite link/)).toBeTruthy()
  })

  it('tells a non-reviewer whose requests these are', async () => {
    getBetaRequest.mockRejectedValue(new ApiError(404, 'not found'))
    renderPage()
    expect(await screen.findByText(/answered by the person they are emailed to/)).toBeTruthy()
  })
})

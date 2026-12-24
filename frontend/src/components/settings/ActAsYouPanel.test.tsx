// @vitest-environment jsdom
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

const list = vi.fn<typeof HostGrantsApi.listMyHostGrants>()
const stop = vi.fn<typeof HostGrantsApi.stopMyHostGrant>()
vi.mock(import('@/api/hostGrants'), () => ({
  listMyHostGrants: (...a) => list(...a),
  stopMyHostGrant: (...a) => stop(...a),
}))

const listCanopy = vi.fn<typeof ActAsApi.listMyActAsRequests>()
const stopCanopy = vi.fn<typeof ActAsApi.stopActAsRequest>()
vi.mock(import('@/api/actAs'), () => ({
  listMyActAsRequests: (...a) => listCanopy(...a),
  stopActAsRequest: (...a) => stopCanopy(...a),
}))

import { renderWithRouter } from '@/testing/render'
import { ActAsYouPanel } from './ActAsYouPanel'
import type * as HostGrantsApi from '@/api/hostGrants'
import type * as ActAsApi from '@/api/actAs'
import { partial } from '@/testing/partial'

function renderPanel() {
  return renderWithRouter(<ActAsYouPanel />)
}

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

const ROW = {
  id: 7, site: 'connect-labs', agent: 'ace', agent_name: 'ACE', scope: 'marketplace:read',
  granted_at: '2026-10-26T15:12:00Z', expires_at: '2026-10-26T15:42:00Z',
}

describe('ActAsYouPanel', () => {
  it('lists live permissions and stops one', async () => {
    list.mockResolvedValueOnce(partial([ROW])).mockResolvedValueOnce([])
    listCanopy.mockResolvedValue([])
    stop.mockResolvedValue(true)
    renderPanel()
    expect(await screen.findByText('connect-labs')).toBeTruthy()
    expect(screen.getByText('ACE')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Stop' }))
    await waitFor(() => expect(stop).toHaveBeenCalledWith(7))
    expect(await screen.findByText(/No agent can act as you/)).toBeTruthy()
  })

  it('lists agents acting as you on canopy beside the sites, and stops one', async () => {
    list.mockResolvedValue([])
    listCanopy
      .mockResolvedValueOnce(partial([
        {
          id: 'g1', status: 'approved', scope: 'write', requested_scope: 'either', agent: 'hal',
          agent_name: 'Hal', person: 'jj@dimagi.com', reason: 'Tidy my board', turn_id: 't1',
          session_url: '', expires_at: '2026-10-26T15:42:00Z',
        },
      ]))
      .mockResolvedValueOnce([])
    stopCanopy.mockResolvedValue(partial({}))
    renderPanel()
    expect(await screen.findByText('Hal')).toBeTruthy()
    expect(screen.getByText('Tidy my board')).toBeTruthy()
    expect(screen.getByText('read + write')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Stop' }))
    await waitFor(() => expect(stopCanopy).toHaveBeenCalledWith('g1'))
    expect(await screen.findByText(/No agent is asking or able/)).toBeTruthy()
  })

  it('says what a bound permission may do, instead of read + write', async () => {
    list.mockResolvedValue([])
    listCanopy.mockResolvedValue(partial([
      {
        id: 'g2', status: 'approved', scope: 'write', requested_scope: 'write', agent: 'ace',
        agent_name: 'ACE', person: 'jj@dimagi.com', reason: 'Store my IHME account', turn_id: 't2',
        session_url: '', expires_at: '2026-10-26T15:42:00Z',
        bound_summary: "add new credentials IHME_GBD_EMAIL to ace's vault (cannot change existing ones)",
      },
    ]))
    renderPanel()
    expect((await screen.findByTestId('act-as-bound')).textContent).toBe(
      "only this: add new credentials IHME_GBD_EMAIL to ace's vault (cannot change existing ones)",
    )
    expect(screen.queryByText('read + write')).toBeNull()
  })
})

// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, within } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'

import { ApiError } from '@/api/problem'
import type * as WorkspacesApi from '@/api/workspaces'
import { getWorkspaceUsage, type UsageSummaryOut } from '@/api/workspaces'
import { dollars, WorkspaceUsagePage } from './WorkspaceUsagePage'

vi.mock(import('@/api/workspaces'), async (orig) => ({ ...(await orig()), getWorkspaceUsage: vi.fn<typeof WorkspacesApi.getWorkspaceUsage>() }))

const counts = {
  messages: 3, input_tokens: 10, output_tokens: 2000, cache_read_tokens: 0, cache_creation_tokens: 0, cache_1h_tokens: 0,
  web_searches: 0, list_price_microusd: 1_250_000, unpriced_messages: 0,
}
const group = (over: object) => ({ ...counts, key: 'k', label: 'k', kind: 'person', site: '', last_day: '2026-12-20', ...over })
const usage = (group_by: string, groups: object[]) => ({
  since: '2026-12-20', until: '2026-12-20', group_by, totals: { ...counts, turns: 2, updated_at: null },
  days: [{ ...counts, day: '2026-12-20' }], groups,
}) as unknown as UsageSummaryOut

const show = () => render(
  <MemoryRouter initialEntries={['/w/games/usage']}>
    <Routes><Route path="/w/:workspace/usage" element={<WorkspaceUsagePage />} /></Routes>
  </MemoryRouter>)

beforeEach(() => { vi.mocked(getWorkspaceUsage).mockReset() })
afterEach(cleanup)

it('shows who spent what, and the site a visitor came from', async () => {
  vi.mocked(getWorkspaceUsage).mockImplementation(async (_slug, { groupBy }) => groupBy === 'agent'
    ? usage('agent', [group({ kind: 'agent', key: 'maker', label: 'maker' })])
    : usage('person', [
      group({ kind: 'visitor', site: 'game-site', key: 'acct:1', label: 'Account 1' }),
      group({ kind: 'visitor', site: 'game-site', key: '', label: '', unpriced_messages: 3 }),
    ]))
  show()
  const table = await screen.findByTestId('usage-groups')
  const first = within(table).getByText('Account 1').closest('tr')!
  expect(first.textContent).toContain('game-site')
  expect(first.textContent).toContain('$1.25')
  expect(within(table).getByText('Someone the site had erased').closest('tr')?.textContent).toContain('No price')

  fireEvent.click(screen.getByText('Agent'))
  expect(await screen.findByText('maker')).toBeTruthy()
})

it('tells someone who is not an admin whose page it is', async () => {
  vi.mocked(getWorkspaceUsage).mockRejectedValue(new ApiError(403, 'forbidden'))
  show()
  expect(await screen.findByTestId('health-forbidden')).toBeTruthy()
})

it('never shows a small amount as nothing', () => {
  expect([dollars(0), dollars(400), dollars(1_250_000)]).toEqual(['$0.00', '<$0.01', '$1.25'])
})

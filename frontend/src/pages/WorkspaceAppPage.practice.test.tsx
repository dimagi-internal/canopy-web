// @vitest-environment jsdom
// Practice mode on an app's own page: opened from the header, said on the page, started empty, and left. The frame is
// stood in for (its own tests cover it): what matters here is the practice, params and vault the page hands it.
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter, Route, Routes, useLocation } from 'react-router-dom'
import { afterEach, beforeEach, expect, it, vi } from 'vitest'
import type * as AppsApi from '@/api/workspaceApps'

const api = vi.hoisted(() => ({
  getInstalledApp: vi.fn<typeof AppsApi.getInstalledApp>(), startPractice: vi.fn<typeof AppsApi.startPractice>(),
  endPractice: vi.fn<typeof AppsApi.endPractice>(),
}))
const drawn = vi.hoisted(() => vi.fn())
vi.mock(import('@/api/workspaceApps'), async (orig) => ({ ...(await orig()), ...api }))
vi.mock('@/workspaceApps/AppFrame', () => ({ AppFrame: (p: unknown) => { drawn(p); return <div data-testid="frame" /> } }))
vi.mock('@/auth/AuthProvider', () => ({ useAuth: () => ({ user: { user_id: 1, email: 'me@example.org' } }) }))
vi.mock('@/lib/scopedLinks', () => ({ useScopedPath: () => (p: string) => `/w/team${p}` }))
vi.mock('@/workspace/WorkspaceProvider', () => ({ useWorkspaceList: () => [] }))
vi.mock('@/widget/assistant', () => ({ useInlineLauncher: () => undefined }))
vi.mock('@/widget/CanopyAIButton', () => ({ CanopyAIButton: () => null }))
vi.mock('@/components/AppLayout/accountMenuStore', () => ({ useAccountMenu: () => null, refreshAccountMenu: async () => undefined, setAccountMenu: () => undefined }))
vi.mock('@/workspaceApps/SetupList', () => ({ SetupList: () => null }))

import WorkspaceAppPage from './WorkspaceAppPage'
import { partial } from '@/testing/partial'

const APP = {
  key: 'ledger', name: 'Ledger', enabled: true, live_version: 1, my_roles: ['member'], may_maintain: false, may_practice: true, needs_key: false,
  pages: [{ slug: 'home', title: 'Home', audience: 'member', nav: true, kind: 'jsx' }, { slug: 'all', title: 'All', audience: 'member', nav: true, kind: 'jsx' }],
  data_model: { note: { fields: {} } }, settings: {}, draft: null, practice: null, samples: null, page_records: null,
}
const practising = (id: number, empty: boolean) => ({ ...APP, practice: { id, empty, ends_at: '' }, samples: {}, page_records: {} })
function Where() { const l = useLocation(); return <p data-testid="at">{l.pathname + l.search + l.hash}</p> }
const at = () => screen.getByTestId('at').textContent
const open = (url: string) => render(<MemoryRouter initialEntries={[url]}><Where /><Routes>
  <Route path="/w/:workspace/apps/:appKey/:page?" element={<WorkspaceAppPage />} /></Routes></MemoryRouter>)
const frame = () => drawn.mock.lastCall![0] as Record<string, unknown>

beforeEach(() => {
  vi.clearAllMocks()
  api.getInstalledApp.mockImplementation(async (_w, _k, copy) => partial(copy && 'practice' in copy ? practising(copy.practice, copy.practice === 6) : APP))
  api.endPractice.mockResolvedValue(undefined)
})
afterEach(cleanup)

it('opens from the header on made-up data, says so, restarts empty, and is deleted on leaving', async () => {
  api.startPractice.mockResolvedValueOnce(5).mockResolvedValueOnce(6)
  open('/w/team/apps/ledger/home?view=mine')
  await screen.findByTestId('frame')
  expect(frame()).toMatchObject({ app: { practice: null }, params: { view: 'mine' } })
  expect(screen.queryByTestId('test-copy-banner')).toBeNull()

  fireEvent.click(screen.getByTestId('app-practice'))
  expect((await screen.findByTestId('test-copy-banner')).textContent).toMatch(/PRACTICE.*made-up data.*Nothing you do/)
  expect(at()).toBe('/w/team/apps/ledger/home?practice=5')
  expect(frame()).toMatchObject({ app: { practice: { id: 5 } }, params: {} })
  expect(screen.queryByTestId('app-practice')).toBeNull()
  expect(screen.getByRole('link', { name: 'All' }).getAttribute('href')).toBe('/w/team/apps/ledger/all?practice=5')

  fireEvent.click(screen.getByTestId('practice-restart'))
  await waitFor(() => expect(at()).toBe('/w/team/apps/ledger/home?practice=6'))
  expect(api.startPractice).toHaveBeenLastCalledWith('team', 'ledger', true)
  await screen.findByText('Use the made-up data')

  fireEvent.click(screen.getByTestId('practice-leave'))
  await waitFor(() => expect(at()).toBe('/w/team/apps/ledger'))
  expect(api.endPractice).toHaveBeenCalledWith('team', 'ledger', 6)
  await waitFor(() => expect(frame()).toMatchObject({ app: { practice: null } }))
})

it('a practice that ended says so and leads back to the live app', async () => {
  api.getInstalledApp.mockRejectedValueOnce(new Error('that practice has ended: start it again'))
  open('/w/team/apps/ledger/home?practice=9')
  expect(await screen.findByText(/that practice has ended/)).toBeTruthy()
  fireEvent.click(screen.getByText('Open the live app'))
  await screen.findByTestId('frame')
  expect(frame()).toMatchObject({ app: { practice: null } })
})

it('an app that declares nothing made up offers no practice', async () => {
  api.getInstalledApp.mockResolvedValue(partial({ ...APP, may_practice: false }))
  open('/w/team/apps/ledger')
  await screen.findByTestId('frame')
  expect(screen.queryByTestId('app-practice')).toBeNull()
})

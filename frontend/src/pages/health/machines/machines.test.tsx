// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import type { MachineDetailOut, MachineOut, MachineTurnOut } from '@/api/machines'
import { MachinePage } from './MachinePage'
import { MachinesPage } from './MachinesPage'
import { chartPoints, lanes, machineState, memoryTop, rangeOf, recorded, size } from './machineWords'
import type * as HarnessApi from '@/api/harness'
import type * as MachinesApi from '@/api/machines'
import type * as WorkspaceAppsApi from '@/api/workspaceApps'
import { partial } from '@/testing/partial'

const api = vi.hoisted(() => ({ listMachines: vi.fn<typeof MachinesApi.listMachines>(), getMachine: vi.fn<typeof MachinesApi.getMachine>() }))
vi.mock(import('@/api/machines'), () => api)
const apps = vi.hoisted(() => ({ listInstalledApps: vi.fn<typeof WorkspaceAppsApi.listInstalledApps>() }))
vi.mock(import('@/api/workspaceApps'), () => apps)
const harness = vi.hoisted(() => ({ getSoleHoldings: vi.fn<typeof HarnessApi.getSoleHoldings>() }))
vi.mock(import('@/api/harness'), () => harness)
beforeEach(() => {
  apps.listInstalledApps.mockResolvedValue([])
  harness.getSoleHoldings.mockReset().mockResolvedValue({ holdings: [], hidden: 0 })
})
afterEach(() => cleanup())

const T0 = Date.parse('2026-12-22T10:00:00Z')
const iso = (min: number) => new Date(T0 + min * 60_000).toISOString()
const point = (min: number, extra = {}) => ({
  at: iso(min), mem_total_mb: 15360, mem_used_mb: 6144, mem_available_min_mb: 9000, turns_mb: 2048, swap_used_mb: 0,
  cpu_pct: 40, cpu_wait_pct: 2, memory_wait_pct: 0, io_wait_pct: 1, disk_free_mb: 50000, disk_total_mb: 97000,
  oom_kills: 0, turns: 2, turn_cap: 10, blocked_minutes: 0, ...extra,
})
const machine = (extra: Partial<MachineOut> = {}): MachineOut => ({
  key: 'i-1', state: 'running', name: 'fleet · machine 07fce6', cpus: 4, not_claiming: [], low_disk: '', turns: 2, oom_kills: 0, lowest_available_mb: 9000,
  recorded_minutes: 59, expected_minutes: 60, first_sample_at: iso(0), now: point(59), points: [point(0), point(1)], disk_largest: [],
  runners: [{ id: 'r1', name: 'box', workspace: 'dimagi', status: 'online', paused: false, last_heartbeat_at: iso(59) }],
  ...extra,
})
const turn = (id: string, extra: Partial<MachineTurnOut> = {}): MachineTurnOut => ({
  id, agent: 'ada', runner_id: 'r1', status: 'done', origin: 'manual', started_at: iso(0), finished_at: iso(20),
  session_id: 's1', session_workspace: 'dimagi', title: 'The weekly review', content_hidden: false,
  memory_use: { peak_mb: 1800, average_mb: 1200, processes_at_peak: 35, top: [{ name: 'node', mb: 764 }],
    servers: [{ plugin: 'ace', name: 'ace-gdrive', mb: 171, calls: 2 }, { plugin: 'ace', name: 'ace-ocs', mb: 166, calls: 0 }] },
  memory: [[T0 / 1000, 900], [T0 / 1000 + 60, 1700]], ...extra,
})

const show = (path: string) => render(
  <MemoryRouter initialEntries={[path]}><Routes>
    <Route path="/w/:workspace/machines" element={<MachinesPage />} />
    <Route path="/w/:workspace/machines/:key" element={<MachinePage />} />
  </Routes></MemoryRouter>)

describe('the words', () => {
  it('says what a machine is doing', () => {
    const state = (status: string, extra = {}) => machineState(machine({ runners: [{ ...machine().runners[0], status }], ...extra })).text
    expect(state('online')).toBe('taking work')
    expect(state('online', { not_claiming: ['memory'] })).toBe('full: low on memory')
    expect(state('stale', { not_claiming: ['memory'] })).toBe('not answering')
    expect(state('online', { low_disk: 'held' })).toBe('disk nearly full: new chats go to other machines')
    expect(state('online', { low_disk: 'only' })).toBe('disk nearly full: takes new chats, no other machine can')
    expect(state('stale', { low_disk: 'held' })).toBe('not answering')
    expect(state('stale', { state: 'spare' })).toBe('spare, stopped')
    expect(state('stale', { state: 'silent' })).toBe('not answering')
    expect(state('retired')).toBe('gone')
  })
  it('says how complete the record is, and never rounds a hole away', () => {
    expect(recorded(machine({ recorded_minutes: 1439, expected_minutes: 1440 }))).toBe('99% of 24 h')
    expect(recorded(machine({ first_sample_at: null }))).toBe('nothing yet')
  })
  it('keeps a range out of bounds from the address out', () => {
    expect(rangeOf(new URLSearchParams('hours=9999&until=x'))).toEqual({ hours: 24, until: null })
  })
  it('draws swap beside what is in use, and leaves an unread fact unread', () => {
    const [a, b] = chartPoints([point(0), point(1, { mem_used_mb: null, turns_mb: 20000, swap_used_mb: 9000, disk_free_mb: null })])
    expect([a.v.mem_used_mb, a.v.swap_used_mb, b.v.mem_used_mb, b.v.swap_used_mb]).toEqual([6144, 0, null, 9000])
    expect(memoryTop([point(0)])).toBe(15360)
    expect(memoryTop([point(0, { turns_mb: 20000 })])).toBe(20000)
    expect(b.v.disk_used_mb).toBeNull()
    expect([size(900), size(1536), size(null)]).toEqual(['900 MB', '1.5 GB', '—'])
  })
  it('puts turns that overlap on rows of their own', () => {
    const rows = lanes([{ from: 5, to: 9 }, { from: 0, to: 4 }, { from: 3, to: 6 }])
    expect(rows.map((r) => r.length)).toEqual([2, 1])
  })
})

describe('the pages', () => {
  it('lists each machine, draws the ones with a history, and links on with the range', async () => {
    api.listMachines.mockResolvedValue({
      since: iso(0), until: iso(60), step_seconds: 60, keep_days: 30,
      machines: [machine(), machine({ key: 'i-2', name: 'quiet', points: [], now: null, first_sample_at: null })],
      agents: [{ agent: 'ada', turns: 3, measured: 2, median_peak_mb: 1500, p90_peak_mb: 1800, max_peak_mb: 1800 }],
      servers: { turns: 3, median_unused_mb: 650, servers: [{ plugin: 'ace', name: 'ace-gdrive', started: 3, used: 1, median_mb: 171 }] },
    })
    show('/w/dimagi/machines?hours=6')
    const link = await screen.findByRole('link', { name: 'fleet · machine 07fce6' })
    expect(link.getAttribute('href')).toBe('/w/dimagi/machines/i-1?hours=6')
    expect(api.listMachines).toHaveBeenCalledWith('dimagi', { hours: 6, until: null })
    expect(screen.getAllByRole('img')).toHaveLength(1)
    expect(screen.getByText('nothing yet')).toBeTruthy()
    expect(screen.getByTestId('machine-agents').textContent).toContain('1.8 GB')
    expect(screen.getByText(/holds 650 MB for servers it never calls/)).toBeTruthy()
    expect(screen.getByTestId('plugin-servers').textContent).toContain('aceace-gdrive31171 MB')
  })

  it('leaves deleted machines out of the table and the charts until asked', async () => {
    api.listMachines.mockResolvedValue({
      since: iso(0), until: iso(60), step_seconds: 60, keep_days: 30, agents: [],
      machines: [machine(), machine({ key: 'i-0', name: 'old one', runners: [{ ...machine().runners[0], status: 'retired' }] })],
      servers: { turns: 0, median_unused_mb: 0, servers: [] },
    })
    show('/w/dimagi/machines')
    await screen.findByRole('link', { name: 'fleet · machine 07fce6' })
    expect(screen.queryByText('old one')).toBeNull()
    expect(screen.getAllByRole('img')).toHaveLength(1)
    fireEvent.click(screen.getByRole('button', { name: 'Show 1 deleted machine' }))
    expect(screen.getByRole('link', { name: 'old one' })).toBeTruthy()
    expect(screen.getAllByRole('img')).toHaveLength(2)
    fireEvent.click(screen.getByRole('button', { name: 'Hide 1 deleted machine' }))
    expect(screen.queryByText('old one')).toBeNull()
  })

  it('links to the AWS bill only where the reader has that app', async () => {
    api.listMachines.mockResolvedValue({
      since: iso(0), until: iso(60), step_seconds: 60, keep_days: 30, agents: [], machines: [machine()],
      servers: { turns: 0, median_unused_mb: 0, servers: [] },
    })
    show('/w/connect/machines')
    await screen.findByRole('link', { name: 'fleet · machine 07fce6' })
    expect(screen.queryByRole('link', { name: 'See the AWS bill' })).toBeNull()
    cleanup()
    apps.listInstalledApps.mockResolvedValue(partial([{ key: 'aws-billing', enabled: true }]))
    show('/w/dimagi/machines')
    const link = await screen.findByRole('link', { name: 'See the AWS bill' })
    expect(link.getAttribute('href')).toBe('/w/dimagi/apps/aws-billing')
  })

  it('says which agents and sessions fill the disk, and names no private one', async () => {
    const agent = (name: string, mb: number, change: number | null) => ({ agent: name, mb, sessions_mb: mb - 1024, caches_mb: 1024, temp_mb: 512, other_mb: 0, change_mb: change })
    const session = { workspace: 'dimagi', title: 'Video render', agent: 'ada', mb: 9 * 1024, change_mb: 8 * 1024 }
    api.getMachine.mockResolvedValue({
      since: iso(0), until: iso(120), step_seconds: 60, machine: machine(), turns_cut: false, turns: [], outside_turns: [],
      disk: {
        measured_at: iso(90), compared_to: iso(0), partial: false, used_mb: 40 * 1024, shared_mb: 4 * 1024,
        other_runners_mb: 3 * 1024, rest_mb: 9 * 1024,
        agents: [agent('ada', 20 * 1024, 12 * 1024), ...Array.from({ length: 9 }, (_, i) => agent(`a${i}`, 2048, 0))],
        sessions: [{ ...session, session_id: 's1' }, { ...session, session_id: null, workspace: '', title: '', agent: '' }],
        session_count: 84, folders: [{ name: '/tmp', mb: 1024 }], step_seconds: 3600, lines: ['ada'],
        points: [{ at: iso(0), mb: [8 * 1024] }, { at: iso(60), mb: [20 * 1024] }],
      },
    })
    show('/w/dimagi/machines/i-1')
    const agents = await screen.findByTestId('disk-agents')
    expect(agents.textContent).toContain('ada20.0 GB+12.0 GB19.0 GB1.0 GB512 MB0 MB')
    expect(agents.textContent).toContain('Other runners on this machine3.0 GB')
    expect(agents.textContent).toContain('In use40.0 GB')
    expect(agents.textContent).not.toContain('a8')
    fireEvent.click(screen.getByRole('button', { name: 'Show all 10 agents' }))
    expect(agents.textContent).toContain('a8')
    expect(screen.getByRole('link', { name: 'Video render' }).getAttribute('href')).toBe('/w/dimagi/sessions/s1')
    expect(screen.getByTestId('disk-sessions').textContent).toContain('Private')
    expect(screen.getByText('Disk, by agent')).toBeTruthy()
  })

  it('opens a turn to what it held and the session it was, and names no private one', async () => {
    const d: MachineDetailOut = {
      since: iso(0), until: iso(60), step_seconds: 60, machine: machine(), turns_cut: false,
      turns: [turn('t1'), turn('t2', { session_id: null, title: '', content_hidden: true, memory_use: {}, memory: [] })],
      outside_turns: [{ name: 'python3', mb: 300 }],
    }
    api.getMachine.mockResolvedValue(d)
    show('/w/dimagi/machines/i-1')
    fireEvent.click(await screen.findByRole('button', { name: 'ada, 1.8 GB: The weekly review' }))
    const facts = screen.getByTestId('turn-facts')
    expect(facts.textContent).toContain('node 764 MB')
    expect(facts.querySelector('a')!.getAttribute('href')).toBe('/w/dimagi/sessions/s1')
    fireEvent.click(screen.getByRole('button', { name: 'ada, not measured' }))
    expect(screen.getByTestId('turn-facts').textContent).toContain('Private')
    expect(screen.getByText('python3 300 MB')).toBeTruthy()
    expect(screen.getByText(/Not measured in this range/)).toBeTruthy()
    // Anywhere on a row of the table opens its run too.
    fireEvent.click(screen.getByTestId('machine-turns').querySelector('tbody tr')!.lastElementChild!)
    expect(screen.getByTestId('turn-facts').textContent).toContain('ace-gdrive 171 MB')
    expect(screen.getByTestId('turn-facts').textContent).toContain('1 plugin server, 166 MB')
  })

  it('names what only this machine can open, asking as the first runner its reader administers', async () => {
    api.getMachine.mockResolvedValue({
      since: iso(0), until: iso(60), step_seconds: 60, turns_cut: false, turns: [], outside_turns: [],
      machine: machine({ runners: ['gone', 'r1', 'r2'].map((id, i) => (
        { ...machine().runners[0], id, name: id, status: i ? 'online' : 'retired' })) }),
    })
    harness.getSoleHoldings.mockRejectedValueOnce(new Error('404')).mockResolvedValueOnce({
      holdings: [{ agents: ['echo'], vault: '', name: 'github-token', lent: true, lent_by: 'jj@dimagi.com' }], hidden: 0 })
    show('/w/dimagi/machines/i-1')
    expect((await screen.findByTestId('sole-holdings')).textContent).toBe('echo: github-token (lent by jj@dimagi.com)')
    expect(harness.getSoleHoldings.mock.calls).toEqual([['r1'], ['r2']])
  })
})

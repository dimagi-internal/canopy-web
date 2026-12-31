// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, screen, waitFor, within } from '@testing-library/react'
import { Route, Routes } from 'react-router-dom'

import type { RunnerFleetMachineOut, RunnerFleetOut, RunnerFleetReplacementOut, RunnerLeaveOut } from '@/api/runnerFleets'
import type * as RunnerFleetsApi from '@/api/runnerFleets'
import type * as RunnerFleetTreesApi from '@/api/runnerFleetTrees'
import type * as ChatApi from '@/api/chat'
import type * as WorkspacesApi from '@/api/workspaces'
import { partial } from '@/testing/partial'

const api = {
  listRunnerFleets: vi.fn<typeof RunnerFleetsApi.listRunnerFleets>(), getRunnerFleet: vi.fn<typeof RunnerFleetsApi.getRunnerFleet>(), listFleetMachines: vi.fn<typeof RunnerFleetsApi.listFleetMachines>(), listFleetReplacements: vi.fn<typeof RunnerFleetsApi.listFleetReplacements>(), getFleetReport: vi.fn<typeof RunnerFleetsApi.getFleetReport>(), listFleetAgents: vi.fn<typeof RunnerFleetsApi.listFleetAgents>(),
  setFleetSize: vi.fn<typeof RunnerFleetsApi.setFleetSize>(), setFleetRotation: vi.fn<typeof RunnerFleetsApi.setFleetRotation>(), replaceFleetMachine: vi.fn<typeof RunnerFleetsApi.replaceFleetMachine>(), cancelFleetReplacement: vi.fn<typeof RunnerFleetsApi.cancelFleetReplacement>(), getRunnerLeave: vi.fn<typeof RunnerFleetsApi.getRunnerLeave>(),
  approveFleetRsaKey: vi.fn<typeof RunnerFleetsApi.approveFleetRsaKey>(),
  listFleetAdmins: vi.fn<typeof RunnerFleetsApi.listFleetAdmins>(), grantFleetAdmin: vi.fn<typeof RunnerFleetsApi.grantFleetAdmin>(), revokeFleetAdmin: vi.fn<typeof RunnerFleetsApi.revokeFleetAdmin>(),
}
const listMembers = vi.fn<typeof WorkspacesApi.listMembers>()
vi.mock(import('@/api/workspaces'), () => ({ listMembers }))
const closeSession = vi.fn<typeof ChatApi.closeSession>()
vi.mock(import('@/api/runnerFleets'), () => api)
const { renameRunnerFleetTree } = vi.hoisted(() => ({ renameRunnerFleetTree: vi.fn<typeof RunnerFleetTreesApi.renameRunnerFleetTree>() }))
vi.mock(import('@/api/runnerFleetTrees'), () => ({ renameRunnerFleetTree, approveRunnerFleetTreeRsaKey: vi.fn<typeof RunnerFleetTreesApi.approveRunnerFleetTreeRsaKey>() }))
vi.mock(import('@/api/chat'), () => ({ closeSession }))
const { giveAccess } = vi.hoisted(() => ({ giveAccess: vi.fn() }))
vi.mock('@/vault/operations', () => ({ giveAccess, unlockVaultKey: vi.fn() }))

const { RunnerFleetPage } = await import('./RunnerFleetPage')
const { RunnerFleetMachinePage } = await import('./RunnerFleetMachinePage')
const { renderWithRouter } = await import('@/testing/render')

const OLD = 'i-0647a7c4aaaaaaaa0'
const NEW = 'i-03be19f02aaaaaaa0'
const ago = (minutes: number) => new Date(Date.now() - minutes * 60_000).toISOString()

const fleet = (over: Partial<RunnerFleetOut> = {}) => ({
  id: 'f1', name: 'dimagi', workspace: 'dimagi', status: 'active', role_arn: '', region: '', group_name: '', min_members: 1,
  max_members: 4, member_turns: 8, rotate_after_hours: null, drain_minutes: 30, group_problem: '', account_list_id: 'c', owner_email: 'jj@dimagi.com', can_manage: true,
  members: [], trees: [], ...over,
}) as RunnerFleetOut

const machine = (over: Partial<RunnerFleetMachineOut> = {}) => ({
  instance_id: OLD, state: 'running', in_service_since: ago(13 * 60), disk_pct: 61, taking_over_from: '',
  runners: [
    { runner_id: 'r1', name: 'a', workspace: 'dimagi', live_status: 'online', open_sessions: 2 },
    { runner_id: 'r2', name: 'b', workspace: 'marshellis', live_status: 'online', open_sessions: 1 },
  ], ...over,
}) as RunnerFleetMachineOut

const replacement = (over: Partial<RunnerFleetReplacementOut> = {}) => ({
  id: 'p1', instance_id: OLD, replacement_instance_id: NEW, reason: 'asked', asked_by_email: 'jj@dimagi.com', status: 'draining',
  note: 'moving its sessions', problem: '', problems: [], created_at: ago(31), started_at: ago(31), ready_at: ago(25), ready_after_s: 360,
  moved: 18, closed: 1, stopped: 0, asking: 0, refused: 0,
  runners: [{ runner_id: 'r1', name: 'a', workspace: 'dimagi', mine: true, deadline: ago(-12), done: false, remaining: 1, moved: 18, closed: 1, refused: 1, executing: 1 },
    { runner_id: 'r2', name: 'b', workspace: 'marshellis', mine: false, deadline: ago(-12), done: false, remaining: 1, moved: 0, closed: 0, refused: 0, executing: 0 }],
  ...over,
}) as RunnerFleetReplacementOut

function show(path = '') {
  return renderWithRouter(
    <Routes>
      <Route path="/w/:workspace/settings/topology/fleets/:fleetId" element={<RunnerFleetPage />} />
      <Route path="/w/:workspace/settings/topology/fleets/:fleetId/machines/:instanceId" element={<RunnerFleetMachinePage />} />
    </Routes>,
    { at: `/w/dimagi/settings/topology/fleets/f1${path}` },
  )
}

beforeEach(() => {
  api.getRunnerFleet.mockResolvedValue(fleet())
  api.listFleetMachines.mockResolvedValue([machine(), machine({ instance_id: NEW, state: 'spare', in_service_since: null, disk_pct: null, runners: [] })])
  api.listFleetReplacements.mockResolvedValue([])
  const spread = { median: 1, p90: 2, p99: 90, most: 3 }
  api.getFleetReport.mockResolvedValue(partial({
    since: '2026-12-01T00:00:00Z', recorded_since: '2026-12-05T12:00:00Z', last_oom_at: new Date(Date.now() - 3 * 86_400_000).toISOString(),
    minutes: 100, no_room: 0.12, at_most_and_no_room: 0, spare: 0.4, stuck: 0, turns: 5, oom_kills: 2,
    late_starts: { runs: 6, own_chat_busy: 4, no_machine: 1, other: 1, longest_no_machine_s: 300,
      longest: [
        { turn_id: 'run-1', sent_at: new Date().toISOString(), waited_s: 5820, why: 'other', said: 'It waits for the move.', withheld: false },
        { turn_id: null, sent_at: null, waited_s: 300, why: 'no_machine', said: '', withheld: true },
      ] },
    added: { removed: 3, never_used: 2 }, disk: { fullest: 0.95, machines: 4, nearly_full: 1 },
    wait_seconds: spread, machines: { ...spread, fewest_allowed: 1, most_allowed: 3 },
    shapes: [{ shape: '4 processors, 16 GB', processors: 4, memory_mb: 15700, machines: spread, average: 1.4, processor_hours: 920 }],
    holds: [{ why: 'every machine is needed: without one, the processors would be too busy', share: 0.31 }],
    changes: [{ at: new Date().toISOString(), decision: 'grow', why: 'no machine had room for a heavy turn', did: ['x'], desired: 2 }],
  }))
  api.listFleetAgents.mockResolvedValue([])
  api.listFleetAdmins.mockResolvedValue([])
  listMembers.mockResolvedValue(partial([{ user_id: 9, email: 'ada@dimagi-ai.com', role: 'editor', joined_at: '' }]))
  api.replaceFleetMachine.mockResolvedValue(replacement({ status: 'waiting' }))
  api.setFleetRotation.mockImplementation((_id, body) => Promise.resolve(fleet(body)))
  api.setFleetSize.mockImplementation((_id, body) => Promise.resolve(fleet(body)))
})
afterEach(() => { cleanup(); vi.clearAllMocks() })

describe('the fleet page', () => {
  it('says when a disk is nearly full, and whether the machine still takes new chats', async () => {
    api.listFleetMachines.mockResolvedValue([machine({ disk_pct: 93, low_disk: 'held' }), machine({ instance_id: NEW, disk_pct: 98, low_disk: 'only' })])
    show()
    const row = await screen.findByTestId(`machine-${OLD}`)
    expect(row.textContent).toContain('Disk nearly full')
    expect(row.textContent).toContain('New chats go to other machines until 15% of its disk is free')
    expect(screen.getByTestId(`machine-${NEW}`).textContent).toContain('It still takes new chats')
  })

  it('replaces a used machine only after asking, and offers nothing for a spare', async () => {
    show()
    const row = await screen.findByTestId(`machine-${OLD}`)
    expect(row.textContent).toContain('13 hours')
    expect(row.textContent).toContain('dimagi 2, marshellis 1')
    expect(within(screen.getByTestId(`machine-${NEW}`)).queryByRole('button')).toBeNull()
    fireEvent.click(within(row).getByRole('button', { name: 'Replace now' }))
    expect(api.replaceFleetMachine).not.toHaveBeenCalled()
    fireEvent.click(await screen.findByRole('button', { name: 'Replace it' }))
    await waitFor(() => expect(api.replaceFleetMachine).toHaveBeenCalledWith('f1', OLD))
  })

  it('says whether the number and size of machines are right, and why it last changed', async () => {
    show()
    const report = await screen.findByTestId('fleet-report')
    expect(report.textContent).toContain('No machine had room for a heavy run12% of the time')
    expect(report.textContent).toContain('90 s for the slowest 1 in 100')
    expect(report.textContent).toContain('6: 4 behind an earlier message in the same chat, 1 with no machine free')
    expect(report.textContent).toContain('3, of which 2 never ran anything')
    expect(report.textContent).toContain('95%. 1 of 4 machines went over 80%')
    expect(report.textContent).toMatch(/Since .*2026.*, when this began to be recorded, measured each minute/)
    expect(report.textContent).toMatch(/2 programs stopped, the last 3/)
    expect(within(report).getByTestId('fleet-shapes').textContent).toContain('4 processors, 16 GB13920')
    const waits = within(within(report).getByLabelText('The longest waits')).getAllByRole('listitem').map((li) => li.textContent)
    expect(waits[0]).toMatch(/^Waited 97 min.*It waits for the move\. \(run run-1\)$/)
    expect(waits[1]).toBe('Waited 5 min: no machine was free (a run you cannot open)')
    expect(within(report).getByLabelText('Latest changes').textContent).toContain('no machine had room')
  })

  it('edits the rotation and the time limit, and an empty interval turns it off', async () => {
    api.getRunnerFleet.mockResolvedValue(fleet({ rotate_after_hours: 12 }))
    show()
    const settings = await screen.findByTestId('fleet-settings')
    expect(settings.textContent).toContain('12 hours')
    fireEvent.click(within(settings).getByRole('button', { name: 'Edit' }))
    fireEvent.change(screen.getByLabelText('Replace after, in hours'), { target: { value: '0' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    expect((await screen.findByRole('alert')).textContent).toContain('1 to 2160 hours')
    expect(api.setFleetRotation).not.toHaveBeenCalled()
    fireEvent.change(screen.getByLabelText('Replace after, in hours'), { target: { value: '' } })
    fireEvent.change(screen.getByLabelText('Time limit, in minutes'), { target: { value: '45' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(settings.textContent).toContain('Only when you ask'))
    expect(api.setFleetRotation).toHaveBeenCalledWith('f1', { rotate_after_hours: null, drain_minutes: 45 })
    expect(api.setFleetSize).not.toHaveBeenCalled()
    expect(settings.textContent).toContain('45 minutes')
  })

  it('says which organisation keeps a machine nobody needs, and why', async () => {
    api.getRunnerFleet.mockResolvedValue(fleet({
      unready: 'its runner for marshellis is not ready: needs a Claude sign-in', unready_since: ago(90) }))
    api.listFleetReplacements.mockResolvedValue([])
    show()
    const waiting = await screen.findByRole('region', { name: 'Waiting on you' })
    expect(waiting.textContent).toContain('still running')
    expect(waiting.textContent).toContain('its runner for marshellis is not ready: needs a Claude sign-in.')
  })

  it('says what waits for a person, and how past replacements went', async () => {
    api.getRunnerFleet.mockResolvedValue(fleet({ group_problem: 'its group keeps used machines' }))
    api.listFleetReplacements.mockResolvedValue([
      replacement({ problem: '1 session cannot move' }),
      replacement({ id: 'p0', instance_id: 'i-0c41d7730aaaaaaa0', reason: 'age', status: 'done', ended_at: ago(60), started_at: ago(108), stopped: 2, refused: 1, closed_looked_at: { nothing: 4, saved: 1, only_there: 0 }, problems: [{ at: ago(70), problem: 'late' }],
        sessions: [
          { session_id: 's1', outcome: 'restore_failed', why: 'restore: git status differs', ended: 'stopped', agent: 'Echo', person: 'Ann', title: 'Fix it' },
          { session_id: 's2', outcome: 'kept', why: '', ended: '', agent: '', person: '', title: '' },
        ] }),
    ])
    show()
    const waiting = await screen.findByRole('region', { name: 'Waiting on you' })
    expect(waiting.textContent).toContain('Its group keeps used machines.')
    expect(waiting.textContent).toContain('1 session cannot move.')
    const history = screen.getByTestId('fleet-history').textContent
    expect(history).toContain('Reached its age limit')
    expect(history).toContain('18 moved (2 stopped at the limit), 1 closed as finished, 1 could not move at first, 5 closed before looked at (the work of 1 saved)')
    expect(history).toContain('1 problem on the way')
    const each = screen.getByTestId('fleet-history-sessions').textContent
    expect(each).toContain('Echo session started by Ann (“Fix it”): moved, but its work did not restore (stopped at the limit) — restore: git status differs')
    expect(each).toContain('A session: moved, but its old task was left open')
  })
})

describe("the fleet page's RSA keys", () => {
  const FP = 'ABCD EFGH IJKL MNOP QRST UVWX YZ12 3456'

  it('shows nothing for a fleet whose stack made no RSA key', async () => {
    show()
    await screen.findByTestId('fleet-page')
    expect(screen.queryByTestId('fleet-rsa-keys')).toBeNull()
  })

  it("approves the fleet's waiting RSA key, and points a tree's to its own admin", async () => {
    api.getRunnerFleet.mockResolvedValue(fleet({
      has_rsa_key: true, rsa_fingerprint: FP, rsa_waiting: true,
      trees: [{ id: 't1', workspace: 'marshellis', status: 'active', has_rsa_key: true, rsa_fingerprint: 'TREE', rsa_waiting: true,
        approve_url: 'https://canopy.example/w/marshellis/runner-fleet-trees/t1', members: [] }] as unknown as RunnerFleetOut['trees'],
    }))
    api.approveFleetRsaKey.mockResolvedValue(fleet({ has_rsa_key: true, rsa_fingerprint: FP, rsa_waiting: false }))
    show()
    const keys = await screen.findByTestId('fleet-rsa-keys')
    expect(keys.textContent).toContain(FP)
    expect(within(keys).getByRole('link', { name: 'its page' }).getAttribute('href')).toContain('/runner-fleet-trees/t1')
    fireEvent.click(within(keys).getByRole('button', { name: 'Approve' }))
    await waitFor(() => expect(api.approveFleetRsaKey).toHaveBeenCalledWith('f1'))
    await waitFor(() => expect(within(screen.getByTestId('fleet-rsa-keys')).queryByRole('button')).toBeNull())
  })
})

describe("the fleet page's organisations", () => {
  it('shows what each organisation calls the fleet, and renames it for another', async () => {
    const tree = { id: 't1', workspace: 'marshellis', name: 'marshellis-fleet-1', status: 'active', members: [] }
    api.getRunnerFleet.mockResolvedValue(fleet({ trees: [tree] as unknown as RunnerFleetOut['trees'] }))
    renameRunnerFleetTree.mockResolvedValue(partial({ ...tree, name: 'marshellis-cloud' }))
    show()
    const orgs = await screen.findByTestId('fleet-organisations')
    expect(orgs.textContent).toContain('dimagi')
    expect(within(orgs).getByTestId('fleet-tree-name').textContent).toBe('marshellis-fleet-1')
    fireEvent.click(within(orgs).getByRole('button', { name: 'Rename' }))
    fireEvent.change(screen.getByLabelText('Name this organisation sees'), { target: { value: 'marshellis-cloud' } })
    api.getRunnerFleet.mockResolvedValue(fleet({ trees: [{ ...tree, name: 'marshellis-cloud' }] as unknown as RunnerFleetOut['trees'] }))
    fireEvent.click(within(orgs).getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(renameRunnerFleetTree).toHaveBeenCalledWith('t1', 'marshellis-cloud'))
    await waitFor(() => expect(within(screen.getByTestId('fleet-organisations')).getByTestId('fleet-tree-name').textContent)
      .toBe('marshellis-cloud'))
  })
})

describe("the fleet page's Agents", () => {
  const agent = (over = {}) => ({ slug: 'ada', name: 'Ada', workspace: 'dimagi', status: 'waiting', can_give: true, key: 'k1',
    tree: 'dimagi', detail: 'One approval covers every machine of the fleet, now and after replacements.', granters: [], ...over })

  it('gives an agent access through ONE machine of the fleet, and says it covers them all', async () => {
    api.listFleetAgents.mockResolvedValueOnce([agent(), agent({ slug: 'hal', name: 'Hal', status: 'ready', key: null, detail: '' }),
      agent({ slug: 'eva', name: 'Eva', status: 'needs_person', can_give: false, detail: 'You hold no copy' })])
      .mockResolvedValue([agent({ status: 'ready', key: null })])
    giveAccess.mockResolvedValue({})
    show()
    const section = await screen.findByTestId('fleet-agents')
    expect(section.textContent).toContain('one approval covers every machine, now and after replacements')
    await screen.findByTestId('fleet-agent-ada')
    expect(screen.getByTestId('fleet-agent-hal').textContent).toContain('Can open its secrets')
    expect(screen.getByTestId('fleet-agent-eva').textContent).toContain('Needs a person in its vault to confirm')
    expect(screen.queryByTestId('fleet-agent-give-eva')).toBeNull()
    expect(screen.getByTestId('fleet-agent-ada').textContent).toContain('Waiting for you')
    fireEvent.click(screen.getByTestId('fleet-agent-give-ada'))
    await waitFor(() => expect(giveAccess).toHaveBeenCalledTimes(1))
    const [slug, , only] = giveAccess.mock.calls[0]
    expect(slug).toBe('ada')
    expect(only({ kind: 'device', target: 'k1' })).toBe(true)
    expect(only({ kind: 'device', target: 'k2' })).toBe(false)
    expect(only({ kind: 'member', target: 'k1' })).toBe(false)
    await waitFor(() => expect(screen.getByTestId('fleet-agent-ada').textContent).toContain('Can open its secrets'))
  })
  it('says when an agent has no vault key yet, and offers Give access only to someone who can set it up', async () => {
    api.listFleetAgents.mockResolvedValue([
      agent({ slug: 'neo', name: 'Neo', status: 'no_key', can_give: false, granters: ['owner@example.com'],
              detail: "No one has set up neo's vault key yet, so no keeper can pass it on." }),
      agent({ slug: 'rivet', name: 'Rivet', status: 'no_key', can_give: true }),
    ])
    show()
    const neo = await screen.findByTestId('fleet-agent-neo')
    expect(neo.textContent).toContain('No vault key yet')
    expect(neo.textContent).not.toContain('Being passed on')
    expect(screen.queryByTestId('fleet-agent-give-neo')).toBeNull()
    expect(screen.getByTestId('fleet-agent-rivet').textContent).toContain('you can set it up')
    expect(screen.getByTestId('fleet-agent-give-rivet')).toBeTruthy()
  })
})

describe('a fleet its owner shares', () => {
  const ada = { user_id: 9, email: 'ada@dimagi-ai.com', granted_by_email: 'jj@dimagi.com', created_at: '' }

  it('lets the owner make someone an admin', async () => {
    api.grantFleetAdmin.mockResolvedValue(ada)
    show()
    const admins = await screen.findByTestId('fleet-admins')
    await within(admins).findByText('Nobody but the owner.')
    await within(admins).findByRole('option', { name: 'ada@dimagi-ai.com' })
    fireEvent.change(within(admins).getByLabelText('Person to make an administrator'), { target: { value: 'ada@dimagi-ai.com' } })
    fireEvent.click(within(admins).getByRole('button', { name: 'Add' }))
    await waitFor(() => expect(api.grantFleetAdmin).toHaveBeenCalledWith('f1', 'ada@dimagi-ai.com'))
  })

  it('shows an admin the machines and why they changed, and nothing only the owner may do', async () => {
    api.getRunnerFleet.mockResolvedValue(fleet({ can_manage: false, account_list_id: null }))
    api.listFleetAdmins.mockResolvedValue([ada])
    show()
    const row = await screen.findByTestId(`machine-${OLD}`)
    expect(within(row).getByRole('button', { name: 'Replace now' })).toBeTruthy()
    expect(await screen.findByTestId('fleet-report')).toBeTruthy()
    expect((await screen.findByTestId('fleet-admin-9')).textContent).toContain('ada@dimagi-ai.com')
    for (const name of ['Rename', 'Add', 'Remove']) expect(screen.queryByRole('button', { name })).toBeNull()
    expect(screen.queryByText('One list for every machine')).toBeNull()
    expect(api.listFleetAgents).not.toHaveBeenCalled()
    expect(listMembers).not.toHaveBeenCalled()
  })

  it('lets an admin set when machines are replaced, not how many run', async () => {
    const mine = fleet({ can_manage: false, account_list_id: null })
    api.getRunnerFleet.mockResolvedValue(mine)
    api.setFleetRotation.mockResolvedValue({ ...mine, rotate_after_hours: 4 })
    show()
    fireEvent.click(await screen.findByRole('button', { name: 'Edit' }))
    expect(screen.queryByLabelText('Most machines')).toBeNull()
    fireEvent.change(screen.getByLabelText('Replace after, in hours'), { target: { value: '4' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() => expect(api.setFleetRotation).toHaveBeenCalledWith('f1', { rotate_after_hours: 4, drain_minutes: 30 }))
    expect(api.setFleetSize).not.toHaveBeenCalled()
  })

  it('tells an admin what keeps a machine without opening the session', async () => {
    api.getRunnerFleet.mockResolvedValue(fleet({ can_manage: false, account_list_id: null }))
    api.listFleetMachines.mockResolvedValue([machine({ state: 'draining' })])
    const r = replacement()
    api.listFleetReplacements.mockResolvedValue([{ ...r, runners: [{
      ...r.runners![0], mine: false, work_left: [{ session_id: 's9', why: 'Its restore failed.', commits: 2, files: 1, snapshot_bytes: 512 }] }] }])
    show(`/machines/${OLD}`)
    const page = await screen.findByTestId('fleet-machine-page')
    expect(page.textContent).toContain('A moved session of dimagi left work only on this machine (2 commits, 1 changed file). Its restore failed.')
    expect(api.getRunnerLeave).not.toHaveBeenCalled()
  })
})

describe('the page of a machine being replaced', () => {
  const leave = {
    runner: 'a', leaving: true, handoffs_owed: 1, work_left: [],
    sessions: [
      { session_id: 's1', title: 'Quarterly report', workspace: 'dimagi', state: 'waiting', why: 'its run is still going' },
      { session_id: 's2', title: 'Data export', workspace: 'dimagi', state: 'refused', why: 'no Codex login' },
      { session_id: 's3', title: '', workspace: '', state: 'refused', why: 'no Codex login' },
      { session_id: 's4', title: 'Gone already', workspace: 'dimagi', state: 'moved', why: '' },
    ],
  } as unknown as RunnerLeaveOut

  it('lists what is still there, and counts what belongs to other people', async () => {
    api.listFleetMachines.mockResolvedValue([machine({ state: 'draining' })])
    api.listFleetReplacements.mockResolvedValue([replacement({ problem: '2 sessions cannot move' })])
    api.getRunnerLeave.mockResolvedValue(leave)
    closeSession.mockResolvedValue({ ok: false, closing: false, reason: 'It is busy' })
    show(`/machines/${OLD}`)
    const table = await screen.findByTestId('machine-sessions')
    expect(api.getRunnerLeave.mock.calls).toEqual([['r1']])
    expect(table.textContent).not.toContain('Gone already')
    expect(table.textContent).toContain('Someone else’s session')
    expect(within(table).getAllByRole('button', { name: 'Close session' })).toHaveLength(1)
    const page = screen.getByTestId('fleet-machine-page').textContent
    expect(page).toContain('03be19f0 was ready in 6 minutes')
    expect(page).toContain('Now. 19 of 22 done')
    expect(page).toContain('marshellis: 1 session still here')
    fireEvent.click(within(table).getByRole('button', { name: 'Close session' }))
    expect((await screen.findByRole('alert')).textContent).toBe('It is busy')
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }))
    await waitFor(() => expect(api.replaceFleetMachine).toHaveBeenCalledWith('f1', OLD))
  })
})

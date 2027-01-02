// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, screen, waitFor } from '@testing-library/react'
import { renderWithRouter } from '@/testing/render'
import type { Attention, AttentionRow } from '@/api/attention'
import type { ChatSession } from '@/api/chat'
import { makeSession } from '@/testing/factories'
import type * as AttentionApi from '@/api/attention'
import type * as ChatApi from '@/api/chat'
import type * as AlertsApi from '@/api/alerts'
import type * as WorkApi from '@/api/work'
import type * as WorkspacesApi from '@/api/workspaces'
import { partial } from '@/testing/partial'

const loadAttention = vi.fn<typeof AttentionApi.loadAttention>()
const hide = vi.fn<typeof AttentionApi.hide>(async () => 1)
const unhide = vi.fn<typeof AttentionApi.unhide>(async () => {})
vi.mock(import('@/api/attention'), async (orig) => ({
  ...(await orig()),
  loadAttention: (...a) => loadAttention(...a),
  hide: (...a) => hide(...a),
  unhide: (...a) => unhide(...a),
}))
const listSessions = vi.fn<typeof ChatApi.listSessions>(async () => [])
vi.mock(import('@/api/chat'), async (orig) => ({
  ...(await orig()),
  listSessions: (...a) => listSessions(...a),
}))
const loadAlerts = vi.fn<typeof AlertsApi.loadAlerts>(async () => [])
vi.mock(import('@/api/alerts'), async (orig) => ({
  ...(await orig()),
  loadAlerts: (...a) => loadAlerts(...a),
}))
const actOn = vi.fn<typeof WorkApi.actOn>(async () => partial({}))
vi.mock(import('@/api/work'), async (orig) => ({
  ...(await orig()),
  actOn: (...a) => actOn(...a),
}))
vi.mock('@/api/client.v2', async (orig) => ({
  ...(await orig()),
  apiV2: { GET: async () => ({ data: [] }) },
}))
const listMyInvites = vi.fn<typeof WorkspacesApi.listMyInvites>(async () => [])
vi.mock(import('@/api/workspaces'), async (orig) => ({
  ...(await orig()),
  listMyInvites: (...a) => listMyInvites(...a),
}))
const wsRole = vi.hoisted(() => ({ current: 'editor' }))
let memberships: { slug: string; display_name: string; parent: string | null; role?: string }[] = [
  { slug: 'connect', display_name: 'Connect', parent: null },
]
vi.mock('@/workspace/WorkspaceProvider', () => ({
  useWorkspace: () => ({
    workspaces: memberships.map((m) => ({ ...m, role: m.role ?? wsRole.current })),
    active: 'connect',
    loading: false,
  }),
  // The "Ask an agent" menu asks it whether to show "Run on" (useOperatorCheck).
  useWorkspaceList: () => memberships.map((m) => ({ ...m, role: m.role ?? wsRole.current })),
}))
vi.mock('@/auth/AuthProvider', () => ({
  useAuth: () => ({ status: 'authenticated', user: { name: 'Jonathan', email: 'jj@dimagi.com' } }),
}))

const { HomePage, requestSummary } = await import('./HomePage')

const item = (over: Partial<AttentionRow>): AttentionRow => ({
  key: 'task:eva:T1', kind: 'task', state: 'asking', reason: 'Approve or decline', title: 'Send EOI?', body: '',
  workspace: 'connect', organisation: 'connect', agent_slug: 'eva', project: '', url: '/w/connect/tasks/CON-1',
  last_activity_at: new Date().toISOString(), actions: ['approve', 'decline', 'reply'],
  target: { agent: 'eva', task: 'T1', key: 'CON-1' }, private: false, ...over,
})

afterEach(() => {
  cleanup()
  try { window.localStorage.clear() } catch { /* none */ }
  vi.clearAllMocks()
})

const show = (path = '/home') => renderWithRouter(<HomePage />, { at: path })

/** A session row as `/api/me/sessions/` returns it — only the fields Home reads. */
const session = (over: Partial<ChatSession>): ChatSession => makeSession({
  title: 'Fix the deploy', workspace: 'connect', agent_slug: 'eva',
  last_activity_at: new Date().toISOString(), ...over,
})

const empty: Attention = { now: [], quiet: [], hidden: [] }

describe('HomePage', () => {
  it('gives Schedules and Runners to an operator and keeps them off a member\'s Home', async () => {
    // they are how canopy is run, not the work. Activity is everyone's.
    loadAttention.mockResolvedValue(empty)
    show()
    expect(await screen.findByText('Activity — what agents ran')).toBeTruthy()
    expect(screen.queryByText('Schedules — what will run')).toBeNull()
    expect(screen.queryByText('Runners')).toBeNull()
    cleanup()
    wsRole.current = 'admin'
    try {
      show()
      expect(await screen.findByText('Schedules — what will run')).toBeTruthy()
      expect(screen.getByText('Runners')).toBeTruthy()
    } finally {
      wsRole.current = 'editor'
    }
  })

  it('offers an invite the person has not accepted yet', async () => {
    // Signing in joins nothing; without this, someone who signed in instead of
    // opening their invite link had no way back to it.
    loadAttention.mockResolvedValue({ now: [], quiet: [], hidden: [] })
    listMyInvites.mockResolvedValue(partial([{
      id: 1, token: 'tok123', workspace_slug: 'marshellis', workspace_display_name: 'Marshellis',
      role: 'editor', invited_by_email: 'jj@dimagi.com', expires_at: new Date().toISOString(),
    }]))
    show()
    expect(await screen.findByText('Marshellis')).toBeTruthy()
    expect(screen.getByText('Accept →').getAttribute('href')).toBe('/invite/tok123')
  })

  it('lists every open session you started, idle ones too, and none of anyone else', async () => {
    loadAttention.mockResolvedValue(empty)
    listSessions.mockResolvedValue([
      session({ id: 'a', title: 'My idle chat' }),
      session({ id: 'b', title: 'Their chat', started_by_you: false }),
      session({ id: 'c', title: 'My archived chat', status: 'archived' }),
    ])
    show()
    expect(await screen.findByText('My idle chat')).toBeTruthy()
    expect(screen.queryByText('Their chat')).toBeNull()
    expect(screen.queryByText('My archived chat')).toBeNull()
    expect(screen.getByText('My idle chat').closest('a')?.getAttribute('href')).toBe('/ide/a')
  })

  it('says when a session needs an answer', async () => {
    loadAttention.mockResolvedValue(empty)
    listSessions.mockResolvedValue([session({ waiting_on_you: true })])
    show()
    expect(await screen.findByText('needs an answer')).toBeTruthy()
  })

  it('leads with sessions and shows tasks open below them, each titled with a link to its page', async () => {
    loadAttention.mockResolvedValue({ ...empty, now: [item({})] })
    listSessions.mockResolvedValue([session({})])
    show()
    const s = await screen.findByText('Fix the deploy')
    const task = screen.getByText('Send EOI?')
    expect(s.compareDocumentPosition(task) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    expect(task.closest('a')?.getAttribute('href')).toBe('/w/connect/tasks/CON-1')
    // Still foldable by hand.
    fireEvent.click(screen.getByText('Waiting on you'))
    expect(screen.queryByText('Send EOI?')).toBeNull()
  })

  it('counts everything waiting on you, quiet and hidden too, and links to the Tasks list it matches', async () => {
    // Tasks' "Waiting on you" is the same set (`waiting=me`): a quiet task left
    // off this count made Home say 1 where Tasks said 2.
    loadAttention.mockResolvedValue({
      now: [item({})],
      quiet: [item({ key: 'task:eva:T2', title: 'Old one' })],
      hidden: [item({ key: 'task:eva:T3', title: 'Hid it' })],
    })
    show()
    expect(await screen.findByText(/3 waiting on you \(1 gone quiet, 1 hidden\)\./)).toBeTruthy()
    expect(screen.getByText('See the list →').getAttribute('href')).toBe('/w/connect/tasks?tab=waiting')
  })

  it('counts only tasks as waiting on you; a request to join and a sign-off are their own count and section', async () => {
    // The count links to Tasks' Waiting on you, which holds tasks only: a request
    // to join counted in it made the number bigger than the list it opens.
    loadAttention.mockResolvedValue({
      ...empty,
      now: [
        item({}),
        item({ key: 'access_request:7', kind: 'access_request', state: 'asking', reason: 'Approve or decline',
               title: 'ann@dimagi.com asks to join Connect', url: '/w/connect/settings/members', actions: [], target: {} }),
        item({ key: 'sign_off:3', kind: 'sign_off', title: 'Use Salesforce as you', actions: [], target: {} }),
      ],
    })
    show()
    expect(await screen.findByText(/1 waiting on you\./)).toBeTruthy()
    expect(screen.getByText(/Also 1 request to join and 1 sign-off\./)).toBeTruthy()
    const requests = screen.getByText('Requests').closest('section') as HTMLElement
    expect(requests.textContent).toContain('ann@dimagi.com asks to join Connect')
    expect(requests.textContent).toContain('Use Salesforce as you')
    const waiting = screen.getByText('Waiting on you').closest('section') as HTMLElement
    expect(waiting.textContent).not.toContain('asks to join')
  })

  it('counts a scheduled result as a result to read, not as a sign-off', async () => {
    const result = (n: number) => item({ key: `schedule_result:${n}`, kind: 'schedule_result', title: `Check ${n}`,
                                         reason: 'A scheduled result to read', actions: ['open'], target: { session: `${n}` } })
    loadAttention.mockResolvedValue({ ...empty, now: [result(1)] })
    show()
    expect(await screen.findByText(/Also 1 result to read\./)).toBeTruthy()
    expect(requestSummary([result(1), result(2), item({ kind: 'sign_off' })])).toBe('Also 1 sign-off and 2 results to read.')
    expect(requestSummary([item({ kind: 'wait_stopped' })])).toBe('Also 1 other notice.')
  })

  it('shows a question from learning under Requests, linked to where it is answered', async () => {
    loadAttention.mockResolvedValue({
      ...empty,
      now: [item({ key: 'learning_question:9', kind: 'learning_question', state: 'asking', reason: 'Yes or no',
                   title: 'Should Eva stop the daily check? I recommend yes.', url: '/w/connect/brain?tab=findings&finding=9',
                   actions: ['open'], target: { finding: '9' } })],
    })
    show()
    expect(await screen.findByText(/Nothing is waiting on you, Jonathan\. Also 1 question\./)).toBeTruthy()
    const link = screen.getByText('Should Eva stop the daily check? I recommend yes.').closest('a')
    expect(link?.getAttribute('href')).toBe('/w/connect/brain?tab=findings&finding=9')
  })

  it('says nothing waits on you when only a request does, and names the request', async () => {
    loadAttention.mockResolvedValue({
      ...empty,
      quiet: [item({ key: 'access_request:7', kind: 'access_request', title: 'ann asks to join', actions: [], target: {} })],
    })
    show()
    expect(await screen.findByText(/Nothing is waiting on you, Jonathan\. Also 1 request to join\./)).toBeTruthy()
    expect(screen.queryByText('Gone quiet')).toBeNull()
  })

  it('lists and counts a session handed to you in Sessions, not as waiting on you or gone quiet', async () => {
    // A quiet hand-off read as "1 waiting on you (1 gone quiet)" beside
    // "Sessions 0 — You have no open sessions".
    loadAttention.mockResolvedValue({
      ...empty,
      quiet: [item({ key: 'session_handoff:s9', kind: 'session_handoff', state: 'your_move', reason: 'Handed to you',
                     title: 'Finish the deploy', url: '/w/connect/sessions/s9', actions: [], target: {},
                     last_activity_at: new Date(Date.now() - 10 * 864e5).toISOString() })],
    })
    listSessions.mockResolvedValue([])
    show()
    const handed = await screen.findByTestId('handed-to-you')
    expect(handed.textContent).toContain('Finish the deploy')
    expect(screen.getByText('Sessions').closest('h2')?.textContent).toContain('1')
    expect(screen.queryByText('You have no open sessions.')).toBeNull()
    expect(screen.queryByText('Gone quiet')).toBeNull()
    expect(screen.getByText(/Nothing is waiting on you/)).toBeTruthy()
  })

  it('lists work that finished after its sender was closed in Sessions', async () => {
    loadAttention.mockResolvedValue({
      ...empty,
      now: [item({ key: 'session_finished:s8', kind: 'session_finished', state: 'your_move', reason: 'Finished: its sender was closed',
                   title: 'Build the report', url: '/w/connect/sessions/s8', actions: ['open'], target: { session: 's8' } })],
    })
    listSessions.mockResolvedValue([])
    show()
    const listed = await screen.findByTestId('handed-to-you')
    expect(listed.textContent).toContain('Build the report')
    expect(listed.textContent).toContain('Finished: its sender was closed')
    expect(screen.getByText(/Nothing is waiting on you/)).toBeTruthy()
  })

  it('under All workspaces, links the count to a list that spans them all', async () => {
    memberships = [
      { slug: 'connect', display_name: 'Connect', parent: null },
      { slug: 'marshellis', display_name: 'Marshellis', parent: null },
    ]
    try {
      loadAttention.mockResolvedValue({ ...empty, now: [item({}), item({ key: 'task:x:T9', workspace: 'marshellis' })] })
      show()
      expect(await screen.findByText(/2 waiting on you\./)).toBeTruthy()
      expect(screen.getByText('See the list →').getAttribute('href')).toBe('/supervisor?tab=waiting')
      cleanup()
      show('/home?workspace=marshellis')
      expect(await screen.findByText(/1 waiting on you\./)).toBeTruthy()
      expect(screen.getByText('See the list →').getAttribute('href')).toBe('/w/marshellis/tasks?tab=waiting')
    } finally {
      memberships = [{ slug: 'connect', display_name: 'Connect', parent: null }]
    }
  })

  it("is scoped by the header switcher's ?workspace=, a workspace covering the ones below it", async () => {
    memberships = [
      { slug: 'dimagi', display_name: 'Dimagi', parent: null },
      { slug: 'connect', display_name: 'Connect', parent: 'dimagi' },
      { slug: 'marshellis', display_name: 'Marshellis', parent: null },
    ]
    loadAttention.mockResolvedValue({
      ...empty,
      now: [item({}), item({ key: 'task:x:T9', title: 'Home chore', workspace: 'marshellis' })],
    })
    show('/home?workspace=dimagi')
    expect(await screen.findByText('Send EOI?')).toBeTruthy()
    expect(screen.queryByText('Home chore')).toBeNull()
    // No second scope control on the page.
    expect(screen.queryByRole('group', { name: 'Workspace' })).toBeNull()
    memberships = [{ slug: 'connect', display_name: 'Connect', parent: null }]
  })

  it('groups sessions by agent or project, newest group first', async () => {
    const t = (h: number) => new Date(Date.now() - h * 36e5).toISOString()
    loadAttention.mockResolvedValue(empty)
    listSessions.mockResolvedValue([
      session({ id: 'c', title: 'Older repo chat', agent_slug: 'hal', emdash_project: 'canopy-web', last_activity_at: t(3) }),
      session({ id: 'a', title: 'Repo chat', agent_slug: 'hal', emdash_project: 'canopy-web', last_activity_at: t(1) }),
      session({ id: 'b', title: 'Eva chat', agent_slug: 'eva', emdash_project: '', last_activity_at: t(2) }),
    ])
    show()
    await screen.findByText('Repo chat')
    const text = document.body.textContent ?? ''
    const order = ['canopy-web', 'Repo chat', 'Older repo chat', 'eva', 'Eva chat'].map((w) => text.indexOf(w))
    expect(order).toEqual([...order].sort((x, y) => x - y))
  })

  it('shows a running session with the running icon, its subagents and its queue, and folds a group', async () => {
    loadAttention.mockResolvedValue(empty)
    listSessions.mockResolvedValue([
      session({ agent_slug: 'hal', emdash_project: 'canopy-web' }),
      session({ id: 'r', title: 'Busy one', running: true, subagents_running: 3, queued_turns: 1,
                agent_slug: 'hal', emdash_project: 'canopy-web' }),
    ])
    show()
    expect(await screen.findByText('Busy one')).toBeTruthy()
    expect(screen.getByLabelText('running')).toBeTruthy()
    expect(screen.getByLabelText('3 subagents').textContent).toBe('3')
    expect(screen.getByLabelText('1 queued').textContent).toBe('+1')
    expect(screen.getByTitle('running · 3 subagents · 1 message queued')).toBeTruthy()
    expect(screen.queryByText('live')).toBeNull()
    fireEvent.click(screen.getByText('canopy-web'))
    expect(screen.queryByText('Busy one')).toBeNull()
    expect(screen.queryByText('Fix the deploy')).toBeNull()
  })

  it('starts a task in place by its key, pinned to its workspace, and says its agent starts now', async () => {
    loadAttention.mockResolvedValue({ now: [item({})], quiet: [], hidden: [] })
    show()
    const start = await screen.findByRole('button', { name: 'Start now' })
    expect(start.getAttribute('title')).toContain('Eva starts on it now')
    expect(screen.getByText(/Start now: Eva starts on it now/)).toBeTruthy()
    fireEvent.click(start)
    await waitFor(() => expect(actOn).toHaveBeenCalledWith('CON-1', 'approve', '', 'connect'))
  })

  it('declines and replies through the same task route', async () => {
    loadAttention.mockResolvedValue({ now: [item({})], quiet: [], hidden: [] })
    show()
    fireEvent.click(await screen.findByRole('button', { name: 'Reply' }))
    fireEvent.change(screen.getByPlaceholderText('Reply to eva…'), { target: { value: 'Yes, send it' } })
    fireEvent.click(screen.getByRole('button', { name: 'Send' }))
    await waitFor(() => expect(actOn).toHaveBeenCalledWith('CON-1', 'reply', 'Yes, send it', 'connect'))
  })

  it('hands a card parked on you back to its agent in one click', async () => {
    loadAttention.mockResolvedValue({ ...empty, now: [item({ state: 'your_move', reason: 'Your move',
                                                              actions: ['handback', 'reply'] })] })
    show()
    const back = await screen.findByRole('button', { name: 'Did my part' })
    expect(back.getAttribute('title')).toContain('Eva checks it and carries on')
    fireEvent.click(back)
    await waitFor(() => expect(actOn).toHaveBeenCalledWith('CON-1', 'handback', '', 'connect'))
  })

  it('hides without deciding anything, and can undo', async () => {
    loadAttention.mockResolvedValue({ ...empty, now: [item({})] })
    show()
    fireEvent.click(await screen.findByText('Hide'))
    await waitFor(() => expect(hide).toHaveBeenCalledWith(['task:eva:T1'], undefined))
    expect(actOn).not.toHaveBeenCalled()
    fireEvent.click(screen.getByText('Undo'))
    await waitFor(() => expect(unhide).toHaveBeenCalledWith('task:eva:T1'))
  })

  it('folds what has gone quiet and hides all of it at once', async () => {
    const old = new Date(Date.now() - 10 * 864e5).toISOString()
    loadAttention.mockResolvedValue({
      now: [],
      quiet: [item({ key: 'task:eva:T2', title: 'Old one', last_activity_at: old }),
        item({ key: 'task:eva:T3', title: 'Older', last_activity_at: old })],
      hidden: [],
    })
    listSessions.mockResolvedValue([])
    show()
    expect(await screen.findByText('You have no open sessions.')).toBeTruthy()
    expect(screen.queryByText('Old one')).toBeNull()
    fireEvent.click(screen.getByText('Hide all 2'))
    await waitFor(() => expect(hide).toHaveBeenCalledWith(['task:eva:T2', 'task:eva:T3'], undefined))
  })

  it('puts open alerts in their own section above the sessions, with no hide', async () => {
    loadAttention.mockResolvedValue(empty)
    listSessions.mockResolvedValue([session({})])
    loadAlerts.mockImplementation(async (_scope, status) => status === 'open' ? partial([{
      id: 1, kind: 'runner_credential', severity: 'blocking', title: 'The "hal" token on cloud-ec2-2 is signed out',
      body: '', url: '', workspace: 'connect', organisation: 'connect', scopes: [], status: 'open',
      first_seen_at: new Date().toISOString(), last_seen_at: new Date().toISOString(), occurrences: 1,
      closed_by_email: '', closed_at: null, last_notify: '', handler_agent: '', handler_email: '', needs_you: 'now',
      actions: [{ id: 'dismiss', label: 'Dismiss', closes: true, href: '' }],
    }]) : [])
    show()
    const alertRow = await screen.findByTestId('alert-row')
    expect(loadAlerts).toHaveBeenCalledWith(undefined, 'open')
    expect(screen.getByText(/^Alerts/)).toBeTruthy()
    const row = await screen.findByText('Fix the deploy')
    // The alert comes first in the page, and its only way off is the shared dismiss.
    expect(alertRow.compareDocumentPosition(row) & Node.DOCUMENT_POSITION_FOLLOWING).toBeTruthy()
    expect(alertRow.textContent).not.toContain('Hide')
  })

  it('shows no alerts section when nothing is open or dismissed', async () => {
    loadAttention.mockResolvedValue(empty)
    listSessions.mockResolvedValue([session({})])
    loadAlerts.mockImplementation(async () => [])
    show()
    await screen.findByText('Fix the deploy')
    expect(screen.queryByTestId('alert-list')).toBeNull()
  })
})

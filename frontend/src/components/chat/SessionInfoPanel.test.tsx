// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type * as ChatApi from '@/api/chat'
import { makeSession } from '@/testing/factories'
import type { SessionInfo } from '@/api/chat'
import { partial } from '@/testing/partial'

const getSessionInfo = vi.fn<typeof ChatApi.getSessionInfo>()
const getSessionContext = vi.fn<typeof ChatApi.getSessionContext>()
const getTurnContext = vi.fn<typeof ChatApi.getTurnContext>()
const setCloseWhenFinished = vi.fn<typeof ChatApi.setCloseWhenFinished>()
vi.mock(import('@/api/chat'), () => ({
  getSessionInfo: (...a) => getSessionInfo(...a),
  getSessionContext: (...a) => getSessionContext(...a),
  getTurnContext: (...a) => getTurnContext(...a),
  setCloseWhenFinished: (...a) => setCloseWhenFinished(...a),
}))

const { SessionInfoPanel, credentialText, originText, githubIdentityText, loadedPluginsText, memoryUseText } = await import('./SessionInfoPanel')

const TURN = {
  id: 't-1',
  origin: 'api',
  status: 'done',
  prompt: 'CC->ACE | 2026-10-21 | Task: MBW FLW drill check',
  result_note: '',
  content_hidden: false,
  created_at: '2026-10-21T10:25:46Z',
  claimed_at: '2026-10-21T10:25:47Z',
  finished_at: null,
  session_id: 'd8e1cf52-989a-46f5-91b9-ae78f6994507',
  claimed_by_name: 'haldimagi-mbp-cdp',
  enqueued_by_email: 'sid@dimagi.com',
  initiator: { kind: 'user', via: 'api', assurance: 'pat', self: false, client: '', user: { id: 9, email: 'sid@dimagi.com', name: 'Sid' } },
  turn_mode: 'manual',
  turn_mode_basis: 'agent',
  provenance: { credential: { type: 'pat', id: 47, label: 'DIM-SI-W144' }, client: 'canopy-cli/0.2.735' },
  parent_turn_id: null,
  parent_session_id: null,
  parent_task: '',
  parent_claude_session: '26a71d4e-9b49-4333-ba8c-ea8a1c697845',
}

const INFO = partial<SessionInfo>({
  session: {
    id: 's1',
    title: 'c-cc-ace-2026-10-21-task-mbw-flw-d4bf',
    agent_slug: 'ace',
    project: '',
    workspace: 'dimagi',
    status: 'active',
    origin: 'runner',
    created_at: '2026-10-21T10:25:51Z',
    last_activity_at: '2026-10-21T10:40:00Z',
    turn_mode: 'manual',
    turn_origin: 'api',
    runner_status: 'online',
    created_by: null,
    provenance: {},
    parent_turn_id: null,
    parent_session_id: null,
    parent_task: '',
    parent_claude_session: '26a71d4e-9b49-4333-ba8c-ea8a1c697845',
    activity: { repos: ['ace'] },
    slack: null,
  },
  metadata: {},
  contact: null,
  updated_at: '2026-10-21T10:40:00Z',
  binding: {
    runner_name: 'haldimagi-mbp-cdp',
    runner_kind: 'emdash',
    host: 'haldimagi@mbp',
    emdash_project: 'ace',
    session_key: 'c-cc-ace-2026-10-21-task-mbw-flw-d4bf',
    thread_key: 'dispatch-ace-b6b2806cd4bf',
    transcript_id: 'd8e1cf52-989a-46f5-91b9-ae78f6994507',
    task_uid: '',
    agent_task_ext_id: '',
    status: '',
    agent_status: '',
    summary: '',
  },
  turns: [TURN],
  turn_count: 1,
  turns_limit: 50,
  participant_count: 1,
  github_identity: { agent: 'hal', source: 'agent', repo: '' },
  message_count: 12,
})

beforeEach(() => {
  getSessionContext.mockReturnValue(new Promise(() => {}))
})

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('SessionInfoPanel', () => {
  it('says who started the session, through what, and where it runs', async () => {
    getSessionInfo.mockResolvedValue(INFO)
    render(<SessionInfoPanel sessionId="s1" />)
    await screen.findByTestId('session-info')
    expect(getSessionInfo).toHaveBeenCalledWith('s1')
    expect(screen.getAllByText('Sid <sid@dimagi.com>').length).toBeGreaterThan(0)
    expect(screen.getByText('pat · 47 · DIM-SI-W144')).toBeTruthy()
    expect(screen.getByText('canopy-cli/0.2.735')).toBeTruthy()
    expect(screen.getByText('dispatch-ace-b6b2806cd4bf')).toBeTruthy()
    expect(screen.getAllByText('26a71d4e-9b49-4333-ba8c-ea8a1c697845').length).toBeGreaterThan(0)
  })

  it('names the agent CLI a Codex conversation runs on, and says nothing for a blank one', async () => {
    getSessionInfo.mockResolvedValue({ ...INFO, session: { ...INFO.session, cli: 'codex' } })
    render(<SessionInfoPanel sessionId="s1" />)
    expect((await screen.findByTestId('session-info-cli')).textContent).toContain('Codex')
    cleanup()
    getSessionInfo.mockResolvedValue({ ...INFO, session: { ...INFO.session, cli: '' } })
    render(<SessionInfoPanel sessionId="s1" />)
    await screen.findByTestId('session-info')
    expect(screen.queryByTestId('session-info-cli')).toBeNull()
  })

  it('shows who owns it, its children and its ownership log', async () => {
    getSessionInfo.mockResolvedValue(partial({
      ...INFO,
      session: { ...INFO.session, ownership: 'managed', owner_agent_slug: 'ada', relation: 'dispatch' },
      children: [{ id: 'c1', title: 'child work', status: 'active', relation: 'dispatch', ownership: 'managed',
                   created_at: '2026-11-29T10:00:00Z' }],
      ownership_log: [{ kind: 'take_over', at: '2026-11-29T10:00:00Z', actor: 'jj@dimagi.com',
                        handoff_to: 'jj@dimagi.com', reason: 'taken over' }],
    }))
    render(<SessionInfoPanel sessionId="s1" />)
    expect((await screen.findByTestId('session-info-ownership')).textContent).toContain('managed by ada')
    expect(screen.getByTestId('session-info-children').textContent).toContain('child work')
    expect(screen.getByTestId('session-info-ownership-log').textContent).toContain('take over → jj@dimagi.com')
  })

  it("says work canopy started is its agent's own", async () => {
    getSessionInfo.mockResolvedValue({ ...INFO, session: { ...INFO.session, ownership: 'own', owner_agent_slug: 'hal' } })
    render(<SessionInfoPanel sessionId="s1" />)
    expect((await screen.findByTestId('session-info-ownership')).textContent).toContain("hal's own work")
  })

  it('Raw shows the whole stored record', async () => {
    getSessionInfo.mockResolvedValue(INFO)
    render(<SessionInfoPanel sessionId="s1" />)
    await screen.findByTestId('session-info')
    fireEvent.click(screen.getByTestId('session-info-raw-toggle'))
    expect(screen.getByTestId('session-info-raw').textContent).toContain('"thread_key": "dispatch-ace-b6b2806cd4bf"')
  })

  it('names the box that ran a caller session which was never bound to one', async () => {
    getSessionInfo.mockResolvedValue({
      ...INFO,
      binding: null,
      session: { ...INFO.session, origin: 'web', turn_origin: 'slack', turn_runner_name: 'cloud-ec2-live' },
    })
    render(<SessionInfoPanel sessionId="s1" />)
    await screen.findByTestId('session-info')
    expect(screen.getByText('cloud-ec2-live · ran its turns, not bound to it')).toBeTruthy()
    expect(screen.getByText('web (opened from Slack)')).toBeTruthy()
    expect(screen.queryByText('No runner has backed this session yet.')).toBeNull()
  })

  it('still says no runner has backed a session nothing has claimed', async () => {
    getSessionInfo.mockResolvedValue({ ...INFO, binding: null, session: { ...INFO.session, origin: 'web', turn_runner_name: null } })
    render(<SessionInfoPanel sessionId="s1" />)
    await screen.findByTestId('session-info')
    expect(screen.getByText('No runner has backed this session yet.')).toBeTruthy()
  })

  it('says why it could not load', async () => {
    getSessionInfo.mockRejectedValue(new Error('session not found'))
    render(<SessionInfoPanel sessionId="s1" />)
    expect(await screen.findByText('session not found')).toBeTruthy()
  })
})

describe('loadedPluginsText', () => {
  it('names each plugin the turn loaded, with a short sha', () => {
    expect(loadedPluginsText({
      'canopy@canopy': { version: '0.2.920', sha: 'a1b2c3d4e5f6' },
      'ace@ace': { version: '0.13.2204', sha: '' },
    })).toBe('canopy@canopy 0.2.920 (a1b2c3d4)\nace@ace 0.13.2204')
  })
  it('reads "not recorded" when the runner sent none, never a guess', () => {
    expect(loadedPluginsText({})).toBe('not recorded')
    expect(loadedPluginsText(undefined)).toBe('not recorded')
  })
})

describe('memoryUseText', () => {
  it('says the peak, the average and what held it', () => {
    expect(memoryUseText({ peak_mb: 3738, average_mb: 950, top: [{ name: 'python3', mb: 2700 }, { name: 'claude', mb: 280 }] }))
      .toBe('3.7 GB at its peak, 950 MB on average\nAt the peak: python3 2.6 GB, claude 280 MB')
  })
  it('reads "not recorded" for a run that was not measured', () => {
    expect(memoryUseText({})).toBe('not recorded')
    expect(memoryUseText(undefined)).toBe('not recorded')
  })
})

describe('credentialText', () => {
  it('reads a browser session plainly and a token by type, id and label', () => {
    expect(credentialText({ type: 'session', id: null, label: '' })).toBe('browser session')
    expect(credentialText({ type: 'pat', id: 47, label: 'x' })).toBe('pat · 47 · x')
    expect(credentialText(undefined)).toBe('')
  })
})

describe('originText', () => {
  it('says where a web row began, and calls a runner row discovered or dispatched', () => {
    expect(originText({ origin: 'runner', turn_origin: 'api' })).toBe('runner (discovered or dispatched)')
    expect(originText({ origin: 'web', turn_origin: 'slack' })).toBe('web (opened from Slack)')
    expect(originText({ origin: 'web', turn_origin: 'email' })).toBe('web (opened from email)')
    expect(originText({ origin: 'web', turn_origin: 'canopy_web_chat' })).toBe('web (started in canopy)')
  })
})

describe('githubIdentityText', () => {
  it('says whose token it is and why', () => {
    expect(githubIdentityText({ agent: 'hal', source: 'agent', repo: '' })).toBe("hal — this session's own agent")
    expect(githubIdentityText({ agent: 'hal', source: 'repo_default', repo: 'canopy-web' }))
      .toBe('hal — the default agent for the canopy-web repo')
    expect(githubIdentityText({ agent: '', source: 'none', repo: 'canopy-web' }))
      .toContain('canopy-web has no default agent')
  })
})

describe('SessionInfoPanel — when it closes', () => {
  it('says what a session set to close is waiting for, and can be told to stay open', async () => {
    const closing = { enabled: true, set_at: null, work_kind: 'brain_finding', now: 'finding 7 is accepted, not done' }
    getSessionInfo.mockResolvedValue({ ...INFO, closing })
    getSessionContext.mockRejectedValue(new Error('x'))
    setCloseWhenFinished.mockResolvedValue(makeSession({}))
    render(<SessionInfoPanel sessionId="s1" />)
    expect(await screen.findByText('finding 7 is accepted, not done')).toBeTruthy()
    getSessionInfo.mockResolvedValue({ ...INFO, closing: { ...closing, enabled: false, now: '' } })
    fireEvent.change(screen.getByLabelText('Closes itself'), { target: { value: 'off' } })
    expect(setCloseWhenFinished).toHaveBeenCalledWith('s1', false)
    expect(await screen.findByDisplayValue('Only when a person closes it')).toBeTruthy()
  })
})

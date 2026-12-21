// @vitest-environment jsdom
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, screen, waitFor } from '@testing-library/react'
import { openMenu } from '@/testing/interact'
import { useLocation } from 'react-router-dom'

import type { AgentOut, AgentPinnableRunnerOut } from '@/api/agents'
import type { RunnerOut } from '@/api/harness'
import type { ChatSession, CloseResult, TransferResult } from '@/api/chat'
import { makeAgent, makeRunner, makeSession } from '@/testing/factories'

// vi.mock is hoisted above these declarations, but the factories aren't
// invoked until the dynamic `import('./ChatSessionsPanel')` below — see
// RunnerAssignments.test.tsx for the same pattern.
const createSession = vi.fn<(input: unknown) => Promise<ChatSession>>()
const listSessions = vi.fn<() => Promise<ChatSession[]>>()
const closeSession = vi.fn<(id: string) => Promise<CloseResult>>()
const transferSession = vi.fn<(id: string, runner: string, brief?: string) => Promise<TransferResult>>()
const getAgentPinnableRunners = vi.fn<(slug: string, workspace?: string) => Promise<AgentPinnableRunnerOut[]>>()
const listRunners = vi.fn<() => Promise<RunnerOut[]>>()

vi.mock('@/api/chat', () => ({ createSession, listSessions, closeSession, transferSession }))
const getAgentRoutePreview = vi.fn(() => Promise.resolve({ summary: '' }))
vi.mock('@/api/agents', () => ({ getAgentPinnableRunners, getAgentRoutePreview, listAgents: vi.fn() }))
vi.mock('@/api/harness', () => ({ listRunners, recentRunners: () => null }))
// Runner names and transfer are operator controls. These
// tests read them, so the viewer operates by default; the member case flips it.
const operator = { current: true }
vi.mock('@/workspace/useOperatorCheck', () => ({ useOperatorCheck: () => () => operator.current }))

const { ChatSessionsPanel, forgetListed } = await import('./ChatSessionsPanel')
const { renderWithRouter } = await import('@/testing/render')

function agent(overrides: Partial<AgentOut> = {}): AgentOut {
  return makeAgent({ slug: 'echo', name: 'Echo', workspace: 'dimagi', ...overrides })
}

function agentRunner(id: string, overrides: Partial<AgentPinnableRunnerOut> = {}): AgentPinnableRunnerOut {
  return {
    runner_id: id,
    runner_name: `Runner ${id}`,
    kind: 'emdash',
    rank: 1,
    online: true,
    ready: true,
    fleet_id: null,
    fleet_name: '',
    instance_id: '',
    in_service: true,
    ...overrides,
  }
}

function fleetRunner(id: string, overrides: Partial<RunnerOut> = {}): RunnerOut {
  return makeRunner({
    id,
    name: `Runner ${id}`,
    paired_as: `Runner ${id}`,
    last_heartbeat_at: null,
    capabilities: { sessions: true },
    host: 'host',
    code_branch: 'main',
    workspace: null,
    owner_email: null,
    private_runner_id: null,
    fleet_id: null,
    ...overrides,
  })
}

function renderPanel(agents: AgentOut[]) {
  return renderWithRouter(<ChatSessionsPanel agents={agents} />)
}

// A promise plus its resolve/reject, so a test can control exactly when a
// getAgentPinnableRunners call settles — needed to reproduce the out-of-order-resolve
// race. Mirrors RunnerAssignments.test.tsx's deferred idiom.
function deferred<T>() {
  let resolve!: (v: T) => void
  let reject!: (e: unknown) => void
  const promise = new Promise<T>((res, rej) => {
    resolve = res
    reject = rej
  })
  return { promise, resolve, reject }
}

afterEach(() => {
  cleanup()
  forgetListed()
  vi.clearAllMocks()
})

describe('ChatSessionsPanel — Run on picker', () => {
  it('offers the boxes outside the agent’s order it may be pinned to, grouped apart', async () => {
    listSessions.mockResolvedValue([])
    listRunners.mockResolvedValue([])
    getAgentPinnableRunners.mockResolvedValue([
      agentRunner('r1', { runner_name: 'cloud-ec2-2', rank: 0 }),
      agentRunner('r2', { runner_name: 'jj-mbp-cdp', rank: null }),
    ])

    renderPanel([agent()])
    await openMenu((await screen.findByText('New session')).closest('button')!)
    fireEvent.click(await screen.findByText('Echo'))

    const select = (await screen.findByTestId('run-on-select')) as HTMLSelectElement
    await waitFor(() => expect(Array.from(select.options).map((o) => o.textContent)).toEqual(
      ['Auto', '● cloud-ec2-2', '● jj-mbp-cdp'],
    ))
    expect(Array.from(select.querySelectorAll('optgroup')).map((g) => g.label)).toEqual(
      ['Echo\'s runner order', 'Other runners you can use'],
    )
  })

  it('lists the agent’s assigned runners with an online/offline marker, defaulting to Auto', async () => {
    listSessions.mockResolvedValue([])
    listRunners.mockResolvedValue([])
    getAgentPinnableRunners.mockResolvedValue([
      agentRunner('r1', { runner_name: 'Laptop', online: true }),
      agentRunner('r2', { runner_name: 'Cloud', online: false }),
    ])

    renderPanel([agent()])

    await openMenu((await screen.findByText('New session')).closest('button')!)
    fireEvent.click(await screen.findByText('Echo'))

    const select = (await screen.findByTestId('run-on-select')) as HTMLSelectElement
    await waitFor(() => expect(getAgentPinnableRunners).toHaveBeenCalledWith('echo', expect.anything()))

    // The options render after the runners load, a render after the call.
    await waitFor(() => expect(Array.from(select.options).map((o) => o.textContent)).toEqual(['Auto', '● Laptop', '○ Cloud']))
    expect(select.value).toBe('')
  })

  it('passes the chosen runnerId to createSession when a specific runner is picked', async () => {
    listSessions.mockResolvedValue([])
    listRunners.mockResolvedValue([])
    getAgentPinnableRunners.mockResolvedValue([agentRunner('r1', { runner_name: 'Laptop', online: true })])
    createSession.mockResolvedValue({
      id: 's1',
      workspace: 'dimagi',
      agent_slug: 'echo',
      project: '',
      title: '',
      status: 'active',
      created_at: '2026-07-23T00:00:00Z',
      origin: 'web',
      running: false,
      session_key: '',
    } as ChatSession)

    renderPanel([agent()])

    await openMenu((await screen.findByText('New session')).closest('button')!)
    fireEvent.click(await screen.findByText('Echo'))
    const select = (await screen.findByTestId('run-on-select')) as HTMLSelectElement
    await waitFor(() => expect(getAgentPinnableRunners).toHaveBeenCalled())
    // Pick the runner once the person can see it in the list.
    await waitFor(() => expect(Array.from(select.options).map((o) => o.value)).toContain('r1'))

    fireEvent.change(select, { target: { value: 'r1' } })
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Ask Echo' }))
    })

    await waitFor(() =>
      expect(createSession).toHaveBeenCalledWith(
        expect.objectContaining({ agentSlug: 'echo', runnerId: 'r1' }),
      ),
    )
  })

  it('omits runnerId when Auto is left selected', async () => {
    listSessions.mockResolvedValue([])
    listRunners.mockResolvedValue([])
    getAgentPinnableRunners.mockResolvedValue([agentRunner('r1', { runner_name: 'Laptop', online: true })])
    createSession.mockResolvedValue({
      id: 's2',
      workspace: 'dimagi',
      agent_slug: 'echo',
      project: '',
      title: '',
      status: 'active',
      created_at: '2026-07-23T00:00:00Z',
      origin: 'web',
      running: false,
      session_key: '',
    } as ChatSession)

    renderPanel([agent()])

    await openMenu((await screen.findByText('New session')).closest('button')!)
    fireEvent.click(await screen.findByText('Echo'))
    await screen.findByTestId('run-on-select')

    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Ask Echo' }))
    })

    await waitFor(() => expect(createSession).toHaveBeenCalled())
    const call = createSession.mock.calls[0][0] as { runnerId?: string }
    expect(call.runnerId).toBeUndefined()
  })

  it('does not let a stale runner-list response overwrite a later pick', async () => {
    listSessions.mockResolvedValue([])
    listRunners.mockResolvedValue([])

    const first = deferred<AgentPinnableRunnerOut[]>()
    const second = deferred<AgentPinnableRunnerOut[]>()
    getAgentPinnableRunners
      .mockImplementationOnce(() => first.promise)
      .mockImplementationOnce(() => second.promise)

    renderPanel([
      agent({ slug: 'echo', name: 'Echo' }),
      agent({ slug: 'hal', name: 'Hal', workspace: 'dimagi' }),
    ])

    // Pick Echo — still in flight.
    await openMenu((await screen.findByText('New session')).closest('button')!)
    fireEvent.click(await screen.findByRole('menuitem', { name: /^Echo/ }))
    await waitFor(() => expect(getAgentPinnableRunners).toHaveBeenNthCalledWith(1, 'echo', expect.anything()))

    // Before it resolves, go back and pick Hal instead — also in flight.
    fireEvent.click(screen.getByText('Back'))
    fireEvent.click(await screen.findByRole('menuitem', { name: /^Hal/ }))
    await waitFor(() => expect(getAgentPinnableRunners).toHaveBeenNthCalledWith(2, 'hal', 'dimagi'))

    // Resolve the NEWER (Hal) request first.
    await act(async () => {
      second.resolve([agentRunner('r2', { runner_name: 'Cloud', online: true })])
    })
    const select = (await screen.findByTestId('run-on-select')) as HTMLSelectElement
    await waitFor(() =>
      expect(Array.from(select.options).map((o) => o.textContent)).toEqual(['Auto', '● Cloud']),
    )

    // The stale OLDER (Echo) response landing late must not overwrite Hal's options.
    await act(async () => {
      first.resolve([agentRunner('r1', { runner_name: 'Laptop', online: true })])
    })
    expect(Array.from(select.options).map((o) => o.textContent)).toEqual(['Auto', '● Cloud'])
  })

  it('filters project "Run on" options to online + sessions-capable fleet runners', async () => {
    listSessions.mockResolvedValue([])
    // The repos offered are the ones online, session-capable runners offer you;
    // "Run on" then narrows to the runners offering the picked repo there.
    listRunners.mockResolvedValue([
      fleetRunner('a', { name: 'Alpha', status: 'online', capabilities: { sessions: true, projects: ['acme'] }, repo_workspaces: { acme: ['w1'] } }),
      fleetRunner('b', { name: 'Beta', status: 'offline', capabilities: { sessions: true, projects: ['acme'] }, repo_workspaces: { acme: ['w1'] } }),
      fleetRunner('c', { name: 'Gamma', status: 'online', capabilities: { projects: ['acme'] }, repo_workspaces: { acme: ['w1'] } }),
      fleetRunner('d', { name: 'Delta', status: 'online', capabilities: { sessions: true, projects: ['other'] }, repo_workspaces: { other: ['w1'] } }),
      // Choosing a box for a project chat needs you to administer it (the server
      // 403s otherwise), and a directed-only box is offered, labelled.
      fleetRunner('e', { name: 'Epsilon', status: 'online', can_administer: false, capabilities: { sessions: true, projects: ['acme'] }, repo_workspaces: { acme: ['w1'] } }),
      fleetRunner('f', { name: 'Test', status: 'online', directed: true, capabilities: { sessions: true, projects: ['acme'] }, repo_workspaces: { acme: ['w1'] } }),
    ])

    renderPanel([])

    // Flaky for a reason no timeout could fix: a longer budget, a longer
    // per-await wait or a click inside act() all miss the actual mechanism.
    //
    // The trigger is `disabled={creating || (agents.length === 0 && projects.length === 0)}`.
    // This test renders with agents=[], so the button is disabled until
    // listRunners() resolves and fills the repo choices. findByText('New session')
    // resolves the moment the TEXT exists — which is the first render, while
    // the button is still disabled. Clicking a disabled button is a no-op:
    // the menu never opens, and 'acme' can never render.
    //
    // So it was a race between listRunners() settling and the test clicking,
    // which is why it only lost on a loaded CI box, and why raising budgets
    // could never help: by the time anything started waiting, the single
    // click had already been swallowed and nothing would re-issue it.
    //
    // The siblings don't flake because they pass a non-empty `agents` prop,
    // which makes the trigger enabled on the very first render.
    //
    // Fix: wait on the CONDITION that makes the click meaningful (the button
    // being enabled) rather than on the text being present.
    const newChatButton = () => screen.getByText('New session').closest('button')!
    await waitFor(() => expect(newChatButton().disabled).toBe(false))
    await openMenu(newChatButton())

    const acme = await screen.findByText('acme')
    await act(async () => {
      fireEvent.click(acme)
    })

    const select = (await screen.findByTestId('run-on-select')) as HTMLSelectElement
    await waitFor(() => expect(listRunners).toHaveBeenCalled())
    await waitFor(() =>
      expect(Array.from(select.options).map((o) => o.textContent)).toEqual(['Auto', '● Alpha', '● Test · directed only']),
    )
  })
})

function chatSession(id: string, overrides: Partial<ChatSession> = {}): ChatSession {
  return makeSession({
    id,
    agent_slug: 'echo',
    title: `Chat ${id}`,
    created_at: '2026-07-29T00:00:00Z',
    last_activity_at: '2026-07-29T00:00:00Z',
    runner_name: 'Laptop',
    runner_online: true,
    runner_status: 'online',
    ...overrides,
  })
}

// Sending to a paused/offline runner does not fail — it queues until that box
// comes back — so a chat on one must not sit in the list looking sendable.
describe('ChatSessionsPanel — sessions on a parked runner', () => {
  it('hides them by default and says how many, and why', async () => {
    listRunners.mockResolvedValue([])
    listSessions.mockResolvedValue([
      chatSession('live', { title: 'Live one' }),
      chatSession('parked', { title: 'Parked one', runner_online: false, runner_status: 'paused' }),
    ])

    renderPanel([agent()])

    expect(await screen.findByText('Live one')).toBeTruthy()
    expect(screen.queryByText('Parked one')).toBeNull()
    const summary = screen.getByTestId('parked-summary')
    expect(summary.textContent).toContain('1 hidden — runner paused')
    // …and it has to LOOK like the control it always was. Set as dim caption
    // text it read as an explanation of an absence rather than the way to undo
    // it, while withholding most of the list.
    expect(summary.textContent).toContain('Show them')
  })

  it('reveals them dimmed, with the reason on the row, when Show offline is on', async () => {
    listRunners.mockResolvedValue([])
    listSessions.mockResolvedValue([
      chatSession('live', { title: 'Live one' }),
      chatSession('parked', { title: 'Parked one', runner_online: false, runner_status: 'paused' }),
    ])

    renderPanel([agent()])
    fireEvent.click(await screen.findByTestId('toggle-offline'))

    expect(await screen.findByText('Parked one')).toBeTruthy()
    const row = screen.getByTestId('session-parked-parked')
    expect(row.className).toContain('opacity-60')
    expect(row.textContent).toContain('Computer paused')
    const status = screen.getByTestId('session-status-parked')
    expect(status.getAttribute('data-tone')).toBe('held')
    expect(status.textContent).toBe('Computer paused')
  })

  it('still offers the reveal toggle when EVERY session is parked', async () => {
    // The sort row used to render only for >1 session, so a lone parked chat
    // would hide with no control left on screen to bring it back.
    listRunners.mockResolvedValue([])
    listSessions.mockResolvedValue([
      chatSession('only', { title: 'Only one', runner_online: false, runner_status: 'disconnected' }),
    ])

    renderPanel([agent()])

    expect(await screen.findByText('No sessions on a live runner')).toBeTruthy()
    fireEvent.click(screen.getByTestId('toggle-offline'))
    expect(await screen.findByText('Only one')).toBeTruthy()
  })

  it('keeps an unbound web chat visible — it has no runner to be offline', async () => {
    listRunners.mockResolvedValue([])
    listSessions.mockResolvedValue([
      chatSession('web', {
        title: 'Fresh chat',
        origin: 'web',
        runner_name: null,
        runner_online: null,
        runner_status: null,
      }),
    ])

    renderPanel([agent()])

    expect(await screen.findByText('Fresh chat')).toBeTruthy()
    expect(screen.queryByTestId('parked-summary')).toBeNull()
  })
})

describe('ChatSessionsPanel — status column', () => {
  it('shows each session in the shared precedence, with a stable test id and tone', async () => {
    listRunners.mockResolvedValue([])
    listSessions.mockResolvedValue([
      chatSession('ask', { title: 'Asking', running: true, waiting_on_you: true }),
      chatSession('run', { title: 'Running', running: true, last_activity_at: new Date().toISOString() }),
      chatSession('quiet', { title: 'Quiet' }),
    ])

    renderPanel([agent()])
    await screen.findByText('Asking')

    const tone = (id: string) => screen.getByTestId(`session-status-${id}`).getAttribute('data-tone')
    expect(tone('ask')).toBe('asking')
    expect(screen.getByTestId('session-status-ask').textContent).toBe('Waiting on you')
    expect(tone('run')).toBe('running')
    expect(tone('quiet')).toBe('idle')
  })

  it('names the requested runner of a chat that has not started yet', async () => {
    listRunners.mockResolvedValue([])
    listSessions.mockResolvedValue([
      chatSession('fresh', {
        title: 'Fresh',
        origin: 'web',
        runner_name: null,
        runner_online: null,
        runner_status: null,
        requested_runner_name: 'Laptop',
      }),
    ])

    renderPanel([agent()])
    expect(await screen.findByText('→ Laptop')).toBeTruthy()
  })

  it('says where a session runs, with the runner name in the tooltip', async () => {
    listRunners.mockResolvedValue([])
    listSessions.mockResolvedValue([
      chatSession('lap', { title: 'On a laptop', runner_location: 'local', runner_owner_name: 'Jo Jackson' }),
      chatSession('sky', { title: 'In the cloud', runner_name: 'cloud-ec2-live', runner_location: 'cloud' }),
    ])

    renderPanel([agent()])
    await screen.findByText('On a laptop')
    const lap = screen.getByTestId('session-runs-in-lap')
    expect(lap.textContent).toBe("Jo Jackson's computer")
    expect(lap.getAttribute('title')).toBe('Runner: Laptop')
    expect(screen.getByTestId('session-runs-in-sky').textContent).toBe('Canopy cloud')
  })

  it("does not say where it runs to a member: \"Jo's computer\" on every row reads as Jo doing the work", async () => {
    operator.current = false
    try {
      listRunners.mockResolvedValue([])
      listSessions.mockResolvedValue([
        chatSession('lap', { title: 'On a laptop', runner_location: 'local', runner_owner_name: 'Jo Jackson' }),
      ])
      renderPanel([agent()])
      await screen.findByText('On a laptop')
      expect(screen.queryByTestId('session-runs-in-lap')).toBeNull()
      expect(screen.queryByText("Jo Jackson's computer")).toBeNull()
    } finally {
      operator.current = true
    }
  })

  it('marks a discovered session for an operator only', async () => {
    listRunners.mockResolvedValue([])
    listSessions.mockResolvedValue([chatSession('d', { title: 'Found on a runner', origin: 'runner' })])
    renderPanel([agent()])
    await screen.findByText('Found on a runner')
    expect(screen.getByText('· discovered')).toBeTruthy()
    cleanup()
    forgetListed()
    operator.current = false
    try {
      renderPanel([agent()])
      await screen.findByText('Found on a runner')
      expect(screen.queryByText(/discovered/)).toBeNull()
    } finally {
      operator.current = true
    }
  })
})

describe('ChatSessionsPanel — close a session', () => {
  it('closes an idle session without asking', async () => {
    listRunners.mockResolvedValue([])
    listSessions.mockResolvedValue([chatSession('s1', { running: false })])
    closeSession.mockResolvedValue({ ok: true, closing: false, reason: '' })

    renderPanel([agent()])

    const btn = await screen.findByTestId('close-session-s1')
    await act(async () => {
      fireEvent.click(btn)
    })
    expect(closeSession).toHaveBeenCalledWith('s1')
  })

  it('asks first when the agent is mid-turn', async () => {
    listRunners.mockResolvedValue([])
    listSessions.mockResolvedValue([chatSession('s1', { running: true })])
    closeSession.mockResolvedValue({ ok: true, closing: true, reason: '' })
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false)

    renderPanel([agent()])

    const btn = await screen.findByTestId('close-session-s1')
    await act(async () => {
      fireEvent.click(btn)
    })
    expect(confirm).toHaveBeenCalled()
    expect(closeSession).not.toHaveBeenCalled()
  })

  it('does not navigate into the chat when Close is clicked', async () => {
    listRunners.mockResolvedValue([])
    listSessions.mockResolvedValue([chatSession('s1')])
    closeSession.mockResolvedValue({ ok: true, closing: false, reason: '' })

    renderPanel([agent()])

    const btn = await screen.findByTestId('close-session-s1')
    expect(btn.closest('a')).toBeNull()
  })
})

/** Open a row's transfer menu, and keep it open. On a loaded CI runner one click
 *  on the trigger once left it closed (`aria-expanded="false"`, no picker, after a
 *  5 s wait — run 39278903566) while it never failed locally; the click is
 *  re-sent, against the trigger as it is NOW, only while the menu still reads
 *  closed, so an open menu is never toggled shut. */
async function openTransferMenu(id: string) {
  await screen.findByTestId(`transfer-session-${id}`)
  await waitFor(() => {
    const trigger = screen.getByTestId(`transfer-session-${id}`)
    if (trigger.getAttribute('aria-expanded') !== 'true') fireEvent.click(trigger)
    expect(screen.getByTestId('transfer-runner-select')).toBeTruthy()
  })
}

describe('ChatSessionsPanel — transfer a session', () => {
  // A once-value a failed test never consumed would leak into the next test.
  afterEach(() => listSessions.mockReset())

  it('transfers to the picked runner and reports a move', async () => {
    listSessions.mockResolvedValueOnce([chatSession('s1', { runner_name: 'Laptop' })])
    listRunners.mockResolvedValue([fleetRunner('b', { name: 'Cloud' })])
    transferSession.mockResolvedValue({
      session_id: 's1', runner: 'Cloud', transferred_from: 'Laptop', index_offset: 1,
      turn_id: 't1', status: 'moved', request_id: null, approvers: [],
    })
    listSessions.mockResolvedValueOnce([chatSession('s1', { runner_name: 'Cloud' })])

    renderPanel([agent()])

    await openTransferMenu('s1')
    const select = screen.getByTestId('transfer-runner-select') as HTMLSelectElement
    await screen.findByRole('option', { name: 'Cloud' })  // runners load on open
    fireEvent.change(select, { target: { value: 'b' } })
    await act(async () => {
      fireEvent.click(screen.getByText('Transfer'))
    })

    expect(transferSession).toHaveBeenCalledWith('s1', 'b', '')
    expect(await screen.findByText('Moved to Cloud.')).toBeTruthy()
  })

  it('disables the transfer trigger for an unbound session', async () => {
    listRunners.mockResolvedValue([])
    listSessions.mockResolvedValue([chatSession('s1', { runner_name: null, origin: 'web' })])

    renderPanel([agent()])

    const trigger = (await screen.findByTestId('transfer-session-s1')) as HTMLButtonElement
    expect(trigger.disabled).toBe(true)
  })

  it('shows a member neither the runner nor the transfer control', async () => {
    operator.current = false
    try {
      listRunners.mockResolvedValue([])
      listSessions.mockResolvedValue([chatSession('s1', { runner_name: 'cloud-ec2-9', origin: 'web', can_transfer: false })])

      renderPanel([agent()])

      await screen.findByTestId('session-status-s1')
      expect(screen.queryByTestId('transfer-session-s1')).toBeNull()
      expect(screen.queryByText(/cloud-ec2-9/)).toBeNull()
    } finally {
      operator.current = true
    }
  })
})

describe('ChatSessionsPanel — who may transfer', () => {
  afterEach(() => listSessions.mockReset())

  it("offers Transfer to a writer who is not an operator (the server's may_move)", async () => {
    operator.current = false
    try {
      listRunners.mockResolvedValue([])
      listSessions.mockResolvedValue([chatSession('s1', { runner_name: 'Laptop', can_transfer: true })])
      renderPanel([agent()])
      expect(await screen.findByTestId('transfer-session-s1')).toBeTruthy()
    } finally {
      operator.current = true
    }
  })

  it('hides Transfer from an operator the server says may not move it', async () => {
    listRunners.mockResolvedValue([])
    listSessions.mockResolvedValue([chatSession('s1', { runner_name: 'Laptop', can_transfer: false })])
    renderPanel([agent()])
    await screen.findByTestId('session-status-s1')
    expect(screen.queryByTestId('transfer-session-s1')).toBeNull()
  })
})

describe('ChatSessionsPanel — empty states', () => {
  it('says "You need an agent first" when there are zero agents and zero sessions', async () => {
    listRunners.mockResolvedValue([])
    listSessions.mockResolvedValue([])

    renderPanel([])

    expect(await screen.findByText('No sessions yet')).toBeTruthy()
    expect(screen.getByText('You need an agent first')).toBeTruthy()
  })

  it('says "Pick an agent from New session above" when there are agents but zero sessions', async () => {
    listRunners.mockResolvedValue([])
    listSessions.mockResolvedValue([])

    renderPanel([agent()])

    expect(await screen.findByText('No sessions yet')).toBeTruthy()
    expect(screen.getByText('Pick an agent from "New session" above to start one.')).toBeTruthy()
    expect(screen.queryByText('You need an agent first')).toBeNull()
  })

  it('says "Pick an agent from New session above" when there are repos but zero agents and zero sessions', async () => {
    listRunners.mockResolvedValue([
      fleetRunner('a', { name: 'Alpha', status: 'online', capabilities: { sessions: true, projects: ['acme'] }, repo_workspaces: { acme: ['w1'] } }),
    ])
    listSessions.mockResolvedValue([])

    renderPanel([])

    expect(await screen.findByText('No sessions yet')).toBeTruthy()
    expect(screen.getByText('Pick an agent from "New session" above to start one.')).toBeTruthy()
    expect(screen.queryByText('You need an agent first')).toBeNull()
  })

  it('preserves the "No sessions on a live runner" message when all sessions are parked', async () => {
    listRunners.mockResolvedValue([])
    listSessions.mockResolvedValue([
      chatSession('parked', { runner_online: false, runner_status: 'paused' }),
    ])

    renderPanel([agent()])

    expect(await screen.findByText('No sessions on a live runner')).toBeTruthy()
    expect(screen.queryByText('No sessions yet')).toBeNull()
  })
})

describe('ChatSessionsPanel — coming back to the list', () => {
  afterEach(() => listSessions.mockReset())

  it('shows the rows before the fleet read finishes', async () => {
    const fleet = deferred<RunnerOut[]>()
    listRunners.mockReturnValue(fleet.promise)
    listSessions.mockResolvedValue([chatSession('s1', { title: 'First chat' })])

    renderPanel([agent()])

    expect(await screen.findByText('First chat')).toBeTruthy()
    fleet.resolve([])
  })

  it('paints the last list at once on a remount while the refresh is in flight', async () => {
    listRunners.mockResolvedValue([])
    listSessions.mockResolvedValueOnce([chatSession('s1', { title: 'First chat' })])
    const first = renderPanel([agent()])
    await screen.findByText('First chat')
    first.unmount()

    const refresh = deferred<ChatSession[]>()
    listSessions.mockReturnValueOnce(refresh.promise)
    renderPanel([agent()])

    expect(screen.getByText('First chat')).toBeTruthy()
    expect(screen.queryByText('Loading sessions…')).toBeNull()
    await act(async () => {
      refresh.resolve([chatSession('s2', { title: 'Second chat' })])
    })
    expect(await screen.findByText('Second chat')).toBeTruthy()
  })

  it('marks listed rows so opening one skips the private-conversation read', async () => {
    const { knownNotPrivate } = await import('@/pages/chat/sessionCache')
    listRunners.mockResolvedValue([])
    listSessions.mockResolvedValue([chatSession('plain'), chatSession('sealed', { sensitive: true })])

    renderPanel([agent()])

    await waitFor(() => expect(knownNotPrivate('plain')).toBe(true))
    expect(knownNotPrivate('sealed')).toBe(false)
  })
})

describe('ChatSessionsPanel — Started by me', () => {
  // jsdom here exposes a `localStorage` whose methods are missing (see
  // ideHooks.test.ts), so a plain map stands in, fresh for every test.
  let store: Map<string, string>
  beforeEach(() => {
    store = new Map()
    vi.stubGlobal('localStorage', {
      getItem: (k: string) => store.get(k) ?? null,
      setItem: (k: string, v: string) => void store.set(k, v),
    })
  })
  afterEach(() => vi.unstubAllGlobals())

  it('leaves out sessions you did not start, and remembers the choice', async () => {
    listRunners.mockResolvedValue([])
    listSessions.mockResolvedValue([
      chatSession('mine', { title: 'My chat', started_by_you: true }),
      chatSession('theirs', { title: 'Their chat', started_by_you: false }),
    ])

    renderPanel([agent()])
    expect(await screen.findByText('Their chat')).toBeTruthy()

    fireEvent.click(screen.getByTestId('toggle-mine-only'))
    expect(screen.getByText('My chat')).toBeTruthy()
    expect(screen.queryByText('Their chat')).toBeNull()
    expect(store.get('canopy.sessions.mineOnly')).toBe('1')
  })

  it('says so, with a way back, when none are yours', async () => {
    store.set('canopy.sessions.mineOnly', '1')
    listRunners.mockResolvedValue([])
    listSessions.mockResolvedValue([chatSession('theirs', { title: 'Their chat', started_by_you: false })])

    renderPanel([agent()])
    expect(await screen.findByText('None of these sessions were started by you')).toBeTruthy()
    fireEvent.click(screen.getByText('Show all 1'))
    expect(await screen.findByText('Their chat')).toBeTruthy()
  })
})

describe('ChatSessionsPanel — agent filter', () => {
  const calls = () => listSessions.mock.calls as unknown as [string, { agent?: string }][]

  function Where() {
    const loc = useLocation()
    return <div data-testid="where">{loc.search}</div>
  }

  function renderAt(url: string, agents: AgentOut[]) {
    return renderWithRouter(
      <>
        <ChatSessionsPanel agents={agents} />
        <Where />
      </>,
      { at: url },
    )
  }

  it('reads ?agent= from the URL and lists only that agent’s sessions', async () => {
    listRunners.mockResolvedValue([])
    listSessions.mockResolvedValue([chatSession('h', { title: 'Hal chat', agent_slug: 'hal' })])

    renderAt('/sessions?agent=hal', [agent(), agent({ slug: 'hal', name: 'Hal' })])
    expect(await screen.findByText('Hal chat')).toBeTruthy()
    expect(calls().at(-1)?.[1].agent).toBe('hal')
    expect((screen.getByTestId('sessions-agent-filter') as HTMLSelectElement).value).toBe('hal')
  })

  it('keeps the choice in the URL, and "All agents" clears it', async () => {
    listRunners.mockResolvedValue([])
    listSessions.mockResolvedValue([chatSession('a', { title: 'A chat' })])

    renderAt('/sessions', [agent(), agent({ slug: 'hal', name: 'Hal' })])
    await screen.findByText('A chat')
    expect(calls().at(-1)?.[1].agent).toBeUndefined()

    fireEvent.change(screen.getByTestId('sessions-agent-filter'), { target: { value: 'hal' } })
    await waitFor(() => expect(screen.getByTestId('where').textContent).toBe('?agent=hal'))
    await waitFor(() => expect(calls().at(-1)?.[1].agent).toBe('hal'))

    fireEvent.change(screen.getByTestId('sessions-agent-filter'), { target: { value: '' } })
    await waitFor(() => expect(screen.getByTestId('where').textContent).toBe(''))
  })

  it("does not paint a poll's rows after the filter changed under it", async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    try {
      listRunners.mockResolvedValue([])
      listSessions.mockResolvedValue([chatSession('a', { title: 'A chat' })])
      renderAt('/sessions', [agent(), agent({ slug: 'hal', name: 'Hal' })])
      await screen.findByText('A chat')

      // The 20s poll starts under "All agents" and is still out…
      const poll = deferred<ChatSession[]>()
      listSessions.mockImplementationOnce(() => poll.promise)
      await act(async () => {
        vi.advanceTimersByTime(20_000)
      })
      await waitFor(() => expect(calls().at(-1)?.[1].agent).toBeUndefined())

      // …when the reader picks Hal, whose list lands first.
      listSessions.mockResolvedValue([chatSession('h', { title: 'Hal chat', agent_slug: 'hal' })])
      fireEvent.change(screen.getByTestId('sessions-agent-filter'), { target: { value: 'hal' } })
      expect(await screen.findByText('Hal chat')).toBeTruthy()

      await act(async () => {
        poll.resolve([chatSession('a', { title: 'A chat' })])
      })
      expect(screen.queryByText('A chat')).toBeNull()
      expect(screen.getByText('Hal chat')).toBeTruthy()
    } finally {
      vi.useRealTimers()
    }
  })

  it('says when the agent has no sessions, with a way back', async () => {
    listRunners.mockResolvedValue([])
    listSessions.mockResolvedValue([])

    renderAt('/sessions?agent=hal', [agent(), agent({ slug: 'hal', name: 'Hal' })])
    expect(await screen.findByText('No sessions with Hal')).toBeTruthy()
    fireEvent.click(screen.getByText('Show every agent’s'))
    await waitFor(() => expect(screen.getByTestId('where').textContent).toBe(''))
  })
})

describe('ChatSessionsPanel — one email to a team', () => {
  it('is one row until it is opened, then a row per agent', async () => {
    const bundle = { key: 'k1', address: 'virtual-board@dimagi.ai', team: 'Virtual board' }
    listRunners.mockResolvedValue([])
    listSessions.mockResolvedValue([
      chatSession('b', { title: 'Fwd: Q3', agent_slug: 'echo', bundle }),
      chatSession('x', { title: 'Something else' }),
      chatSession('e', { title: 'Fwd: Q3', agent_slug: 'hal', bundle }),
    ])
    renderPanel([agent(), agent({ slug: 'hal', name: 'Hal' })])

    const header = await screen.findByTestId('session-bundle:k1')
    expect(header.textContent).toContain('Virtual board · Fwd: Q3')
    expect(header.textContent).toContain('Echo:')
    expect(header.textContent).toContain('Hal:')
    const links = () => screen.getAllByRole('link').map((l) => l.getAttribute('href')).filter((h) => /sessions\/[be]$/.test(h ?? ''))
    expect(screen.getByText('Something else')).toBeTruthy()
    expect(screen.queryAllByRole('link').some((l) => /sessions\/[be]$/.test(l.getAttribute('href') ?? ''))).toBe(false)

    fireEvent.click(header)
    expect(links()).toHaveLength(2)
  })
})

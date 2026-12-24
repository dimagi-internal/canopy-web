// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { openMenu } from '@/testing/interact'

import type { AgentOut } from '@/api/agents'
import type { RunnerOut } from '@/api/harness'
import { makeAgent, makeRunner, makeSession } from '@/testing/factories'
import type * as ChatApi from '@/api/chat'
import type * as AgentsApi from '@/api/agents'
import type * as HarnessApi from '@/api/harness'
import { partial } from '@/testing/partial'

const createSession = vi.fn<typeof ChatApi.createSession>()
const getAgentPinnableRunners = vi.fn<typeof AgentsApi.getAgentPinnableRunners>(() => Promise.resolve([]))
const getAgentRoutePreview = vi.fn<typeof AgentsApi.getAgentRoutePreview>(() => Promise.resolve(partial({ summary: 'Goes to cloud-2, from ACE\'s runner order' })))

vi.mock(import('@/api/chat'), () => ({ createSession }))
vi.mock(import('@/api/agents'), () => ({ getAgentPinnableRunners, getAgentRoutePreview }))
vi.mock(import('@/api/harness'), () => ({ listRunners: vi.fn<typeof HarnessApi.listRunners>(() => Promise.resolve([])) }))
// Which runner an agent runs on is an operator control.
const operator = { current: true }
vi.mock('@/workspace/useOperatorCheck', () => ({ useOperatorCheck: () => () => operator.current }))

const { NewChatMenu } = await import('./NewChatMenu')
const { renderWithRouter, withRouter } = await import('@/testing/render')

const ace = makeAgent({ id: 2, slug: 'ace', name: 'ACE', display_name: 'ACE', workspace: 'dimagi' })
const hal = makeAgent({ workspace: 'dimagi' })

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
  operator.current = true
})

describe('NewChatMenu — Run on is for operators', () => {
  it("does not list runner names to a member asking an agent: Auto, with the Ask button", async () => {
    operator.current = false
    createSession.mockResolvedValue(makeSession({ id: 'new', workspace: 'dimagi' }))
    renderWithRouter(<NewChatMenu agents={[ace]} runners={[]} target={{ kind: 'agent', agent: ace }} label="" title="New" onError={vi.fn()} onCreated={vi.fn()} />)
    await openMenu(screen.getByTitle('New'))
    await screen.findByTestId('run-on-picker')
    expect(screen.queryByTestId('run-on-select')).toBeNull()
    expect(screen.queryByTestId('run-on-auto')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Ask ACE' }))
    await waitFor(() => expect(createSession).toHaveBeenCalled())
  })
})

describe('NewChatMenu with a target (/ide per-project +)', () => {
  it('opens on the Run-on step for that agent and starts a session with it', async () => {
    createSession.mockResolvedValue(makeSession({ id: 'new', workspace: 'dimagi' }))
    const onCreated = vi.fn()
    renderWithRouter(
      <NewChatMenu
        agents={[ace, hal]}
        runners={[]}
        target={{ kind: 'agent', agent: ace }}
        label=""
        title="New session with ace"
        onError={vi.fn()}
        onCreated={onCreated}
      />,
    )
    await openMenu(screen.getByLabelText('New session with ace'))
    expect(await screen.findByTestId('run-on-picker')).toBeTruthy()
    expect(screen.queryByText('Hal')).toBeNull()
    expect(screen.queryByText('Back')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Ask ACE' }))
    await waitFor(() => expect(onCreated).toHaveBeenCalled())
    expect(createSession).toHaveBeenCalledWith({ agentSlug: 'ace', workspace: 'dimagi', runnerId: undefined })
  })

  it('starts a repo session for a project target', async () => {
    createSession.mockResolvedValue(makeSession({ id: 'new', workspace: 'dimagi' }))
    renderWithRouter(
      <NewChatMenu
        agents={[]}
        runners={[]}
        target={{ kind: 'project', project: { slug: 'canopy-web', workspace: 'dimagi' } }}
        label=""
        title="New session with canopy-web"
        onError={vi.fn()}
        onCreated={vi.fn()}
      />,
    )
    await openMenu(screen.getByLabelText('New session with canopy-web'))
    fireEvent.click(await screen.findByText('Start session'))
    await waitFor(() =>
      expect(createSession).toHaveBeenCalledWith({ project: 'canopy-web', workspace: 'dimagi', runnerId: undefined }),
    )
  })
})

describe('NewChatMenu agent CLI choice', () => {
  async function open(agent: AgentOut) {
    renderWithRouter(
      <NewChatMenu agents={[agent]} runners={[]} target={{ kind: 'agent', agent }} label=""
                   title="New chat" onError={vi.fn()} onCreated={vi.fn()} />,
    )
    await openMenu(screen.getByLabelText('New chat'))
  }

  it('offers no choice to an agent set up for one CLI', async () => {
    await open({ ...ace, clis: ['claude-code'] } as AgentOut)
    expect(await screen.findByTestId('run-on-picker')).toBeTruthy()
    expect(screen.queryByTestId('new-chat-cli')).toBeNull()
  })

  it('starts the chat on the CLI picked, the default sending none', async () => {
    createSession.mockResolvedValue(makeSession({ id: 'new', workspace: 'dimagi' }))
    await open({ ...ace, clis: ['claude-code', 'codex'] } as AgentOut)
    const select = (await screen.findByTestId('new-chat-cli')) as HTMLSelectElement
    expect(Array.from(select.options).map((o) => o.text)).toEqual(['Claude Code (default)', 'Codex'])
    fireEvent.change(select, { target: { value: 'codex' } })
    fireEvent.click(screen.getByRole('button', { name: 'Ask ACE' }))
    await waitFor(() => expect(createSession).toHaveBeenCalledWith(
      { agentSlug: 'ace', workspace: 'dimagi', runnerId: undefined, cli: 'codex' }))
  })
})

describe('NewChatMenu says what Auto does', () => {
  it('says where Auto would go as the picker hover hint (no line of text), and drops it once a runner is picked', async () => {
    getAgentPinnableRunners.mockResolvedValueOnce([
      { runner_id: 'r1', runner_name: 'jj-mbp', kind: 'emdash', online: true, ready: true, rank: null },
    ] as never)
    renderWithRouter(
      <NewChatMenu agents={[ace]} runners={[]} target={{ kind: 'agent', agent: ace }} label=""
                   title="New chat" onError={vi.fn()} onCreated={vi.fn()} />,
    )
    await openMenu(screen.getByLabelText('New chat'))
    const select = (await screen.findByTestId('run-on-select')) as HTMLSelectElement
    await waitFor(() => expect(select.title).toBe('Auto: Goes to cloud-2, from ACE\'s runner order'))
    expect(screen.queryByText(/Goes to cloud-2/)).toBeNull()
    await waitFor(() => expect(select.options.length).toBe(2))
    fireEvent.change(select, { target: { value: 'r1' } })
    expect(select.title).toBe('')
  })
})

describe('NewChatMenu keeps the "Run on" list still while it is open', () => {
  const box = (id: string, name: string) => makeRunner({
    id, name, status: 'online', can_administer: true,
    capabilities: { sessions: true, projects: ['canopy-web'] },
    repo_workspaces: { 'canopy-web': ['dimagi'] },
  })

  it('a re-polled fleet in another order neither reorders the options nor moves the pick', async () => {
    createSession.mockResolvedValue(makeSession({ id: 'new', workspace: 'dimagi' }))
    const target = { kind: 'project' as const, project: { slug: 'canopy-web', workspace: 'dimagi' } }
    const menu = (runners: RunnerOut[]) => withRouter(
      <NewChatMenu agents={[]} runners={runners} target={target} label="" title="New session"
                   onError={vi.fn()} onCreated={vi.fn()} />,
    )
    // /api/runners/ comes back in heartbeat order, which changes poll to poll.
    const { rerender } = render(menu([box('z', 'cloud-zdr-1'), box('j', 'jj-mbp-cdp'), box('e', 'cloud-ec2-live')]))
    await openMenu(screen.getByLabelText('New session'))
    const select = (await screen.findByTestId('run-on-select')) as HTMLSelectElement
    const labels = () => Array.from(select.options).map((o) => o.textContent)
    expect(labels()).toEqual(['Auto', '● cloud-ec2-live', '● cloud-zdr-1', '● jj-mbp-cdp'])
    fireEvent.change(select, { target: { value: 'j' } })

    rerender(menu([box('j', 'jj-mbp-cdp'), box('e', 'cloud-ec2-live'), box('z', 'cloud-zdr-1')]))
    expect(labels()).toEqual(['Auto', '● cloud-ec2-live', '● cloud-zdr-1', '● jj-mbp-cdp'])
    expect(select.options[select.selectedIndex].textContent).toBe('● jj-mbp-cdp')
    fireEvent.click(screen.getByText('Start session'))
    await waitFor(() => expect(createSession).toHaveBeenCalledWith(
      { project: 'canopy-web', workspace: 'dimagi', runnerId: 'j' }))
  })
})

describe('NewChatMenu as the one agent picker', () => {
  it('is the same picker behind a plain "New session" (Sessions, the feed, /ide)', async () => {
    renderWithRouter(<NewChatMenu agents={[ace, hal]} runners={[]} onError={vi.fn()} />)
    await openMenu(screen.getByRole('button', { name: /New session/ }))
    expect(await screen.findByText('Which agent?')).toBeTruthy()
    fireEvent.click(screen.getByText('Hal'))
    expect(await screen.findByRole('button', { name: 'Ask Hal' })).toBeTruthy()
  })


  it('asks which agent, and its button names the agent it starts with', async () => {
    createSession.mockResolvedValue(makeSession({ id: 'new', workspace: 'dimagi' }))
    const onCreated = vi.fn()
    renderWithRouter(<NewChatMenu agents={[ace, hal]} runners={[]} label="Ask an agent" onError={vi.fn()} onCreated={onCreated} />)
    await openMenu(screen.getByRole('button', { name: /Ask an agent/ }))
    expect(await screen.findByText('Which agent?')).toBeTruthy()
    fireEvent.click(screen.getByText('Hal'))
    fireEvent.click(await screen.findByRole('button', { name: 'Ask Hal' }))
    await waitFor(() => expect(onCreated).toHaveBeenCalled())
    expect(createSession).toHaveBeenCalledWith({ agentSlug: 'hal', workspace: 'dimagi', runnerId: undefined })
  })
})

describe('NewChatMenu offers general-purpose agents only', () => {
  const advisor = makeAgent({ id: 3, slug: 'paul-graham-ai', name: 'Paul Graham AI', workspace: 'dimagi', general_purpose: false })

  it('leaves a specialist out of "Which agent?"', async () => {
    renderWithRouter(<NewChatMenu agents={[ace, advisor, hal]} runners={[]} onError={vi.fn()} />)
    await openMenu(screen.getByRole('button', { name: /New session/ }))
    expect(await screen.findByText('Which agent?')).toBeTruthy()
    expect(screen.getByText('Hal')).toBeTruthy()
    expect(screen.queryByText('Paul Graham AI')).toBeNull()
  })

  it('still starts a session with the specialist when opened on it (its own page)', async () => {
    createSession.mockResolvedValue(makeSession({ id: 'new', workspace: 'dimagi' }))
    const onCreated = vi.fn()
    renderWithRouter(
      <NewChatMenu agents={[advisor]} runners={[]} target={{ kind: 'agent', agent: advisor }} label="" title="Ask PG" onError={vi.fn()} onCreated={onCreated} />,
    )
    await openMenu(screen.getByTitle('Ask PG'))
    fireEvent.click(await screen.findByRole('button', { name: 'Ask Paul Graham AI' }))
    await waitFor(() => expect(onCreated).toHaveBeenCalled())
    expect(createSession).toHaveBeenCalledWith({ agentSlug: 'paul-graham-ai', workspace: 'dimagi', runnerId: undefined })
  })
})

describe('NewChatMenu offers a runner fleet as one choice', () => {
  const member = (id: string, instance: string, extra: Record<string, unknown> = {}) => ({
    runner_id: id, runner_name: `dimagi-fleet-1-${instance}`, kind: 'cloud', online: true, ready: true,
    rank: 0, fleet_id: 'f1', fleet_name: 'dimagi-fleet-1', instance_id: `i-${instance}`, in_service: true, ...extra,
  })

  async function openAce() {
    renderWithRouter(
      <NewChatMenu agents={[ace]} runners={[]} target={{ kind: 'agent', agent: ace }} label=""
                   title="New chat" onError={vi.fn()} onCreated={vi.fn()} />,
    )
    await openMenu(screen.getByLabelText('New chat'))
  }

  it('lists the fleet once, never its spare or leaving machines, and starts on the fleet', async () => {
    createSession.mockResolvedValue(makeSession({ id: 'new', workspace: 'dimagi' }))
    getAgentPinnableRunners.mockResolvedValueOnce([
      member('m1', '0728ee16060fbf524'),
      member('m2', '064104f5fb1d50fe9'),
      member('m3', '022d62f0457d97855', { in_service: false, online: false }),
      { runner_id: 'r1', runner_name: 'jj-mbp', kind: 'emdash', online: true, ready: true, rank: null,
        fleet_id: null, fleet_name: '', instance_id: '', in_service: true },
    ] as never)
    await openAce()
    const select = (await screen.findByTestId('run-on-select')) as HTMLSelectElement
    await waitFor(() => expect(select.options.length).toBeGreaterThan(1))
    const texts = Array.from(select.options).map((o) => o.text)
    expect(texts.filter((t) => t.includes('dimagi-fleet-1'))).toEqual(['● dimagi-fleet-1 · fleet'])
    expect(texts.some((t) => t.includes('jj-mbp'))).toBe(true)
    fireEvent.change(select, { target: { value: 'fleet:f1' } })
    fireEvent.click(screen.getByRole('button', { name: 'Ask ACE' }))
    await waitFor(() => expect(createSession).toHaveBeenCalledWith(
      expect.objectContaining({ agentSlug: 'ace', fleetId: 'f1', runnerId: undefined })))
  })

  it('lists its machines in service only when asked, to pick one yourself', async () => {
    createSession.mockResolvedValue(makeSession({ id: 'new', workspace: 'dimagi' }))
    getAgentPinnableRunners.mockResolvedValueOnce([
      member('m1', '0728ee16060fbf524'),
      member('m3', '022d62f0457d97855', { in_service: false }),
    ] as never)
    await openAce()
    const select = (await screen.findByTestId('run-on-select')) as HTMLSelectElement
    await waitFor(() => expect(select.options.length).toBe(2))
    fireEvent.click(screen.getByTestId('run-on-machines'))
    const texts = Array.from(select.options).map((o) => o.text.trim())
    expect(texts).toEqual(['Auto', '● dimagi-fleet-1 · fleet', '↳ on 0728ee'])
    fireEvent.change(select, { target: { value: 'm1' } })
    fireEvent.click(screen.getByRole('button', { name: 'Ask ACE' }))
    await waitFor(() => expect(createSession).toHaveBeenCalledWith(
      expect.objectContaining({ runnerId: 'm1', fleetId: undefined })))
  })
})

// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'

import type { AgentRunnerRuleOut } from '@/api/agents'
import { makeRunner } from '@/testing/factories'
import type * as AgentsApi from '@/api/agents'
import type * as HarnessApi from '@/api/harness'

const getAgentRunnerRules = vi.fn<typeof AgentsApi.getAgentRunnerRules>()
const saveAgentRunnerRules = vi.fn<typeof AgentsApi.saveAgentRunnerRules>()
const listRunners = vi.fn<typeof HarnessApi.listRunners>()

vi.mock(import('@/api/agents'), () => ({ getAgentRunnerRules, saveAgentRunnerRules }))
vi.mock(import('@/api/harness'), () => ({ listRunners }))
// The last row's controls have their own tests; here they only need to render.
vi.mock('@/components/agents/RunnerAssignments', () => ({ RunnerAssignments: () => <div>default-runners</div> }))
vi.mock('@/components/agents/AgentDefaultRunners', () => ({ AgentDefaultRunners: () => <div>default-runners</div> }))

const { AgentRouting } = await import('./AgentRouting')

const fleet = [
  makeRunner({ id: 'r-cloud', name: 'cloud-1', kind: 'cloud', flags: ['sensitive_data'] }),
  makeRunner({ id: 'r-mbp', name: 'jj-mbp' }),
]

function rule(over: Partial<AgentRunnerRuleOut>): AgentRunnerRuleOut {
  return {
    source: 'email', actor: '', rank: 0, runner_id: 'r-cloud', runner_name: 'cloud-1',
    kind: 'cloud', strict: false, online: true, ready: true, enabled: true, queued_count: 0, warning: '',
    ...over,
  }
}

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

async function mount(rules: AgentRunnerRuleOut[]) {
  getAgentRunnerRules.mockResolvedValue(rules)
  listRunners.mockResolvedValue(fleet)
  saveAgentRunnerRules.mockImplementation(async () => rules)
  render(<AgentRouting agentSlug="eva" />)
  await screen.findByTestId('routing-default-row')
}

describe('AgentRouting', () => {
  it('badges a runner that declares sensitive data, and only that one', async () => {
    await mount([
      rule({ actor: '' }),
      rule({ actor: 'beth@dimagi.com', runner_id: 'r-mbp', runner_name: 'jj-mbp' }),
    ])
    expect(screen.getByTestId('sensitive-data-badge-cloud-1')).toBeTruthy()
    expect(screen.queryByTestId('sensitive-data-badge-jj-mbp')).toBeNull()
  })

  it('lists the rules above the agent\'s own defaults, in evaluation order', async () => {
    await mount([rule({ actor: '' }), rule({ actor: 'beth@dimagi.com' })])
    const rows = screen.getAllByRole('row').map((r) => r.getAttribute('data-testid'))
    // header, then the named rule, then its source's anyone-rule, then the defaults
    expect(rows.slice(1)).toEqual([
      'runner-rule-email-beth@dimagi.com', 'runner-rule-email', 'routing-default-row',
    ])
  })

  it('says what fails on a runner that lacks the agent\'s Google sign-in, on its own rule', async () => {
    getAgentRunnerRules.mockResolvedValue([
      rule({ warning: "cloud-1 does not have Echo's Google sign-in" }),
      rule({ source: 'slack', runner_id: 'r-mbp', runner_name: 'jj-mbp' }),
    ])
    render(<AgentRouting agentSlug="echo" />)
    expect(await screen.findAllByText(/does not have Echo's Google sign-in/)).toHaveLength(1)
  })

  it('has no mode column: mode is the turn-mode table, not routing', async () => {
    await mount([rule({ actor: 'beth@dimagi.com' })])
    expect(screen.queryByRole('columnheader', { name: 'Mode' })).toBeNull()
    expect(within(screen.getByTestId('runner-rule-email-beth@dimagi.com')).queryByRole('combobox', { name: /Mode/ })).toBeNull()
    // the detail sits behind one disclosure
    expect(screen.getByText('How routing works')).toBeTruthy()
  })

  it('draws identical rules for several kinds of work as one row', async () => {
    const jj = { actor: 'jj@dimagi.com', runner_id: 'r-mbp', runner_name: 'jj-mbp' }
    await mount([
      rule({ source: 'api', ...jj }),
      rule({ source: 'canopy_web_chat', ...jj }),
      rule({ source: 'email', ...jj }),
    ])
    const row = screen.getByTestId('runner-rule-api+canopy_web_chat+email-jj@dimagi.com')
    // the trigger words, with the raw source on hover
    expect(within(row).getByText('API').getAttribute('title')).toBe('api')
    expect(within(row).getByText('Web').getAttribute('title')).toBe('canopy_web_chat')
    expect(within(row).getByText('Email')).toBeTruthy()

    // an edit to the row is an edit to every rule under it
    fireEvent.click(within(row).getByRole('radio', { name: 'Wait' }))
    await waitFor(() => expect(saveAgentRunnerRules).toHaveBeenCalled())
    const next = saveAgentRunnerRules.mock.calls[0][2]
    expect(next.map((r) => [r.source, r.strict])).toEqual([
      ['api', true], ['canopy_web_chat', true], ['email', true],
    ])
  })

  it('removes one kind of work from a merged row, and adds another', async () => {
    const jj = { actor: 'jj@dimagi.com', runner_id: 'r-mbp', runner_name: 'jj-mbp' }
    await mount([rule({ source: 'api', ...jj }), rule({ source: 'email', ...jj })])
    const row = screen.getByTestId('runner-rule-api+email-jj@dimagi.com')
    fireEvent.click(within(row).getByRole('button', { name: 'Stop routing Email by this rule' }))
    await waitFor(() => expect(saveAgentRunnerRules).toHaveBeenCalledTimes(1))
    expect(saveAgentRunnerRules.mock.calls[0][2].map((r) => r.source)).toEqual(['api'])
  })

  it('adds a kind of work to a rule, copying its runners and sender', async () => {
    await mount([rule({ actor: 'jj@dimagi.com', runner_id: 'r-mbp', runner_name: 'jj-mbp', strict: true })])
    const row = screen.getByTestId('runner-rule-email-jj@dimagi.com')
    const add = within(row).getByRole('combobox', { name: /Add a kind of work/ }) as HTMLSelectElement
    // a schedule has no sender, so it cannot join a named rule
    expect(Array.from(add.options).map((o) => o.value)).not.toContain('canopy_scheduler')
    fireEvent.change(add, { target: { value: 'canopy_web_chat' } })
    await waitFor(() => expect(saveAgentRunnerRules).toHaveBeenCalled())
    expect(saveAgentRunnerRules.mock.calls[0][2]).toEqual([
      { source: 'email', actor: 'jj@dimagi.com', runnerIds: ['r-mbp'], strict: true },
      { source: 'canopy_web_chat', actor: 'jj@dimagi.com', runnerIds: ['r-mbp'], strict: true },
    ])
  })

  it('adds "email from beth -> cloud" in one step', async () => {
    await mount([])
    fireEvent.click(screen.getByTestId('runner-rules-add-toggle'))
    const form = screen.getByTestId('routing-add-row')
    fireEvent.change(within(form).getByRole('textbox', { name: 'Sender' }), { target: { value: 'beth@dimagi.com' } })
    fireEvent.click(screen.getByTestId('routing-add-submit'))

    await waitFor(() => expect(saveAgentRunnerRules).toHaveBeenCalled())
    expect(saveAgentRunnerRules.mock.calls[0][2]).toEqual([{
      source: 'email', actor: 'beth@dimagi.com', runnerIds: ['r-cloud'], strict: false,
    }])
  })

  it('refuses to add a rule that already exists', async () => {
    await mount([rule({ actor: '' })])
    fireEvent.click(screen.getByTestId('runner-rules-add-toggle'))
    expect((screen.getByTestId('routing-add-submit') as HTMLButtonElement).disabled).toBe(true)
    expect(screen.getByText(/Email from anyone already has a row/)).toBeTruthy()
  })

  it('offers no sender field for scheduled work, which has no sender', async () => {
    await mount([rule({ source: 'canopy_scheduler' })])
    const row = screen.getByTestId('runner-rule-canopy_scheduler')
    expect(within(row).queryByRole('textbox')).toBeNull()
  })
})

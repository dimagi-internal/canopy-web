// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type * as HarnessApi from '@/api/harness'
import { makeRunner } from '@/testing/factories'
import { RunnerDirected } from './RunnerDirected'
import { RunnerEgress } from './RunnerEgress'
import { RunnerFlags } from './RunnerFlags'
import { RunnerName } from './RunnerName'
import { RunnerOnlyAgents } from './RunnerOnlyAgents'
import { RunnerPrivate } from './RunnerPrivate'

// The panels on a runner's Settings tab, each one setting: it shows the runner's
// value, saves a change, hands the saved runner up, and shows a refusal.

const harness = vi.hoisted(() => ({
  getRunnerOnlyAgents: vi.fn<typeof HarnessApi.getRunnerOnlyAgents>(),
  setRunnerDirected: vi.fn<typeof HarnessApi.setRunnerDirected>(),
  setRunnerEgress: vi.fn<typeof HarnessApi.setRunnerEgress>(),
  setRunnerFlags: vi.fn<typeof HarnessApi.setRunnerFlags>(),
  setRunnerName: vi.fn<typeof HarnessApi.setRunnerName>(),
  setRunnerOnlyAgents: vi.fn<typeof HarnessApi.setRunnerOnlyAgents>(),
  setRunnerPrivate: vi.fn<typeof HarnessApi.setRunnerPrivate>(),
}))
vi.mock(import('@/api/harness'), () => harness)

const onChange = vi.fn()

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('RunnerPrivate', () => {
  // The owner chooses who their runner works for from the runner's page — just them
  // (private) or their agents too (shared) — no CLI on the box. Acting as a lower role
  // is a turn's, not a machine's.
  const shared = makeRunner({ name: 'jj-mbp-cdp' })
  const justMe = () => screen.getByRole('radio', { name: 'Just me (a private runner)' }) as HTMLInputElement
  const myAgents = () => screen.getByRole('radio', { name: 'My agents too (a shared runner)' }) as HTMLInputElement

  it('shows a shared runner as serving your agents, with no testing control', () => {
    render(<RunnerPrivate runner={shared} onChange={onChange} />)
    expect(myAgents().checked).toBe(true)
    expect(justMe().checked).toBe(false)
    expect(screen.getByText(/takes the agent runs routed to it/)).toBeTruthy()
    expect(screen.queryByText('Test as a lower role')).toBeNull()
  })

  it('makes it private as yourself', async () => {
    harness.setRunnerPrivate.mockResolvedValue({ ...shared, private: true })
    render(<RunnerPrivate runner={shared} onChange={onChange} />)
    fireEvent.click(justMe())
    await waitFor(() => expect(harness.setRunnerPrivate).toHaveBeenCalledWith('r1', true))
    // The save settles inside this test, not in the next one (a shared onChange).
    await waitFor(() => expect(onChange).toHaveBeenCalledWith({ ...shared, private: true }))
  })

  it('puts it back to serving your agents, and never offers a role to act as', async () => {
    harness.setRunnerPrivate.mockResolvedValue(shared)
    const priv = { ...shared, private: true }
    render(<RunnerPrivate runner={priv} onChange={onChange} />)
    expect(justMe().checked).toBe(true)
    expect(screen.queryByText('Test as a lower role')).toBeNull()
    expect(screen.queryByRole('radio', { name: 'Editor' })).toBeNull()
    fireEvent.click(myAgents())
    await waitFor(() => expect(harness.setRunnerPrivate).toHaveBeenCalledWith('r1', false))
    // The save settles inside this test, not in the next one (a shared onChange).
    await waitFor(() => expect(onChange).toHaveBeenCalledWith(shared))
  })

  it('does nothing when the current choice is chosen again', () => {
    render(<RunnerPrivate runner={shared} onChange={onChange} />)
    fireEvent.click(myAgents())
    expect(harness.setRunnerPrivate).not.toHaveBeenCalled()
  })

  it('shows the server error', async () => {
    harness.setRunnerPrivate.mockRejectedValue(new Error('only the runner\'s owner can make it private'))
    render(<RunnerPrivate runner={shared} onChange={onChange} />)
    fireEvent.click(justMe())
    expect(await screen.findByText(/only the runner's owner/)).toBeTruthy()
    expect(onChange).not.toHaveBeenCalled()
  })
})

describe('RunnerDirected', () => {
  // A runner admin turns "directed only" on or off from the runner page.
  const box = makeRunner({ name: 'cloud-sensitive-1', directed: true })

  it('turns a directed box off', async () => {
    harness.setRunnerDirected.mockResolvedValue({ ...box, directed: false })
    render(<RunnerDirected runner={box} onChange={onChange} />)
    expect(screen.getByText(/no routed work/)).toBeTruthy()
    fireEvent.click(screen.getByRole('switch', { name: 'Directed only' }))
    await waitFor(() => expect(harness.setRunnerDirected).toHaveBeenCalledWith('r1', false))
    await waitFor(() => expect(onChange).toHaveBeenCalled())
  })

  it('turns it back on', async () => {
    harness.setRunnerDirected.mockResolvedValue(box)
    render(<RunnerDirected runner={{ ...box, directed: false }} onChange={onChange} />)
    fireEvent.click(screen.getByRole('switch', { name: 'Directed only' }))
    await waitFor(() => expect(harness.setRunnerDirected).toHaveBeenCalledWith('r1', true))
  })

  it('cannot be turned off on a private runner', () => {
    const priv = { ...box, private: true }
    render(<RunnerDirected runner={priv} onChange={onChange} />)
    expect((screen.getByRole('switch', { name: 'Directed only' }) as HTMLButtonElement).disabled).toBe(true)
  })
})

describe('RunnerEgress', () => {
  // A runner admin locks a box's egress and names extra hosts from the runner's page.
  const open = makeRunner({ name: 'cloud-ec2-2', kind: 'cloud' })
  const sensitive = makeRunner({ name: 'cloud-sensitive-1', kind: 'cloud', egress_forced: true })

  it('says an open box reaches any host', () => {
    render(<RunnerEgress runner={open} onChange={onChange} />)
    expect(screen.getByText(/reach any host/)).toBeTruthy()
    expect((screen.getByTestId('runner-egress-save') as HTMLButtonElement).disabled).toBe(true)
  })

  it('locks it with extra hosts', async () => {
    harness.setRunnerEgress.mockResolvedValue({ ...open, egress_locked: true, egress_allow: ['slack.com'] })
    render(<RunnerEgress runner={open} onChange={onChange} />)
    fireEvent.click(screen.getByTestId('runner-egress-locked'))
    fireEvent.change(screen.getByTestId('runner-egress-allow'), { target: { value: 'slack.com' } })
    fireEvent.click(screen.getByTestId('runner-egress-save'))
    await waitFor(() => expect(harness.setRunnerEgress).toHaveBeenCalledWith('r1', true, ['slack.com']))
    await waitFor(() => expect(onChange).toHaveBeenCalled())
  })

  it('shows a sensitive-data box locked, and the lock cannot be turned off', () => {
    render(<RunnerEgress runner={sensitive} onChange={onChange} />)
    const box = screen.getByTestId('runner-egress-locked') as HTMLInputElement
    expect(box.checked).toBe(true)
    expect(box.disabled).toBe(true)
    expect(screen.getByText(/Always locked on a sensitive-data box/)).toBeTruthy()
  })

  it('shows the server error', async () => {
    harness.setRunnerEgress.mockRejectedValue(new Error("'bad/host' is not a hostname"))
    render(<RunnerEgress runner={open} onChange={onChange} />)
    fireEvent.change(screen.getByTestId('runner-egress-allow'), { target: { value: 'bad/host' } })
    fireEvent.click(screen.getByTestId('runner-egress-save'))
    expect(await screen.findByText(/is not a hostname/)).toBeTruthy()
    expect(onChange).not.toHaveBeenCalled()
  })
})

describe('RunnerName', () => {
  // A runner admin renames a runner from its Settings tab.
  const box = makeRunner({ name: 'cloud-ec2-2', paired_as: 'cloud-ec2-2' })

  it('saves a new name', async () => {
    harness.setRunnerName.mockResolvedValue({ ...box, name: 'cloud-ec2-live' })
    render(<RunnerName runner={box} onChange={onChange} />)
    fireEvent.click(screen.getByTestId('runner-name-edit'))
    fireEvent.change(screen.getByTestId('runner-name-input'), { target: { value: '  cloud-ec2-live ' } })
    fireEvent.click(screen.getByTestId('runner-name-save'))
    await waitFor(() => expect(onChange).toHaveBeenCalledWith({ ...box, name: 'cloud-ec2-live' }))
    expect(harness.setRunnerName).toHaveBeenCalledWith('r1', 'cloud-ec2-live')
  })

  it('refuses a blank name without asking the server', () => {
    render(<RunnerName runner={box} onChange={onChange} />)
    fireEvent.click(screen.getByTestId('runner-name-edit'))
    fireEvent.change(screen.getByTestId('runner-name-input'), { target: { value: '   ' } })
    fireEvent.click(screen.getByTestId('runner-name-save'))
    expect(screen.getByTestId('runner-name-error').textContent).toBe('a name cannot be blank')
    expect(harness.setRunnerName).not.toHaveBeenCalled()
  })

  it('shows one name, and nothing about what the box paired as', () => {
    render(<RunnerName runner={{ ...box, name: 'cloud-ec2-live' }} onChange={onChange} />)
    expect(screen.getByTestId('runner-name').textContent).toContain('cloud-ec2-live')
    expect(screen.getByTestId('runner-name').textContent).not.toContain('cloud-ec2-2')
  })
})

describe('RunnerFlags', () => {
  // A box's owner declares what it guarantees (a sensitive-data box: only a ZDR API key,
  // a locked harness). canopy cannot check it, so the panel has to say so where the
  // box is ticked, not in a help page.
  const runner = makeRunner({ name: 'cloud-1' })

  it('heads the panel with who is speaking, not a guarantee canopy cannot make', () => {
    render(<RunnerFlags runner={runner} onChange={onChange} />)
    expect(screen.getByText(/declared by the owner/)).toBeTruthy()
    expect(screen.queryByText(/Guarantees/i)).toBeNull()
  })

  it('declares sensitive_data with the vouching sentence visible', async () => {
    const updated = { ...runner, flags: ['sensitive_data'] }
    harness.setRunnerFlags.mockResolvedValue(updated)
    render(<RunnerFlags runner={runner} onChange={onChange} />)
    expect(screen.getByText(/You are vouching for this; canopy cannot check the key/)).toBeTruthy()
    fireEvent.click(screen.getByRole('switch', { name: /Sensitive data/ }))
    await waitFor(() => expect(harness.setRunnerFlags).toHaveBeenCalledWith('r1', ['sensitive_data']))
    await waitFor(() => expect(onChange).toHaveBeenCalledWith(updated))
  })

  it('says a declared sensitive_data is not in force while the box does not report sensitive-data mode', () => {
    render(<RunnerFlags runner={{ ...runner, flags: ['sensitive_data'], capabilities: {} }}
                        onChange={onChange} />)
    expect(screen.getByTestId('runner-flag-not-in-force-sensitive_data')).toBeTruthy()
  })

  it('says nothing more once the box reports sensitive-data mode, or when sensitive_data is not declared', () => {
    render(<RunnerFlags runner={{ ...runner, flags: ['sensitive_data'], capabilities: { data_mode: 'sensitive_data' } }}
                        onChange={onChange} />)
    expect(screen.queryByTestId('runner-flag-not-in-force-sensitive_data')).toBeNull()
    cleanup()
    render(<RunnerFlags runner={runner} onChange={onChange} />)
    expect(screen.queryByTestId('runner-flag-not-in-force-sensitive_data')).toBeNull()
  })

  it('withdraws it', async () => {
    harness.setRunnerFlags.mockResolvedValue({ ...runner, flags: [] })
    render(<RunnerFlags runner={{ ...runner, flags: ['sensitive_data'] }} onChange={onChange} />)
    fireEvent.click(screen.getByRole('switch', { name: /Sensitive data/ }))
    await waitFor(() => expect(harness.setRunnerFlags).toHaveBeenCalledWith('r1', []))
    // The save settles inside this test, not in the next one (a shared onChange).
    await waitFor(() => expect(onChange).toHaveBeenCalledWith({ ...runner, flags: [] }))
  })

  it('shows the server error', async () => {
    harness.setRunnerFlags.mockRejectedValue(new Error('unknown flag'))
    render(<RunnerFlags runner={runner} onChange={onChange} />)
    fireEvent.click(screen.getByRole('switch', { name: /Sensitive data/ }))
    expect(await screen.findByText(/unknown flag/)).toBeTruthy()
    expect(onChange).not.toHaveBeenCalled()
  })

  it('draws one switch per known flag from the server, not a local list', () => {
    render(
      <RunnerFlags
        runner={{ ...runner, known_flags: ['sensitive_data', 'eu'] }}
        onChange={onChange}
      />,
    )
    expect(screen.getAllByRole('switch')).toHaveLength(2)
  })
})

describe('RunnerOnlyAgents', () => {
  // A runner admin allowlists agents on a box: a switch, then an explicit list.
  const open = makeRunner({ name: 'cloud-sensitive-1' })
  const choices = {
    agents: [],
    choices: [
      { slug: 'ace', name: 'ACE', workspace: 'connect' },
      { slug: 'labsdata', name: 'labsdata', workspace: 'connect' },
    ],
  }

  it('is off for an unrestricted box, with no list', () => {
    render(<RunnerOnlyAgents runner={open} onChange={onChange} />)
    expect(screen.getByRole('switch', { name: 'Allowlist agents' }).getAttribute('aria-checked')).toBe('false')
    expect(screen.queryByTestId('runner-only-agents-list')).toBeNull()
    expect(harness.getRunnerOnlyAgents).not.toHaveBeenCalled()
  })

  it('turning it on lists the agents; ticking one saves it', async () => {
    harness.getRunnerOnlyAgents.mockResolvedValue(choices)
    harness.setRunnerOnlyAgents.mockResolvedValue({ ...open, only_agents: ['labsdata'] })
    render(<RunnerOnlyAgents runner={open} onChange={onChange} />)
    fireEvent.click(screen.getByRole('switch', { name: 'Allowlist agents' }))
    fireEvent.click(await screen.findByTestId('runner-only-agents-labsdata'))
    await waitFor(() => expect(harness.setRunnerOnlyAgents).toHaveBeenCalledWith('r1', ['labsdata']))
    await waitFor(() => expect(onChange).toHaveBeenCalled())
  })

  it('turning it off clears the list', async () => {
    harness.getRunnerOnlyAgents.mockResolvedValue({ ...choices, agents: ['labsdata'] })
    harness.setRunnerOnlyAgents.mockResolvedValue(open)
    const dedicated = { ...open, only_agents: ['labsdata'] }
    render(<RunnerOnlyAgents runner={dedicated} onChange={onChange} />)
    expect(screen.getByText(/Runs only labsdata/)).toBeTruthy()
    fireEvent.click(screen.getByRole('switch', { name: 'Allowlist agents' }))
    await waitFor(() => expect(harness.setRunnerOnlyAgents).toHaveBeenCalledWith('r1', []))
  })

  it('shows the server error', async () => {
    harness.getRunnerOnlyAgents.mockResolvedValue(choices)
    harness.setRunnerOnlyAgents.mockRejectedValue(new Error('cloud-sensitive-1 cannot serve ace'))
    render(<RunnerOnlyAgents runner={open} onChange={onChange} />)
    fireEvent.click(screen.getByRole('switch', { name: 'Allowlist agents' }))
    fireEvent.click(await screen.findByTestId('runner-only-agents-ace'))
    expect(await screen.findByText(/cannot serve ace/)).toBeTruthy()
    expect(onChange).not.toHaveBeenCalled()
  })
})

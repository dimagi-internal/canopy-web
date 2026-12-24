// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { RunnerOut } from '@/api/harness'
import { makeRunner } from '@/testing/factories'
import type * as HarnessApi from '@/api/harness'

// The owner chooses who their runner works for from the runner's page — just them
// (private) or their agents too (shared) — no CLI on the box. Acting as a lower role
// is a turn's, not a machine's.

const setRunnerPrivate = vi.fn<typeof HarnessApi.setRunnerPrivate>()
vi.mock(import('@/api/harness'), () => ({
  setRunnerPrivate: (...a) => setRunnerPrivate(...a),
}))

const { RunnerPrivate } = await import('./RunnerPrivate')

const shared = makeRunner({ name: 'jj-mbp-cdp' })
const onChange = vi.fn()
const justMe = () => screen.getByRole('radio', { name: 'Just me (a private runner)' }) as HTMLInputElement
const myAgents = () => screen.getByRole('radio', { name: 'My agents too (a shared runner)' }) as HTMLInputElement

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('RunnerPrivate', () => {
  it('shows a shared runner as serving your agents, with no testing control', () => {
    render(<RunnerPrivate runner={shared} onChange={onChange} />)
    expect(myAgents().checked).toBe(true)
    expect(justMe().checked).toBe(false)
    expect(screen.getByText(/takes the agent runs routed to it/)).toBeTruthy()
    expect(screen.queryByText('Test as a lower role')).toBeNull()
  })

  it('makes it private as yourself', async () => {
    setRunnerPrivate.mockResolvedValue({ ...shared, private: true })
    render(<RunnerPrivate runner={shared} onChange={onChange} />)
    fireEvent.click(justMe())
    await waitFor(() => expect(setRunnerPrivate).toHaveBeenCalledWith('r1', true))
    // The save settles inside this test, not in the next one (a shared onChange).
    await waitFor(() => expect(onChange).toHaveBeenCalledWith({ ...shared, private: true }))
  })

  it('puts it back to serving your agents, and never offers a role to act as', async () => {
    setRunnerPrivate.mockResolvedValue(shared)
    const priv = { ...shared, private: true } as unknown as RunnerOut
    render(<RunnerPrivate runner={priv} onChange={onChange} />)
    expect(justMe().checked).toBe(true)
    expect(screen.queryByText('Test as a lower role')).toBeNull()
    expect(screen.queryByRole('radio', { name: 'Editor' })).toBeNull()
    fireEvent.click(myAgents())
    await waitFor(() => expect(setRunnerPrivate).toHaveBeenCalledWith('r1', false))
    // The save settles inside this test, not in the next one (a shared onChange).
    await waitFor(() => expect(onChange).toHaveBeenCalledWith(shared))
  })

  it('does nothing when the current choice is chosen again', () => {
    render(<RunnerPrivate runner={shared} onChange={onChange} />)
    fireEvent.click(myAgents())
    expect(setRunnerPrivate).not.toHaveBeenCalled()
  })

  it('shows the server error', async () => {
    setRunnerPrivate.mockRejectedValue(new Error('only the runner\'s owner can make it private'))
    render(<RunnerPrivate runner={shared} onChange={onChange} />)
    fireEvent.click(justMe())
    expect(await screen.findByText(/only the runner's owner/)).toBeTruthy()
    expect(onChange).not.toHaveBeenCalled()
  })
})

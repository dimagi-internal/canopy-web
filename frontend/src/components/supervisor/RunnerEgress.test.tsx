// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { makeRunner } from '@/testing/factories'
import type * as HarnessApi from '@/api/harness'

// A runner admin locks a box's egress and names extra hosts from the runner's page.

const setRunnerEgress = vi.fn<typeof HarnessApi.setRunnerEgress>()
vi.mock(import('@/api/harness'), () => ({
  setRunnerEgress: (...a) => setRunnerEgress(...a),
}))

const { RunnerEgress } = await import('./RunnerEgress')

const open = makeRunner({ name: 'cloud-ec2-2', kind: 'cloud' })
const sensitive = makeRunner({ name: 'cloud-sensitive-1', kind: 'cloud', egress_forced: true })
const onChange = vi.fn()

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('RunnerEgress', () => {
  it('says an open box reaches any host', () => {
    render(<RunnerEgress runner={open} onChange={onChange} />)
    expect(screen.getByText(/reach any host/)).toBeTruthy()
    expect((screen.getByTestId('runner-egress-save') as HTMLButtonElement).disabled).toBe(true)
  })

  it('locks it with extra hosts', async () => {
    setRunnerEgress.mockResolvedValue({ ...open, egress_locked: true, egress_allow: ['slack.com'] })
    render(<RunnerEgress runner={open} onChange={onChange} />)
    fireEvent.click(screen.getByTestId('runner-egress-locked'))
    fireEvent.change(screen.getByTestId('runner-egress-allow'), { target: { value: 'slack.com' } })
    fireEvent.click(screen.getByTestId('runner-egress-save'))
    await waitFor(() => expect(setRunnerEgress).toHaveBeenCalledWith('r1', true, ['slack.com']))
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
    setRunnerEgress.mockRejectedValue(new Error("'bad/host' is not a hostname"))
    render(<RunnerEgress runner={open} onChange={onChange} />)
    fireEvent.change(screen.getByTestId('runner-egress-allow'), { target: { value: 'bad/host' } })
    fireEvent.click(screen.getByTestId('runner-egress-save'))
    expect(await screen.findByText(/is not a hostname/)).toBeTruthy()
    expect(onChange).not.toHaveBeenCalled()
  })
})

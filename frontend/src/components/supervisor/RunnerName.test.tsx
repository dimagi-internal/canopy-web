// @vitest-environment jsdom
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { RunnerOut } from '@/api/harness'
import { makeRunner } from '@/testing/factories'
import type * as HarnessApi from '@/api/harness'

// A runner admin renames a runner from its Settings tab.

const setRunnerName = vi.fn<typeof HarnessApi.setRunnerName>()
vi.mock(import('@/api/harness'), () => ({
  setRunnerName: (...a) => setRunnerName(...a),
}))

const { RunnerName } = await import('./RunnerName')

const box = makeRunner({ name: 'cloud-ec2-2', paired_as: 'cloud-ec2-2' })
const onChange = vi.fn()

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('RunnerName', () => {
  it('saves a new name', async () => {
    setRunnerName.mockResolvedValue({ ...box, name: 'cloud-ec2-live' })
    render(<RunnerName runner={box} onChange={onChange} />)
    fireEvent.click(screen.getByTestId('runner-name-edit'))
    fireEvent.change(screen.getByTestId('runner-name-input'), { target: { value: '  cloud-ec2-live ' } })
    fireEvent.click(screen.getByTestId('runner-name-save'))
    await waitFor(() => expect(onChange).toHaveBeenCalledWith({ ...box, name: 'cloud-ec2-live' }))
    expect(setRunnerName).toHaveBeenCalledWith('r1', 'cloud-ec2-live')
  })

  it('refuses a blank name without asking the server', () => {
    render(<RunnerName runner={box} onChange={onChange} />)
    fireEvent.click(screen.getByTestId('runner-name-edit'))
    fireEvent.change(screen.getByTestId('runner-name-input'), { target: { value: '   ' } })
    fireEvent.click(screen.getByTestId('runner-name-save'))
    expect(screen.getByTestId('runner-name-error').textContent).toBe('a name cannot be blank')
    expect(setRunnerName).not.toHaveBeenCalled()
  })

  it('shows one name, and nothing about what the box paired as', () => {
    render(<RunnerName runner={{ ...box, name: 'cloud-ec2-live' } as RunnerOut} onChange={onChange} />)
    expect(screen.getByTestId('runner-name').textContent).toContain('cloud-ec2-live')
    expect(screen.getByTestId('runner-name').textContent).not.toContain('cloud-ec2-2')
  })
})

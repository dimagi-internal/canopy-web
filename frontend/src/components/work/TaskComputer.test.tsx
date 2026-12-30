// @vitest-environment jsdom
// A task waits for one of your own laptops; its card says where that stands.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import type * as HarnessApi from '@/api/harness'
import type * as WorkApi from '@/api/work'
import type { TaskDetail } from '@/api/work'
import { partial, type DeepPartial } from '@/testing/partial'

const put = vi.fn<typeof WorkApi.putTaskOnComputer>(async () => partial({}))
const off = vi.fn<typeof WorkApi.takeTaskOffComputer>(async () => partial({}))
vi.mock(import('@/api/work'), async (orig) => ({
  ...(await orig()),
  putTaskOnComputer: (...a) => put(...a),
  takeTaskOffComputer: (...a) => off(...a),
}))
vi.mock(import('@/api/harness'), async (orig) => ({
  ...(await orig()),
  listRunners: vi.fn<typeof HarnessApi.listRunners>(async () => [
    partial({ id: 'mine', name: 'my-mbp', kind: 'emdash', can_manage: true }),
    partial({ id: 'theirs', name: 'their-mbp', kind: 'emdash', can_manage: false }),
    partial({ id: 'cloud', name: 'a-cloud-box', kind: 'cloud', can_manage: true }),
  ]),
}))

const { TaskComputer } = await import('./TaskComputer')

const task = (over: DeepPartial<TaskDetail> = {}) =>
  partial<TaskDetail>({ key: 'DIM-7', may_edit: true, agent_slug: 'eva', computer: null, ...over })
const on = (over = {}) => ({
  runner_id: 'mine', name: 'my-mbp', person_email: 'o@x.org', state: 'waiting' as const,
  since: '2026-12-01T09:00:00Z', ask_at: '2026-12-01T09:00:00Z', asked_at: null, problem: '', ...over,
})

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('TaskComputer', () => {
  it('offers only your own laptops, and puts the task on the one you pick', async () => {
    const changed = vi.fn()
    render(<TaskComputer task={task()} onChanged={changed} onError={() => {}} />)
    await screen.findByRole('option', { name: 'my-mbp' })
    expect(screen.queryByRole('option', { name: 'their-mbp' })).toBeNull()
    expect(screen.queryByRole('option', { name: 'a-cloud-box' })).toBeNull()
    fireEvent.change(screen.getByLabelText('Computer'), { target: { value: 'mine' } })
    await waitFor(() => expect(changed).toHaveBeenCalled())
    expect(put).toHaveBeenCalledWith('DIM-7', 'mine')
  })

  it('says it has not asked yet, and why a start did not happen', () => {
    const { rerender } = render(<TaskComputer task={task({ computer: on() })} onChanged={() => {}} onError={() => {}} />)
    expect(screen.getByTestId('task-computer').textContent).toContain('it asks when that computer is on')
    rerender(<TaskComputer task={task({ computer: on({ problem: 'a question is open' }) })} onChanged={() => {}} onError={() => {}} />)
    expect(screen.getByTestId('task-computer').textContent).toContain('not started: a question is open')
  })

  it('shows the reason when taking it off is refused', async () => {
    off.mockRejectedValueOnce(new Error('only they can'))
    const onError = vi.fn()
    render(<TaskComputer task={task({ computer: on() })} onChanged={() => {}} onError={onError} />)
    fireEvent.click(screen.getByLabelText('Take it off my-mbp'))
    await waitFor(() => expect(onError).toHaveBeenCalledWith('only they can'))
  })
})

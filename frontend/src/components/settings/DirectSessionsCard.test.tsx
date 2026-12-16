// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

const listMyDirectSessions = vi.fn()
const setMyDirectSessionIncluded = vi.fn()
vi.mock('@/api/learningMode', () => ({ listMyDirectSessions, setMyDirectSessionIncluded }))

const { DirectSessionsCard } = await import('./DirectSessionsCard')

const row = (included: boolean) => ({
  turn_id: 't-1',
  agent: 'tutor',
  agent_name: 'Tutor',
  workspace: 'home',
  started_at: '2026-11-20T10:00:00Z',
  last_activity_at: '2026-11-20T11:00:00Z',
  status: 'done',
  title: 'Fix the report',
  folder: 'repo',
  part: 1,
  parts: 2,
  included,
})

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('DirectSessionsCard', () => {
  it('lists each session off by default and includes one', async () => {
    listMyDirectSessions.mockResolvedValue({ learning_mode: true, sessions: [row(false)] })
    setMyDirectSessionIncluded.mockResolvedValue({ learning_mode: true, sessions: [row(true)] })
    render(<DirectSessionsCard />)
    expect(await screen.findByText('Tutor')).toBeTruthy()
    expect(screen.getByText('Fix the report · part 1 of 2')).toBeTruthy()
    expect(screen.getByText(/Your coach reads only the ones you include/)).toBeTruthy()
    expect(screen.queryByTestId('direct-sessions-learning-off')).toBeNull()
    const box = screen.getByRole('checkbox') as HTMLInputElement
    expect(box.checked).toBe(false)
    fireEvent.click(box)
    await waitFor(() => expect(setMyDirectSessionIncluded).toHaveBeenCalledWith('t-1', true))
    await waitFor(() => expect((screen.getByRole('checkbox') as HTMLInputElement).checked).toBe(true))
  })

  it('says the coach reads nothing while learning mode is off', async () => {
    listMyDirectSessions.mockResolvedValue({ learning_mode: false, sessions: [row(true)] })
    render(<DirectSessionsCard />)
    expect((await screen.findByTestId('direct-sessions-learning-off')).textContent).toContain('only while')
    expect(screen.getByText('Tutor')).toBeTruthy()
  })

  it('has an empty state', async () => {
    listMyDirectSessions.mockResolvedValue({ learning_mode: true, sessions: [] })
    render(<DirectSessionsCard />)
    expect(await screen.findByText(/no direct sessions with an agent yet/)).toBeTruthy()
    expect(screen.queryByRole('checkbox')).toBeNull()
  })
})

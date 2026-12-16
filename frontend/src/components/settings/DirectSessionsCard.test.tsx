// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

const listMyDirectSessions = vi.fn()
const setMyDirectSessionIncluded = vi.fn()
vi.mock('@/api/learningMode', () => ({ listMyDirectSessions, setMyDirectSessionIncluded }))

const { DirectSessionsCard } = await import('./DirectSessionsCard')

const row = (included: boolean, extra: Record<string, unknown> = {}) => ({
  turn_id: 't-1',
  agent: 'tutor',
  agent_name: 'Tutor',
  workspace: 'home',
  started_at: '2026-11-25T10:00:00Z',
  last_activity_at: '2026-12-15T11:00:00Z',
  status: 'done',
  title: '',
  folder: 'repo',
  part: 1,
  parts: 3,
  included,
  ...extra,
})

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('DirectSessionsCard', () => {
  it('explains itself in plain words and lists one row per session', async () => {
    listMyDirectSessions.mockResolvedValue({ learning_mode: true, sessions: [row(false)] })
    render(<DirectSessionsCard />)
    expect(await screen.findByText('Agent sessions from your computer')).toBeTruthy()
    expect(screen.getByText(/Your coach sees only the ones you switch on/)).toBeTruthy()
    expect(screen.getByText('Off until you switch it on.')).toBeTruthy()
    expect(screen.getByText('Session in repo (resumed 2 times)')).toBeTruthy()
    expect(screen.getByText('25 Nov – 15 Dec')).toBeTruthy()
    const headers = screen.getAllByRole('columnheader').map((h) => h.textContent)
    expect(headers).toEqual(['Session', 'Agent', 'Dates', 'Share with coach'])
    expect(screen.queryByTestId('direct-sessions-learning-off')).toBeNull()
  })

  it('uses the title, one date for one day, and says when it is open now', async () => {
    listMyDirectSessions.mockResolvedValue({
      learning_mode: true,
      sessions: [
        row(false, {
          title: 'Fix the report',
          parts: 1,
          status: 'running',
          started_at: '2026-12-15T09:00:00Z',
          last_activity_at: '2026-12-15T11:00:00Z',
        }),
      ],
    })
    render(<DirectSessionsCard />)
    expect(await screen.findByText('Fix the report')).toBeTruthy()
    expect(screen.queryByText(/resumed/)).toBeNull()
    expect(screen.getByText(/^15 Dec/)).toBeTruthy()
    expect(screen.getByText(/open now/)).toBeTruthy()
  })

  it('switches a session on, saying Saving… then Shared', async () => {
    listMyDirectSessions.mockResolvedValue({ learning_mode: true, sessions: [row(false)] })
    let resolve: (v: unknown) => void = () => {}
    setMyDirectSessionIncluded.mockReturnValue(new Promise((r) => (resolve = r)))
    render(<DirectSessionsCard />)
    const sw = await screen.findByRole('switch')
    expect(sw.getAttribute('aria-checked')).toBe('false')
    expect(screen.getByTestId('share-state-t-1').textContent).toBe('Not shared')
    fireEvent.click(sw)
    expect(setMyDirectSessionIncluded).toHaveBeenCalledWith('t-1', true)
    expect(screen.getByTestId('share-state-t-1').textContent).toBe('Saving…')
    resolve({ learning_mode: true, sessions: [row(true)] })
    await waitFor(() => expect(screen.getByTestId('share-state-t-1').textContent).toBe('Shared'))
    expect(screen.getByRole('switch').getAttribute('aria-checked')).toBe('true')
  })

  it('keeps the old state and shows the error on that row', async () => {
    listMyDirectSessions.mockResolvedValue({ learning_mode: true, sessions: [row(true)] })
    setMyDirectSessionIncluded.mockRejectedValue(new Error('Could not reach canopy'))
    render(<DirectSessionsCard />)
    fireEvent.click(await screen.findByRole('switch'))
    expect((await screen.findByRole('alert')).textContent).toBe('Could not reach canopy')
    expect(screen.getByRole('switch').getAttribute('aria-checked')).toBe('true')
    expect(screen.getByTestId('share-state-t-1').textContent).toBe('Shared')
  })

  it('says how to fix learning mode being off', async () => {
    listMyDirectSessions.mockResolvedValue({ learning_mode: false, sessions: [row(true)] })
    render(<DirectSessionsCard />)
    const note = await screen.findByTestId('direct-sessions-learning-off')
    expect(note.textContent).toContain("can't read any of these yet")
    expect(screen.getByRole('link', { name: 'Turn on learning mode above first.' }).getAttribute('href')).toBe(
      '#learning-mode',
    )
  })

  it('has an empty state', async () => {
    listMyDirectSessions.mockResolvedValue({ learning_mode: true, sessions: [] })
    render(<DirectSessionsCard />)
    expect(await screen.findByText(/No sessions with your agents from your computer yet/)).toBeTruthy()
    expect(screen.queryByRole('switch')).toBeNull()
  })
})

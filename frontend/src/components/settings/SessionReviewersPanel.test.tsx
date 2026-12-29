// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import type * as PeopleApi from '@/api/people'
import type { SessionReviewers } from '@/api/people'
import { partial } from '@/testing/partial'
import type { components } from '@/api/generated'

const listMySessionReviewers = vi.fn<typeof PeopleApi.listMySessionReviewers>()
const addMySessionReviewer = vi.fn<typeof PeopleApi.addMySessionReviewer>()
const removeMySessionReviewer = vi.fn<typeof PeopleApi.removeMySessionReviewer>()
vi.mock(import('@/api/people'), () => ({ listMySessionReviewers, addMySessionReviewer, removeMySessionReviewer }))

const { SessionReviewersPanel } = await import('./SessionReviewersPanel')

const trellis = partial<components['schemas']['CoachOut']>({ kind: 'agent', slug: 'trellis', name: 'Trellis', workspace: 'dimagi' })
const ada = partial<components['schemas']['CoachOut']>({ kind: 'agent', slug: 'ada', name: 'Ada', workspace: 'dimagi' })
const off = partial<SessionReviewers>({ on: false, since: null, coaches: [trellis, ada], reviewers: [], agents: [], coach: null, offers: [] })
const at = '2026-10-01T00:00:00Z'

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('SessionReviewersPanel', () => {
  it('opts in to coaching, naming no agent, then opts out', async () => {
    listMySessionReviewers.mockResolvedValue(off)
    addMySessionReviewer.mockResolvedValue({ ...off, on: true, since: at })
    removeMySessionReviewer.mockResolvedValue(off)
    render(<SessionReviewersPanel />)
    const box = (await screen.findByRole('switch', { name: /Opt in to coaching/ })) as HTMLInputElement
    expect(box.getAttribute('aria-checked')).toBe('false')
    // Says who coaches now, what it does on the person's own machine, who else can read it.
    expect(screen.getByText('Who coaches you now')).toBeTruthy()
    expect(screen.getAllByText(/Ada/).length).toBeGreaterThan(0)
    expect(screen.getByText(/upload those sessions in full/)).toBeTruthy()
    expect(screen.getByText(/any member of its workspace can open it/)).toBeTruthy()
    expect(screen.getByText(/stay on canopy until you delete them/)).toBeTruthy()
    fireEvent.click(box)
    await waitFor(() => expect(addMySessionReviewer).toHaveBeenCalledWith())
    await waitFor(() => expect(box.getAttribute('aria-checked')).toBe('true'))
    fireEvent.click(box)
    await waitFor(() => expect(removeMySessionReviewer).toHaveBeenCalledWith())
    await waitFor(() => expect(box.getAttribute('aria-checked')).toBe('false'))
  })

  it('says when a coach is not running its coaching', async () => {
    listMySessionReviewers.mockResolvedValue({
      ...off, coaches: [{ kind: 'agent', slug: 'bailey', name: 'Bailey', workspace: 'division',
        not_running: 'Bailey has no coaching schedule yet.' }],
    })
    render(<SessionReviewersPanel />)
    expect(await screen.findByText('Bailey has no coaching schedule yet.')).toBeTruthy()
  })

  it('makes no claims about coaches the detailed copy was not checked for', async () => {
    listMySessionReviewers.mockResolvedValue({
      ...off, coaches: [{ kind: 'agent', slug: 'bailey', name: 'Bailey', workspace: 'division', not_running: '' }],
    })
    render(<SessionReviewersPanel />)
    await screen.findByRole('switch', { name: /Opt in to coaching: Bailey/ })
    expect(screen.queryByText('What does this mean?')).toBeNull()
    expect(screen.queryByText(/emails me/)).toBeNull()
    expect(screen.getByText(/an agent designated for division/)).toBeTruthy()
  })

  it('stays on screen, with the list, while opted in even if no coach is listed', async () => {
    listMySessionReviewers.mockResolvedValue({ ...off, on: true, since: at, coaches: [] })
    render(<SessionReviewersPanel />)
    const box = (await screen.findByRole('switch', { name: /Opt in to coaching/ })) as HTMLInputElement
    expect(box.getAttribute('aria-checked')).toBe('true')
  })

  it('shows nothing when nobody coaches you and you are not opted in', async () => {
    listMySessionReviewers.mockResolvedValue({ ...off, coaches: [] })
    const { container } = render(<SessionReviewersPanel />)
    await waitFor(() => expect(listMySessionReviewers).toHaveBeenCalled())
    expect(container.textContent).toBe('')
  })
})

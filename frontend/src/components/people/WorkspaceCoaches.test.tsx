// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import type * as CoachingApi from '@/api/coaching'

const listCoaches = vi.fn<typeof CoachingApi.listCoaches>()
const addCoach = vi.fn<typeof CoachingApi.addCoach>()
const removeCoach = vi.fn<typeof CoachingApi.removeCoach>()
const listCoachCandidates = vi.fn<typeof CoachingApi.listCoachCandidates>()
vi.mock(import('@/api/coaching'), () => ({ listCoaches, addCoach, removeCoach, listCoachCandidates }))

const { WorkspaceCoachesSection } = await import('./WorkspaceCoaches')

const at = '2026-11-30T00:00:00Z'
const trellis = { id: 1, kind: 'agent', slug: 'trellis', name: 'Trellis', workspace: 'acme', created_at: at }
const bailey = { id: 2, kind: 'agent', slug: 'bailey', name: 'Bailey', workspace: 'acme', created_at: at }

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

describe('WorkspaceCoachesSection', () => {
  it('shows every member who coaches here, and offers no changes to a non-owner', async () => {
    listCoaches.mockResolvedValue([trellis])
    render(<WorkspaceCoachesSection slug="acme" canManage={false} />)
    expect(await screen.findByText('Trellis')).toBeTruthy()
    expect(screen.queryByRole('button', { name: /Remove|Add/ })).toBeNull()
    expect(listCoachCandidates).not.toHaveBeenCalled()
  })

  it('says plainly when nobody coaches yet', async () => {
    listCoaches.mockResolvedValue([])
    render(<WorkspaceCoachesSection slug="acme" canManage={false} />)
    expect(await screen.findByText('Nobody coaches this workspace yet.')).toBeTruthy()
  })

  it('lets an owner add an agent of the workspace, offering only agents not coaching already', async () => {
    listCoaches.mockResolvedValueOnce([trellis]).mockResolvedValueOnce([trellis, bailey])
    listCoachCandidates.mockResolvedValue([{ slug: 'trellis', name: 'Trellis', workspace: 'acme' }, { slug: 'bailey', name: 'Bailey', workspace: 'acme' }])
    addCoach.mockResolvedValue(bailey)
    render(<WorkspaceCoachesSection slug="acme" canManage />)
    const pick = (await screen.findByLabelText('Agent to coach')) as HTMLSelectElement
    await waitFor(() => expect(pick.options.length).toBe(2))      // "Choose…" and Bailey; Trellis already coaches
    fireEvent.change(pick, { target: { value: 'bailey' } })
    fireEvent.click(screen.getByRole('button', { name: 'Add agent' }))
    await waitFor(() => expect(addCoach).toHaveBeenCalledWith('acme', { agent: 'bailey' }))
    expect(await screen.findByText('Bailey')).toBeTruthy()
  })

  it('lets an owner stop a coach, and offers no way to make a person one', async () => {
    listCoaches.mockResolvedValue([trellis])
    listCoachCandidates.mockResolvedValue([])
    removeCoach.mockResolvedValue(undefined)
    render(<WorkspaceCoachesSection slug="acme" canManage />)
    fireEvent.click(await screen.findByRole('button', { name: 'Stop Trellis coaching' }))
    await waitFor(() => expect(removeCoach).toHaveBeenCalledWith('acme', 1))
    expect(screen.queryByLabelText("Coach's email")).toBeNull()
    expect(screen.queryByRole('button', { name: 'Add person' })).toBeNull()
  })

  it('shows the server refusal', async () => {
    listCoaches.mockResolvedValue([])
    listCoachCandidates.mockResolvedValue([{ slug: 'bailey', name: 'Bailey', workspace: 'acme' }])
    addCoach.mockRejectedValue(new Error('this requires the owner role or above'))
    render(<WorkspaceCoachesSection slug="acme" canManage />)
    await screen.findByRole('option', { name: 'Bailey' })      // the agents load after the form shows
    fireEvent.change(screen.getByLabelText('Agent to coach'), { target: { value: 'bailey' } })
    fireEvent.click(screen.getByRole('button', { name: 'Add agent' }))
    expect((await screen.findByRole('alert')).textContent).toContain('owner role')
  })
  it('says why there is no agent to add instead of showing an empty dropdown', async () => {
    listCoaches.mockResolvedValue([bailey])
    listCoachCandidates.mockResolvedValue([{ slug: 'bailey', name: 'Bailey', workspace: 'acme' }])
    render(<WorkspaceCoachesSection slug="acme" canManage />)
    expect((await screen.findByTestId('agent-picker-empty')).textContent).toContain('already does')
    expect(screen.queryByLabelText('Agent to coach')).toBeNull()
    expect(screen.queryByRole('button', { name: 'Add agent' })).toBeNull()
  })

  it("offers an owner's agent from another workspace, grouped by workspace", async () => {
    listCoaches.mockResolvedValue([bailey])
    listCoachCandidates.mockResolvedValue([
      { slug: 'bailey', name: 'Bailey', workspace: 'acme' }, { slug: 'ada', name: 'Ada', workspace: 'dimagi' },
    ])
    render(<WorkspaceCoachesSection slug="acme" canManage />)
    expect(await screen.findByRole('option', { name: 'Ada' })).toBeTruthy()
  })
})

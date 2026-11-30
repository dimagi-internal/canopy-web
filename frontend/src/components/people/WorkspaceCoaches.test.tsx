// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'

const listCoaches = vi.fn()
const addCoach = vi.fn()
const removeCoach = vi.fn()
const listWorkspaceAgents = vi.fn()
vi.mock('@/api/coaching', () => ({ listCoaches, addCoach, removeCoach, listWorkspaceAgents }))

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
    expect(listWorkspaceAgents).not.toHaveBeenCalled()
  })

  it('says plainly when nobody coaches yet', async () => {
    listCoaches.mockResolvedValue([])
    render(<WorkspaceCoachesSection slug="acme" canManage={false} />)
    expect(await screen.findByText('Nobody coaches this workspace yet.')).toBeTruthy()
  })

  it('lets an owner add an agent of the workspace, offering only agents not coaching already', async () => {
    listCoaches.mockResolvedValueOnce([trellis]).mockResolvedValueOnce([trellis, bailey])
    listWorkspaceAgents.mockResolvedValue([{ slug: 'trellis', name: 'Trellis' }, { slug: 'bailey', name: 'Bailey' }])
    addCoach.mockResolvedValue(bailey)
    render(<WorkspaceCoachesSection slug="acme" canManage />)
    const pick = (await screen.findByLabelText('Agent to coach')) as HTMLSelectElement
    await waitFor(() => expect(pick.options.length).toBe(2))      // "Choose…" and Bailey; Trellis already coaches
    fireEvent.change(pick, { target: { value: 'bailey' } })
    fireEvent.click(screen.getByRole('button', { name: 'Add agent' }))
    await waitFor(() => expect(addCoach).toHaveBeenCalledWith('acme', { agent: 'bailey', email: '' }))
    expect(await screen.findByText('Bailey')).toBeTruthy()
  })

  it('lets an owner add a member by email and stop a coach', async () => {
    listCoaches.mockResolvedValue([trellis])
    listWorkspaceAgents.mockResolvedValue([])
    addCoach.mockResolvedValue({ ...trellis, id: 3, kind: 'person', slug: '', name: 'Gina' })
    removeCoach.mockResolvedValue(undefined)
    render(<WorkspaceCoachesSection slug="acme" canManage />)
    fireEvent.change(await screen.findByLabelText("Coach's email"), { target: { value: 'gina@example.com' } })
    fireEvent.click(screen.getByRole('button', { name: 'Add person' }))
    await waitFor(() => expect(addCoach).toHaveBeenCalledWith('acme', { agent: '', email: 'gina@example.com' }))
    fireEvent.click(screen.getByRole('button', { name: 'Stop Trellis coaching' }))
    await waitFor(() => expect(removeCoach).toHaveBeenCalledWith('acme', 1))
  })

  it('shows the server refusal', async () => {
    listCoaches.mockResolvedValue([])
    listWorkspaceAgents.mockResolvedValue([{ slug: 'bailey', name: 'Bailey' }])
    addCoach.mockRejectedValue(new Error('this requires the owner role or above'))
    render(<WorkspaceCoachesSection slug="acme" canManage />)
    fireEvent.change(await screen.findByLabelText('Agent to coach'), { target: { value: 'bailey' } })
    fireEvent.click(screen.getByRole('button', { name: 'Add agent' }))
    expect((await screen.findByRole('alert')).textContent).toContain('owner role')
  })
})

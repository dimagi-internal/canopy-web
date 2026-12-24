// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import type * as WorkApi from '@/api/work'
import type { SpecialtyGrant, SharedSpecialty } from '@/api/work'
import { partial } from '@/testing/partial'

const api = vi.hoisted(() => ({
  listSharedSpecialties: vi.fn<typeof WorkApi.listSharedSpecialties>(),
  acceptSharedSpecialty: vi.fn<typeof WorkApi.acceptSharedSpecialty>(),
  endSharedSpecialty: vi.fn<typeof WorkApi.endSharedSpecialty>(),
  setSpecialtyAgent: vi.fn<typeof WorkApi.setSpecialtyAgent>(),
  listSpecialtyGrants: vi.fn<typeof WorkApi.listSpecialtyGrants>(),
  offerSpecialty: vi.fn<typeof WorkApi.offerSpecialty>(),
  withdrawSpecialty: vi.fn<typeof WorkApi.withdrawSpecialty>(),
}))
vi.mock(import('@/api/work'), async (orig) => ({ ...(await orig()), ...api }))
const role = vi.hoisted(() => ({ value: 'admin' }))
vi.mock('@/workspace/WorkspaceProvider', async (orig) => ({
  ...(await orig<typeof import('@/workspace/WorkspaceProvider')>()),
  useWorkspaceRole: () => role.value,
}))

const { SharedSpecialties } = await import('./SharedSpecialties')
const { SpecialtyUse } = await import('../work/SpecialtyUse')

afterEach(() => {
  cleanup()
  role.value = 'admin'
  for (const m of Object.values(api)) m.mockReset()
})

const offer = partial<SharedSpecialty>({
  id: 4, address: 'home/programmer', name: 'Programmer', use_when: 'writing code', outcome: '', from_name: 'Home org',
  kind: 'workspace', subject: 'away', status: 'waiting', offered_by: null, created_at: '2026-01-01T00:00:00Z',
  accepted_at: null, guide: 'Start with the failing test.', skills: [{ name: 'review', description: 'Review a change' }],
  agents: [], available_agents: ['guest'], may_decide: true,
})

describe('SharedSpecialties', () => {
  it('shows nothing when nothing is shared', async () => {
    api.listSharedSpecialties.mockResolvedValue([])
    const { container } = render(<SharedSpecialties workspace="away" />)
    await vi.waitFor(() => expect(api.listSharedSpecialties).toHaveBeenCalled())
    expect(container.textContent).toBe('')
  })

  it('shows what an offer says before it is accepted, then lets an agent use it', async () => {
    api.listSharedSpecialties.mockResolvedValueOnce([offer]).mockResolvedValueOnce([{ ...offer, status: 'accepted' }])
      .mockResolvedValue([{ ...offer, status: 'accepted', agents: ['guest'], available_agents: [] }])
    api.acceptSharedSpecialty.mockResolvedValue(undefined)
    api.setSpecialtyAgent.mockResolvedValue(undefined)
    render(<SharedSpecialties workspace="away" />)
    expect(await screen.findByText('Offered by Home org')).toBeTruthy()
    expect(screen.getByText('Start with the failing test.')).toBeTruthy()
    expect(screen.queryByLabelText('Add an agent to Programmer')).toBeNull()

    fireEvent.click(screen.getByLabelText('Accept Programmer'))
    fireEvent.change(await screen.findByLabelText('Add an agent to Programmer'), { target: { value: 'guest' } })
    expect(await screen.findByLabelText('Stop guest using Programmer')).toBeTruthy()
    expect(api.setSpecialtyAgent).toHaveBeenCalledWith('away', 4, 'guest', true)
  })

  it('offers no decision to someone who may not decide', async () => {
    api.listSharedSpecialties.mockResolvedValue([{ ...offer, may_decide: false }])
    render(<SharedSpecialties workspace="away" />)
    await screen.findByText('Programmer')
    expect(screen.queryByLabelText('Accept Programmer')).toBeNull()
    expect(screen.queryByLabelText('Decline Programmer')).toBeNull()
  })
})

describe('SpecialtyUse', () => {
  const grant = partial<SpecialtyGrant>({ id: 9, kind: 'workspace', subject: 'away', status: 'waiting', offered_by: null, created_at: '', accepted_at: null })

  it('an admin offers it, and the line says it waits', async () => {
    api.listSpecialtyGrants.mockResolvedValueOnce([]).mockResolvedValue([grant])
    api.offerSpecialty.mockResolvedValue(grant)
    render(<SpecialtyUse workspace="home" handle="programmer" />)
    fireEvent.change(await screen.findByLabelText('The name in its address, after /w/'), { target: { value: ' away ' } })
    fireEvent.click(screen.getByRole('button', { name: 'Offer' }))
    expect(await screen.findByText('Waiting for them to accept')).toBeTruthy()
    expect(api.offerSpecialty).toHaveBeenCalledWith('home', 'programmer', 'workspace', 'away')
  })

  it('anyone else only reads the list', async () => {
    role.value = 'editor'
    api.listSpecialtyGrants.mockResolvedValue([grant])
    render(<SpecialtyUse workspace="home" handle="programmer" />)
    await screen.findByText('away')
    expect(screen.queryByRole('button')).toBeNull()
  })
})

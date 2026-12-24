// @vitest-environment jsdom
//
// The approval page's step for an agent's vault change: one button, one passkey touch, and the
// values written under the vault key in this browser (`vault/credentialChange.ts`).
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import type * as VaultApi from '@/api/vault'

const approve = vi.hoisted(() => vi.fn())
vi.mock('@/vault/credentialChange', () => ({ approveCredentialChange: approve }))
const api = vi.hoisted(() => ({ getCredentialChangeSealed: vi.fn<typeof VaultApi.getCredentialChangeSealed>(), getKeyset: vi.fn<typeof VaultApi.getKeyset>(), getZkState: vi.fn<typeof VaultApi.getZkState>() }))
vi.mock(import('@/api/vault'), () => api)

const { CredentialChangeApprove } = await import('./CredentialChangeApprove')

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

const CARD = { id: 9, workspace: 'dimagi', can_decide: true } as never

describe('CredentialChangeApprove', () => {
  it('approves with the values read for this request, from the agent\'s own workspace', async () => {
    const done = { id: 9, status: 'done' }
    approve.mockResolvedValue(done)
    const onCard = vi.fn()
    render(<CredentialChangeApprove card={CARD} step={{ agent: 'ace', request: 5 }} comment="ok" onCard={onCard} />)
    fireEvent.click(screen.getByTestId('credential-change-run'))
    await waitFor(() => expect(onCard).toHaveBeenCalledWith(done))
    const [id, comment, deps] = approve.mock.calls[0]
    expect([id, comment]).toEqual([9, 'ok'])
    await deps.sealed()
    await deps.state()
    expect(api.getCredentialChangeSealed).toHaveBeenCalledWith('ace', 5, 'dimagi')
    expect(api.getZkState).toHaveBeenCalledWith('ace', false, 'dimagi')
  })

  it('says why nothing was approved', async () => {
    approve.mockRejectedValue(new Error('You hold no copy of this agent\'s vault key'))
    render(<CredentialChangeApprove card={CARD} step={{ agent: 'ace', request: 5 }} comment="" onCard={vi.fn()} />)
    fireEvent.click(screen.getByTestId('credential-change-run'))
    expect((await screen.findByTestId('credential-change-error')).textContent).toMatch(/no copy/)
  })
})

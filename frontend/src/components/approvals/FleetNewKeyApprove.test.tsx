// @vitest-environment jsdom
import { cleanup, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import type { ApprovalCard } from '@/api/approvals'
import { renderWithRouter } from '@/testing/render'

const approve = vi.fn()
vi.mock('@/vault/fleetNewKey', () => ({ approveFleetNewKey: (...a: unknown[]) => approve(...a) }))
vi.mock('@/vault/UnlockPrompt', () => ({ useUnlockPrompt: () => ({ prompt: vi.fn(), element: null }) }))
import { FleetNewKeyApprove } from './FleetNewKeyApprove'

const card = { id: 7, can_decide: true, workspace: 'dimagi' } as unknown as ApprovalCard
const onCard = vi.fn()
const show = () => renderWithRouter(
  <FleetNewKeyApprove card={card} step={{ fleet: 'f1', charters: ['a'] }} comment="" onCard={onCard} />, { at: '/approvals/7' })

afterEach(() => { cleanup(); vi.clearAllMocks() })

describe('FleetNewKeyApprove', () => {
  it('is one button, and hands over the decided request', async () => {
    approve.mockResolvedValue({ card: { ...card, status: 'done' }, left: { skipped: [], failed: [] } })
    show()
    screen.getByRole('button', { name: 'Approve' }).click()
    await vi.waitFor(() => expect(onCard).toHaveBeenCalledWith({ ...card, status: 'done' }))
    expect(approve.mock.calls[0].slice(0, 2)).toEqual([7, ['a']])
  })

  it('says why nothing was approved, and lets me try again', async () => {
    approve.mockRejectedValue(new Error('no proof'))
    show()
    screen.getByTestId('fleet-new-key-run').click()
    expect((await screen.findByTestId('fleet-new-key-error')).textContent).toBe('no proof')
    expect((screen.getByTestId('fleet-new-key-run') as HTMLButtonElement).disabled).toBe(false)
  })

  it('names the vaults left over after approving, with where to retry', async () => {
    approve.mockResolvedValue({ card, left: { skipped: ['eva'], failed: ['hal'] } })
    show()
    screen.getByTestId('fleet-new-key-run').click()
    expect((await screen.findByTestId('fleet-new-key-failed')).textContent).toMatch(/hal/)
    expect(screen.getByRole('link').getAttribute('href')).toBe('/w/dimagi/settings/topology/fleets/f1')
    expect(screen.getByTestId('fleet-new-key-skipped').textContent).toMatch(/eva/)
  })
})

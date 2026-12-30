// @vitest-environment jsdom
//
// Answering an agent's request: paste or load the value, then Seal and store.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import type * as VaultApi from '@/api/vault'
import type { ZkRecipientsOut } from '@/api/vault'
import { partial } from '@/testing/partial'

const vault = vi.hoisted(() => ({
  getKeyset: vi.fn<typeof VaultApi.getKeyset>(),
  getSecretRequest: vi.fn<typeof VaultApi.getSecretRequest>(),
  getZkRecipients: vi.fn<typeof VaultApi.getZkRecipients>(),
}))
vi.mock(import('@/api/vault'), () => vault)
const ops = vi.hoisted(() => ({
  endorseReaders: vi.fn(),
  sealAndStore: vi.fn(),
  stepUpAndUnlock: vi.fn(),
  storeUnderVaultKey: vi.fn(),
  unlockVaultKey: vi.fn(),
}))
vi.mock('@/vault/operations', () => ops)
const trust = vi.hoisted(() => ({
  assess: vi.fn(), changedKey: vi.fn(() => null), loadPins: vi.fn(() => []), newEndorsers: vi.fn(() => []), savePins: vi.fn(),
}))
vi.mock('@/vault/trust', () => trust)

const { SecretSealCard } = await import('./SecretSealCard')

afterEach(() => {
  cleanup()
  vi.clearAllMocks()
})

const PEM = '-----BEGIN TEST VALUE-----\nMIIE\n-----END TEST VALUE-----'

describe('SecretSealCard', () => {
  it('shows what the value is for and what else it opens, before anything is pasted', async () => {
    vault.getSecretRequest.mockResolvedValue(partial({
      status: 'open', reason: 'the weekly report', used_for: 'read one weekly count', also_opens: 'every project, with writes',
    }))
    render(<SecretSealCard slug="bailey" name="REPORT_TOKEN" requestId="r1" />)
    expect((await screen.findByTestId('secret-seal-used-for')).textContent).toBe('Used for: read one weekly count')
    expect(screen.getByTestId('secret-seal-also-opens').textContent).toBe('It also opens: every project, with writes')
  })

  it('loads a file into the field, keeping its line breaks, and seals nothing until asked', async () => {
    render(<SecretSealCard slug="bailey" name="BAILEY_GH_APP_KEY" />)
    fireEvent.change(screen.getByTestId('secret-seal-upload'), { target: { files: [new File([`${PEM}\n`], 'app.pem')] } })
    const field = screen.getByLabelText('Value for BAILEY_GH_APP_KEY') as HTMLTextAreaElement
    await waitFor(() => expect(field.value).toBe(PEM))
    expect(field.tagName).toBe('TEXTAREA')
    expect(vault.getKeyset).not.toHaveBeenCalled()
  })

  it('writes under the vault key when the person holds a copy of it, deciding about nobody', async () => {
    const me = { userId: '7' }
    vault.getKeyset.mockResolvedValue(partial({ exists: true }))
    ops.stepUpAndUnlock.mockResolvedValue(me)
    const d = partial<ZkRecipientsOut>({ agent_id: '42', kv: 3, my_wrap: { v: 1 }, recipients: [], endorsements: [] })
    vault.getZkRecipients.mockResolvedValue(d)
    ops.storeUnderVaultKey.mockResolvedValue(true)
    const stored = vi.fn()
    render(<SecretSealCard slug="bailey" name="BAILEY_GH_APP_ID" onStored={stored} />)
    fireEvent.change(screen.getByLabelText('Value for BAILEY_GH_APP_ID'), { target: { value: '12345' } })
    fireEvent.click(screen.getByTestId('secret-seal-submit'))
    expect((await screen.findByTestId('secret-seal-done')).textContent).toMatch(/under its vault key/)
    expect(ops.storeUnderVaultKey).toHaveBeenCalledWith('bailey', 'BAILEY_GH_APP_ID', '12345', d, me, undefined)
    expect(ops.sealAndStore).not.toHaveBeenCalled()
    expect(stored).toHaveBeenCalledWith('BAILEY_GH_APP_ID')
  })

  it('seals to the readers, and says so, when the person holds no copy of the vault key', async () => {
    const me = { userId: '7', publicJwk: {} }
    vault.getKeyset.mockResolvedValue(partial({ exists: true }))
    ops.stepUpAndUnlock.mockResolvedValue(me)
    vault.getZkRecipients.mockResolvedValue(partial({ agent_id: '42', kv: 3, my_wrap: null, recipients: [], endorsements: [] }))
    trust.assess.mockResolvedValue({ sealTo: [{}, {}], reachesAMachine: true, unconfirmed: [] })
    render(<SecretSealCard slug="bailey" name="BAILEY_GH_APP_ID" />)
    fireEvent.change(screen.getByLabelText('Value for BAILEY_GH_APP_ID'), { target: { value: '12345' } })
    fireEvent.click(screen.getByTestId('secret-seal-submit'))
    expect((await screen.findByTestId('secret-seal-sealed-note')).textContent).toMatch(/holds bailey's vault key/)
    expect(ops.storeUnderVaultKey).not.toHaveBeenCalled()
    expect(ops.sealAndStore).toHaveBeenCalled()
  })

  it('says plainly when the passkey check did not finish', async () => {
    const refused = Object.assign(new Error('The operation either timed out or was not allowed.'), { name: 'NotAllowedError' })
    vault.getKeyset.mockResolvedValue(partial({ exists: false }))
    vault.getZkRecipients.mockRejectedValue(refused)
    render(<SecretSealCard slug="bailey" name="BAILEY_GH_APP_ID" />)
    fireEvent.change(screen.getByLabelText('Value for BAILEY_GH_APP_ID'), { target: { value: '12345' } })
    fireEvent.click(screen.getByTestId('secret-seal-submit'))
    expect((await screen.findByTestId('secret-seal-error')).textContent).toMatch(/passkey check did not finish/)
  })
})

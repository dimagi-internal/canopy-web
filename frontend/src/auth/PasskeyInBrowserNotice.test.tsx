// @vitest-environment jsdom
//
// In the Canopy Runner app no passkey can run, so both ways of handing over a
// secret say so up front and open the page in the browser — instead of taking
// the value and failing on the final click.
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import type * as VaultApi from '@/api/vault'
import type * as ChatApi from '@/api/chat'

const here = vi.hoisted(() => ({ works: false, opened: [] as string[] }))
vi.mock('@/auth/passkeyHere', () => ({
  passkeysWorkHere: () => here.works,
  openInBrowser: (target: string) => here.opened.push(target),
}))
vi.mock('./passkeyHere', () => ({
  passkeysWorkHere: () => here.works,
  openInBrowser: (target: string) => here.opened.push(target),
}))
vi.mock(import('@/api/vault'), () => ({
  getKeyset: vi.fn<typeof VaultApi.getKeyset>(),
  getSecretRequest: vi.fn<typeof VaultApi.getSecretRequest>(() => new Promise(() => {})),
  getZkRecipients: vi.fn<typeof VaultApi.getZkRecipients>(() => new Promise(() => {})),
}))
vi.mock('@/vault/operations', () => ({
  endorseReaders: vi.fn(), sealAndStore: vi.fn(), stepUpAndUnlock: vi.fn(), unlockVaultKey: vi.fn(),
}))
vi.mock(import('@/api/chat'), () => ({
  listSecrets: vi.fn<typeof ChatApi.listSecrets>(() => Promise.resolve([])),
  getSecretRecipients: vi.fn<typeof ChatApi.getSecretRecipients>(() => new Promise(() => {})),
  shareSecret: vi.fn<typeof ChatApi.shareSecret>(),
  deleteSecret: vi.fn<typeof ChatApi.deleteSecret>(),
}))

const { SecretSealCard } = await import('@/components/vault/SecretSealCard')
const { ShareSecretForm } = await import('@/components/chat/ShareSecret')

afterEach(() => {
  cleanup()
  here.works = false
  here.opened = []
})

describe('a secret where no passkey can run', () => {
  it('the chat Secrets form offers the browser instead of a value field', () => {
    render(<ShareSecretForm sessionId="s1" onDone={() => {}} />)
    expect(screen.queryByTestId('secret-value')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: /open in browser/i }))
    expect(here.opened).toEqual([window.location.href])
  })

  it("an agent's request card offers the browser instead of a value field", () => {
    render(<SecretSealCard slug="bailey" name="GH_TOKEN" requestId="r1" />)
    expect(screen.queryByTestId('secret-seal-value')).toBeNull()
    expect(screen.getByTestId('passkey-in-browser')).toBeTruthy()
  })

  it('in a browser, both still take the value', () => {
    here.works = true
    render(<ShareSecretForm sessionId="s1" onDone={() => {}} />)
    expect(screen.getByTestId('secret-value')).toBeTruthy()
    cleanup()
    render(<SecretSealCard slug="bailey" name="GH_TOKEN" />)
    expect(screen.getByTestId('secret-seal-value')).toBeTruthy()
  })
})

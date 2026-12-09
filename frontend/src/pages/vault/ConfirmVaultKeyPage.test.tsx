// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'

const api = vi.hoisted(() => ({ getPersonVaultWaits: vi.fn(), getKeyset: vi.fn() }))
vi.mock('@/api/vault', () => api)
const grant = vi.hoisted(() => ({ confirmNewKeyAndGrant: vi.fn() }))
vi.mock('@/vault/confirmNewKey', () => grant)

const { ConfirmVaultKeyPage } = await import('./ConfirmVaultKeyPage')

afterEach(() => { cleanup(); vi.clearAllMocks() })

const JKT = 'abcdEFGHijklMNOPqrstUVWXyz012345-_extra'
const DATA = {
  user_id: 38, email: 'lb@dimagi.com', name: 'Lilianna', key_jkt: JKT, key_changed_at: '2026-12-01T10:00:00Z',
  replaced: true, key_setup: 'a fresh start (they could not open their old key), sealed with a passkey, in Chrome on macOS, on Dec 1, 2026 at 10:00 UTC',
  confirm_url: 'https://canopy.example/w/dimagi/people/38/confirm-vault-key',
  vaults: [
    { kind: 'agent', vault_id: 'v1', workspace: 'dimagi', agent: 'echo', name: 'echo', reason: 'key_changed',
      reported: true, pinned_jkts: ['OLDOLDOLDOLDOLDOLDOLDOLDOLDOLDOL'], manages: true, can_grant: true,
      granters: ['jj@dimagi.com'] },
    { kind: 'workspace', vault_id: 'v2', workspace: 'dimagi', agent: null, name: 'Shared', reason: 'key_changed',
      reported: false, pinned_jkts: [], manages: false, can_grant: false, granters: ['ow@dimagi.com'] },
  ],
}

function renderPage() {
  return render(
    <MemoryRouter initialEntries={['/w/dimagi/people/38/confirm-vault-key']}>
      <Routes>
        <Route path="/w/:workspace/people/:userId/confirm-vault-key" element={<ConfirmVaultKeyPage />} />
      </Routes>
    </MemoryRouter>,
  )
}

describe('ConfirmVaultKeyPage', () => {
  it('shows old and new fingerprints and every vault, and grants only once the fingerprint is typed', async () => {
    api.getPersonVaultWaits.mockResolvedValue(DATA)
    grant.confirmNewKeyAndGrant.mockResolvedValue([{ vault_id: 'v1', name: 'echo', outcome: 'granted' }])
    renderPage()
    expect(await screen.findByTestId('confirm-key-current')).toHaveProperty('textContent', 'ABCD EFGH IJKL MNOP QRST UVWX YZ01 2345')
    expect(screen.getByTestId('confirm-key-pinned').textContent).toContain('OLDO LDOL')
    expect(screen.getByTestId('confirm-key-setup').textContent).toContain('a fresh start (they could not open their old key), sealed with a passkey, in Chrome on macOS')
    expect(api.getPersonVaultWaits).toHaveBeenCalledWith('dimagi', 38)
    expect(screen.getByTestId('confirm-key-vault-v2').textContent).toContain('ow@dimagi.com')
    const button = screen.getByTestId('confirm-key-grant') as HTMLButtonElement
    expect(button.textContent).toContain('Confirm and grant all (1)')
    expect(button.disabled).toBe(true)
    fireEvent.change(screen.getByTestId('confirm-key-typed'), { target: { value: 'nope' } })
    expect(screen.getByTestId('confirm-key-mismatch')).toBeTruthy()
    fireEvent.change(screen.getByTestId('confirm-key-typed'), { target: { value: 'abcd efgh ijkl mnop qrst uvwx yz01 2345' } })
    expect(button.disabled).toBe(false)
    fireEvent.click(button)
    expect((await screen.findByTestId('confirm-key-results')).textContent).toContain('echo: granted')
    const [person, vaults] = grant.confirmNewKeyAndGrant.mock.calls[0]
    expect(person).toEqual({ userId: 38, email: 'lb@dimagi.com', jkt: JKT })
    expect(vaults.map((v: { vault_id: string }) => v.vault_id)).toEqual(['v1'])
  })

  it('says who can when the viewer can grant none', async () => {
    api.getPersonVaultWaits.mockResolvedValue({ ...DATA, vaults: [DATA.vaults[1]] })
    renderPage()
    expect(await screen.findByTestId('confirm-key-cannot')).toBeTruthy()
    expect(screen.queryByTestId('confirm-key-grant')).toBeNull()
  })
})

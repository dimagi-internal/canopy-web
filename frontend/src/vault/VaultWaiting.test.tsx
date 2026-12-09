// @vitest-environment jsdom
import { afterEach, describe, expect, it } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import { MemoryRouter, Route, Routes } from 'react-router-dom'
import { AuthContext } from '@/auth/AuthProvider'
import { memberWaiting, VaultWaitingNote } from './VaultWaiting'

afterEach(cleanup)

const ed = { email: 'ed@dimagi.com', has_vault_key: true, has_copy: false }
const jj = { email: 'jj@dimagi.com', has_vault_key: true, has_copy: true }

function renderAs(email: string, holders: object) {
  return render(
    <AuthContext.Provider value={{ status: 'authenticated', user: { email, name: '', avatar_url: '' } as never }}>
      <VaultWaitingNote members={[jj, ed]} holders={holders} testId="note" />
    </AuthContext.Provider>,
  )
}

describe('VaultWaiting', () => {
  it('says who waits and that a keeper passes it on', () => {
    renderAs('jj@dimagi.com', { has_key: true, people: ['jj@dimagi.com'], keepers: ['labs-cloud-1'] })
    const text = screen.getByTestId('note').textContent ?? ''
    expect(text).toContain('ed@dimagi.com is waiting')
    expect(text).toContain('labs-cloud-1 passes it on by itself')
  })

  it('tells the waiting person themselves, and who must grant when no runner will', () => {
    renderAs('ed@dimagi.com', { has_key: true, people: ['jj@dimagi.com'], keepers: [] })
    const text = screen.getByTestId('note').textContent ?? ''
    expect(text).toContain('You are waiting')
    expect(text).toContain('jj@dimagi.com must grant it')
  })

  it('warns when nobody can pass it on', () => {
    renderAs('jj@dimagi.com', { has_key: true, people: [], keepers: [] })
    expect(screen.getByTestId('note').textContent).toContain('Nobody who holds it can pass it on')
  })

  it('says nothing before the vault has a key, and labels each member', () => {
    renderAs('jj@dimagi.com', { has_key: false })
    expect(screen.queryByTestId('note')).toBeNull()
    expect(memberWaiting({ email: 'x', has_vault_key: false }, { has_key: true })).toBe('hasn’t set up their vault key')
    expect(memberWaiting(ed, { has_key: true })).toBe('waiting for the key')
    expect(memberWaiting(jj, { has_key: true })).toBeNull()
  })

  it('never promises a keeper for someone whose key changed: names the date, fingerprint and confirm page', () => {
    const lb = { email: 'lb@dimagi.com', user_id: 38, has_vault_key: true, has_copy: false,
                 waiting_reason: 'key_changed' as const, key_changed_at: '2026-12-01T10:00:00Z',
                 key_jkt: 'abcdEFGHijklMNOPqrstUVWXyz012345-_extra' }
    render(
      <AuthContext.Provider value={{ status: 'authenticated', user: { email: 'jj@dimagi.com', name: '', avatar_url: '' } as never }}>
        <MemoryRouter initialEntries={['/w/dimagi/agents/eva']}>
          <Routes>
            <Route path="/w/:workspace/agents/:slug" element={
              <VaultWaitingNote members={[jj, lb]} holders={{ has_key: true, people: ['jj@dimagi.com'], keepers: ['labs-cloud-1'] }} testId="note" />
            } />
          </Routes>
        </MemoryRouter>
      </AuthContext.Provider>,
    )
    const text = screen.getByTestId('note').textContent ?? ''
    expect(text).toContain('lb@dimagi.com created a new vault key on')
    expect(text).toContain('Keepers won’t pass the key to a changed key until an admin confirms it’s really them.')
    expect(text).toContain('Fingerprint: ABCD EFGH IJKL MNOP QRST UVWX YZ01 2345')
    expect(text).not.toContain('passes it on by itself')
    expect(screen.getByTestId('note-confirm-link').getAttribute('href')).toBe('/w/dimagi/people/38/confirm-vault-key')
    expect(memberWaiting(lb, { has_key: true })).toBe('made a new vault key: an admin must confirm it')
  })

  it('says an admin gives a first grant once for someone no keeper has a record of, never a keeper', () => {
    const lb = { email: 'lb@dimagi.com', user_id: 38, has_vault_key: true, has_copy: false,
                 waiting_reason: 'not_pinned' as const, key_changed_at: null, key_jkt: 'abcd' }
    render(
      <AuthContext.Provider value={{ status: 'authenticated', user: { email: 'jj@dimagi.com', name: '', avatar_url: '' } as never }}>
        <MemoryRouter initialEntries={['/w/dimagi/agents/eva']}>
          <Routes>
            <Route path="/w/:workspace/agents/:slug" element={
              <VaultWaitingNote members={[jj, lb]} holders={{ has_key: true, people: ['jj@dimagi.com'], keepers: ['labs-cloud-1'] }} testId="note" />
            } />
          </Routes>
        </MemoryRouter>
      </AuthContext.Provider>,
    )
    const first = screen.getByTestId('note-first-grant').textContent ?? ''
    expect(first).toContain('lb@dimagi.com is waiting for this vault’s key.')
    expect(first).toContain('jj@dimagi.com must give access once')
    expect(screen.getByTestId('note').textContent).not.toContain('passes it on by itself')
    expect(screen.queryByTestId('note-key-changed')).toBeNull()
    expect(memberWaiting(lb, { has_key: true })).toBe('waiting for an admin to give them access')
  })

  it('tells the person themselves to send an admin the confirm link', () => {
    const lb = { email: 'lb@dimagi.com', user_id: 38, has_vault_key: true, has_copy: false,
                 waiting_reason: 'key_changed' as const, key_changed_at: '2026-12-01T10:00:00Z', key_jkt: 'abcd' }
    render(
      <AuthContext.Provider value={{ status: 'authenticated', user: { email: 'lb@dimagi.com', name: '', avatar_url: '' } as never }}>
        <MemoryRouter initialEntries={['/w/dimagi/vaults/v1']}>
          <Routes>
            <Route path="/w/:workspace/vaults/:vaultId" element={
              <VaultWaitingNote members={[jj, lb]} holders={{ has_key: true, people: ['jj@dimagi.com'], keepers: [] }} testId="note" />
            } />
          </Routes>
        </MemoryRouter>
      </AuthContext.Provider>,
    )
    const mine = screen.getByTestId('vault-waiting-key-changed-me').textContent ?? ''
    expect(mine).toContain('You created a new vault key')
    expect(mine).toContain('really you')
    expect(mine).toContain('Ask an admin to confirm your new key: send them this link')
    expect(mine).toContain('/w/dimagi/people/38/confirm-vault-key')
  })
})

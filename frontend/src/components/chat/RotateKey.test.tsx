// @vitest-environment jsdom
// "Rotate this conversation's key" in the people panel: shown to someone holding a current
// copy of a private conversation's key, saying "Continue re-sealing" while a rotation is
// unfinished, and absent for an ordinary conversation or a copy that does not open.
import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { RotateKey } from './ChatPeople'

afterEach(cleanup)

const wrap = { alg: 'ecdh-es', epk: 'e', n: 'n', ct: 'c' }
const key = (extra = {}) => ({ conversation: 'c1', public_jwk: { kty: 'EC' }, wrap, current: true, ...extra })
const show = (session: unknown) => render(
  <RotateKey sessionId="s1" left={[]} unlock={vi.fn()} confirm={vi.fn()} load={async () => session as never} />)

describe('RotateKey', () => {
  it('offers to rotate a private conversation\'s key to someone holding a current copy', async () => {
    show({ sensitive: true, sealed_key: key() })
    expect(await screen.findByText("Rotate this conversation's key")).toBeTruthy()
  })

  it('offers to continue an unfinished rotation', async () => {
    show({ sensitive: true, sealed_key: key({ version: 2, previous: [{ version: 1, public_jwk: {}, wrap }] }) })
    expect(await screen.findByText('Continue re-sealing')).toBeTruthy()
  })

  it('is absent for an ordinary conversation and for a stale copy', async () => {
    show({ sensitive: false, sealed_key: null })
    show({ sensitive: true, sealed_key: key({ current: false }) })
    await new Promise((r) => setTimeout(r, 0))
    expect(screen.queryByTestId('rotate-key')).toBeNull()
  })
})

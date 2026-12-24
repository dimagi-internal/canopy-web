// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { act, cleanup, fireEvent, render, screen } from '@testing-library/react'
import type { PersonalToken } from '@/api/tokens'
import type * as TokensApi from '@/api/tokens'
import { partial } from '@/testing/partial'

// vi.mock is hoisted above these declarations by vitest's transform, but the
// factory isn't *called* until the mocked modules are actually imported —
// which happens on the dynamic import below. Same pattern as
// SettingsPage.presence.test.tsx.
const listTokens = vi.fn<typeof TokensApi.listTokens>()
const mintToken = vi.fn<typeof TokensApi.mintToken>()
const revokeToken = vi.fn<typeof TokensApi.revokeToken>()
vi.mock(import('@/api/tokens'), () => ({ listTokens, mintToken, revokeToken }))

const { TokensPanel } = await import('./TokensPanel')

const TOKEN: PersonalToken = {
  id: 1,
  label: 'my laptop',
  created_at: '2026-09-01T00:00:00Z',
  last_used_at: null,
  revoked_at: null,
  expires_at: null,
} as PersonalToken

describe('TokensPanel — revoke confirm gate', () => {
  afterEach(() => {
    cleanup()
    vi.clearAllMocks()
  })

  it('does NOT call revokeToken when window.confirm is declined', async () => {
    listTokens.mockResolvedValue([TOKEN])
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(false)

    render(<TokensPanel />)
    const revokeBtn = await screen.findByText('Revoke')

    await act(async () => {
      fireEvent.click(revokeBtn)
      await Promise.resolve()
    })

    expect(confirmSpy).toHaveBeenCalled()
    expect(revokeToken).not.toHaveBeenCalled()
    confirmSpy.mockRestore()
  })

  it('DOES call revokeToken when window.confirm is accepted', async () => {
    listTokens.mockResolvedValue([TOKEN])
    revokeToken.mockResolvedValue(true)
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(true)

    render(<TokensPanel />)
    const revokeBtn = await screen.findByText('Revoke')

    await act(async () => {
      fireEvent.click(revokeBtn)
      await Promise.resolve()
      await Promise.resolve()
    })

    expect(revokeToken).toHaveBeenCalledWith(TOKEN.id)
    confirmSpy.mockRestore()
  })
})

describe('TokensPanel — lifetime', () => {
  afterEach(() => {
    cleanup()
    vi.clearAllMocks()
  })

  // The short-lived token is what you hand an AI assistant now that the
  // session-cookie "Debug access" button is gone — so the lifetime you pick
  // has to be the one the server is asked for.
  it('mints with the lifetime picked, and the server default when left alone', async () => {
    listTokens.mockResolvedValue([])
    mintToken.mockResolvedValue(partial({ raw: 'cpat_x' }))
    await act(async () => {
      render(<TokensPanel />)
    })
    fireEvent.change(screen.getByLabelText('What is it for?'), { target: { value: 'assistant' } })
    fireEvent.change(screen.getByLabelText('Expires after'), { target: { value: '1' } })
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Mint token' }))
    })
    expect(mintToken).toHaveBeenLastCalledWith('assistant', 1)
    // The first mint is done (it empties the form) once the button reads Mint token again.
    await screen.findByRole('button', { name: 'Mint token' })

    fireEvent.change(screen.getByLabelText('What is it for?'), { target: { value: 'plugin' } })
    fireEvent.change(screen.getByLabelText('Expires after'), { target: { value: '' } })
    await act(async () => {
      fireEvent.click(screen.getByRole('button', { name: 'Mint token' }))
    })
    expect(mintToken).toHaveBeenLastCalledWith('plugin', null)
  })
})

describe('TokensPanel — what is using a token', () => {
  afterEach(() => {
    cleanup()
    vi.clearAllMocks()
  })

  // A cloud runner's token that shows only a date reads as unused and gets
  // revoked in a cleanup — the box then loses every turn it claims.
  it('shows how recently and by what, and names it in the revoke confirm', async () => {
    const used = new Date(Date.now() - 14_000).toISOString()
    listTokens.mockResolvedValue([
      { ...TOKEN, last_used_at: used, last_used_client: 'canopy-cloud-runner host=ip-172-31-41-219' },
    ])
    const confirmSpy = vi.spyOn(window, 'confirm').mockReturnValue(false)

    render(<TokensPanel />)
    expect(await screen.findByText('canopy-cloud-runner host=ip-172-31-41-219')).toBeTruthy()
    expect(screen.getByText(/s ago$/)).toBeTruthy()

    await act(async () => {
      fireEvent.click(screen.getByText('Revoke'))
      await Promise.resolve()
    })
    expect(confirmSpy.mock.calls[0][0]).toMatch(/by canopy-cloud-runner host=ip-172-31-41-219 — that will stop/)
    confirmSpy.mockRestore()
  })
})

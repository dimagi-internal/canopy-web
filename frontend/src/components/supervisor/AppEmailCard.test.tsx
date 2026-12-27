// @vitest-environment jsdom
import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'

import type * as Api from '@/api/appEmail'
import { partial } from '@/testing/partial'

const getServerEmail = vi.fn<typeof Api.getServerEmail>()
const setServerEmail = vi.fn<typeof Api.setServerEmail>()
const checkServerEmail = vi.fn<typeof Api.checkServerEmail>()
vi.mock(import('@/api/appEmail'), async (orig) => ({ ...(await orig()), getServerEmail, setServerEmail, checkServerEmail }))

const { AppEmailCard } = await import('./AppEmailCard')
const state = (over: Partial<Api.ServerEmail> = {}) => partial<Api.ServerEmail>({
  on: true, off_reason: '', paused_reason: '', events_heard_at: '2026-12-27T00:00:00Z', limits: {}, counts: {}, ...over,
})

afterEach(() => { cleanup(); vi.clearAllMocks() })

describe('AppEmailCard', () => {
  it('asks nothing for someone who is not a system superuser', () => {
    const { container } = render(<AppEmailCard show={false} />)
    expect(container.innerHTML).toBe('')
    expect(getServerEmail).not.toHaveBeenCalled()
  })

  it('offers the bounce check until a bounce has come back', async () => {
    getServerEmail.mockResolvedValueOnce(state({ events_heard_at: null, off_reason: 'nobody checked' })).mockResolvedValue(state())
    checkServerEmail.mockResolvedValue(partial({ id: 1, ok: true }))
    render(<AppEmailCard show />)
    fireEvent.click(await screen.findByText('Check that bounces come back'))
    expect(await screen.findByText(/^Sent\./)).toBeTruthy()
    fireEvent.click(screen.getByText('Look again'))
    expect(await screen.findByText(/^Apps may send/)).toBeTruthy()
    expect(screen.queryByText('Check that bounces come back')).toBeNull()
  })

  it('starts again after canopy paused it', async () => {
    getServerEmail.mockResolvedValue(state({ paused_reason: 'too many complaints', off_reason: 'canopy paused all app email' }))
    setServerEmail.mockResolvedValue(state())
    render(<AppEmailCard show />)
    fireEvent.click(await screen.findByText('Allow app email again'))
    expect(await screen.findByText(/^Apps may send/)).toBeTruthy()
    expect(setServerEmail).toHaveBeenCalledWith(true)
  })
})
